# -*- coding: utf-8 -*-
"""
Steady-State Assessment Engine (PowerFactory API Calculation Controller).
Executes native DIgSILENT PowerFactory ComLdf (Load Flow) and ComShc (Short Circuit) commands safely
and reads official PowerFactory summary attributes (c:GenP, c:GenQ, c:NetP, c:NetQ, c:LoadP, c:LoadQ, etc.)
and generator rated capacities (sgn/pgini) directly.
"""

import logging
import re
import numpy as np
from typing import Dict, Any, Optional, Iterable, Callable

logger = logging.getLogger("SteadyStateEngine")

def safe_get_attr(obj, attr_name: str, default_val=None):
    """Safely inspects PowerFactory object attributes without raising AttributeError."""
    try:
        if hasattr(obj, "HasAttribute") and obj.HasAttribute(attr_name):
            val = obj.GetAttribute(attr_name)
            return val if val is not None else default_val
        elif hasattr(obj, attr_name):
            return getattr(obj, attr_name, default_val)
    except Exception:
        pass
    return default_val

def is_low_load_scenario(scenario_name: str, load_factor: float = 1.0) -> bool:
    """Accurately checks whether scenario is Low Load without false positives from substrings like 'flow'."""
    if load_factor < 1.0:
        return True
    s_lower = scenario_name.lower().replace("flow", "")
    words = set(s_lower.replace("-", " ").replace("_", " ").replace("(", " ").replace(")", " ").split())
    return "lwbp" in s_lower or "low" in words or "off-peak" in s_lower or "minimum" in words or "min" in words


def parse_smr_names(smr_name: Optional[str]) -> list:
    """Splits a single SMR name or '|'-delimited multi-SMR string into clean generator names."""
    if not smr_name:
        return []
    return [s.strip() for s in str(smr_name).split("|") if s.strip()]


def is_smr_generator_name(gen_name: str, smr_name: Optional[str] = None) -> bool:
    """Checks whether gen_name belongs to the selected/mapped SMR unit(s)."""
    g_low = (gen_name or "").strip().lower()
    if not g_low:
        return False
    names = parse_smr_names(smr_name)
    if names:
        return g_low in {n.lower() for n in names}
    return any(kw in g_low for kw in ("smr", "thorcon", "pltn", "reaktor"))


def _strip_kv_suffix(name: str) -> str:
    return re.sub(r"\s*\(\d+(?:\.\d+)?\s*kv\)\s*$", "", (name or "").strip(), flags=re.IGNORECASE).strip().lower()


def find_best_named_object(items: Iterable[Any], target_name: Optional[str], get_name: Callable[[Any], str]):
    """
    Matches target_name against items using strict multi-pass priority so numbered elements
    ('Bus 1' vs 'Bus 12', 'Line 1' vs 'Line 10') never collide via substring matching:
      Pass 1: Exact case-insensitive match (or exact match after stripping trailing '(...kV)').
      Pass 2: Whole-token / word-boundary match (never matching 'bus 1' inside 'bus 12').
      Pass 3: Substring fallback only if Passes 1 & 2 found no match.
    """
    item_list = list(items or [])
    if not item_list or not target_name:
        return None
    t_raw = target_name.strip().lower()
    t_base = _strip_kv_suffix(target_name)
    if not t_raw:
        return None

    indexed = []
    for obj in item_list:
        nm_orig = (get_name(obj) or "").strip()
        if nm_orig:
            indexed.append((obj, nm_orig.lower(), _strip_kv_suffix(nm_orig)))

    # Pass 1: Exact match
    for obj, nm_low, nm_base in indexed:
        if nm_low == t_raw or (t_base and nm_base == t_base):
            return obj

    # Pass 2: Token-boundary match (avoids 'bus 1' matching 'bus 12')
    pat_t = re.compile(rf"(?<![a-z0-9]){re.escape(t_base or t_raw)}(?![a-z0-9])")
    for obj, nm_low, nm_base in indexed:
        if pat_t.search(nm_low) or (nm_base and re.search(rf"(?<![a-z0-9]){re.escape(nm_base)}(?![a-z0-9])", t_base or t_raw)):
            return obj

    # Pass 3: Substring fallback
    for obj, nm_low, _ in indexed:
        if t_raw in nm_low or nm_low in t_raw:
            return obj

    return None


def get_gen_sgn_mva(gen) -> float:
    """Reads nominal apparent power sgn (MVA) from ElmSym or its linked TypSym (typ_id), scaled by ngnum."""
    ngnum = max(1, int(safe_get_attr(gen, "ngnum", 1) or 1))
    val = float(safe_get_attr(gen, "sgn", 0.0) or 0.0)
    if val <= 0.0:
        typ = safe_get_attr(gen, "typ_id", None)
        if typ:
            val = float(safe_get_attr(typ, "sgn", 0.0) or 0.0)
    return val * ngnum if val > 0.0 else 0.0


def get_gen_rated_mw(gen) -> float:
    """Reads rated active power capacity (MW) from TypSym (sgn * cosn * ngnum), falling back to pgini or sgn."""
    ngnum = max(1, int(safe_get_attr(gen, "ngnum", 1) or 1))
    typ = safe_get_attr(gen, "typ_id", None)
    if typ:
        sgn = float(safe_get_attr(typ, "sgn", 0.0) or 0.0)
        cosn = float(safe_get_attr(typ, "cosn", 0.85) or 0.85)
        if sgn > 0.0:
            return sgn * cosn * ngnum
    pg = float(safe_get_attr(gen, "pgini", 0.0) or 0.0)
    if pg > 0.0:
        return pg * ngnum
    return get_gen_sgn_mva(gen)


def get_network_nominal_freq_hz(app) -> float:
    """
    Reads the active PowerFactory network nominal frequency (frnom in Hz, e.g. 50.0 or 60.0).
    Checks netdat/*.ElmNet and active project/*.ElmNet first (since GetCalcRelevantObjects('*.ElmNet')
    often returns empty for ElmNet container folders), then GetCalcRelevantObjects, ActiveGrid, and TypSym.
    """
    if not app:
        return 50.0
    net_candidates = []
    try:
        if hasattr(app, "GetProjectFolder"):
            netdat = app.GetProjectFolder("netdat")
            if netdat and hasattr(netdat, "GetContents"):
                net_candidates.extend(netdat.GetContents("*.ElmNet", 1) or [])
    except Exception:
        pass
    if not net_candidates:
        try:
            proj = app.GetActiveProject() if hasattr(app, "GetActiveProject") else None
            if proj and hasattr(proj, "GetContents"):
                for n_obj in (proj.GetContents("*.ElmNet", 1) or []):
                    fn = n_obj.GetFullName() if hasattr(n_obj, "GetFullName") else ""
                    if "IntTemplate" not in fn:
                        net_candidates.append(n_obj)
        except Exception:
            pass
    try:
        if hasattr(app, "GetCalcRelevantObjects"):
            net_candidates.extend(app.GetCalcRelevantObjects("*.ElmNet") or [])
    except Exception:
        pass
    try:
        grid = app.GetActiveGrid() if hasattr(app, "GetActiveGrid") else None
        if grid:
            net_candidates.append(grid)
    except Exception:
        pass

    # Pass 1: active (in-service) ElmNet containers
    for net_obj in net_candidates:
        if int(safe_get_attr(net_obj, "outserv", 0) or 0) == 1:
            continue
        fr_val = safe_get_attr(net_obj, "frnom", None)
        if fr_val is not None and float(fr_val) > 10.0:
            return float(fr_val)
    # Pass 2: any ElmNet container with valid frnom
    for net_obj in net_candidates:
        fr_val = safe_get_attr(net_obj, "frnom", None)
        if fr_val is not None and float(fr_val) > 10.0:
            return float(fr_val)

    # Pass 3: check active synchronous machine types (TypSym.frnom) excluding GIAT_SMR_TEMPLATE
    try:
        if hasattr(app, "GetCalcRelevantObjects"):
            for g in (app.GetCalcRelevantObjects("*.ElmSym") or []):
                if int(safe_get_attr(g, "outserv", 0) or 0) == 1:
                    continue
                d_val = safe_get_attr(g, "desc", [])
                if any("GIAT_SMR_TEMPLATE" in str(x) for x in (d_val if isinstance(d_val, (list, tuple)) else [d_val])):
                    continue
                typ = safe_get_attr(g, "typ_id", None)
                if typ:
                    fr_t = safe_get_attr(typ, "frnom", None)
                    if fr_t is not None and float(fr_t) > 10.0:
                        return float(fr_t)
    except Exception:
        pass

    return 50.0


def clear_pf_output(app) -> None:
    """Clears PowerFactory's output window prior to running a calculation command."""
    try:
        if app and hasattr(app, "GetOutputWindow"):
            ow = app.GetOutputWindow()
            if ow:
                ow.Clear()
    except Exception:
        pass


def extract_pf_output_errors(app, fallback_msg: str = "PowerFactory solver calculation failed.") -> str:
    """Extracts human-readable error descriptions directly from PowerFactory's OutputWindow."""
    try:
        if app and hasattr(app, "GetOutputWindow"):
            ow = app.GetOutputWindow()
            if ow:
                lines = ow.GetContent() or []
                err_lines = []
                for ln in lines:
                    s = " ".join(str(ln).strip().split())
                    if not s or "---" in s:
                        continue
                    s_low = s.lower()
                    if (
                        s_low.startswith("err")
                        or "error" in s_low
                        or "differ" in s_low
                        or "cannot" in s_low
                        or "not executed" in s_low
                        or "not possible" in s_low
                        or "not valid" in s_low
                    ):
                        if s_low.startswith("err"):
                            s = s.split("-", 1)[-1].strip() if "-" in s else s
                        if s and s not in err_lines:
                            err_lines.append(s)
                if err_lines:
                    return " | ".join(err_lines[:4])
    except Exception:
        pass
    return fallback_msg


class SteadyStateEngine:
    """Executes Load Flow and Short Circuit calculations inside DIgSILENT PowerFactory."""

    def __init__(self, pf_connector):
        self.connector = pf_connector

    def _activate_scheme(self, is_low_load: bool) -> bool:
        """Activates native Peak Load (WBP) or Low Load (LWBP) Operational Scenario in PowerFactory."""
        if not self.connector or not self.connector.is_connected or not self.connector.app:
            return False
        app = self.connector.app
        try:
            user_sel = (
                getattr(self.connector, "user_selected_low_scen", None)
                if is_low_load
                else getattr(self.connector, "user_selected_peak_scen", None)
            )
            target_obj = getattr(self.connector, "low_scen_obj", None) if is_low_load else getattr(self.connector, "peak_scen_obj", None)
            
            # Inspect currently active scenario in PowerFactory
            active_scen = None
            try:
                if hasattr(app, "GetActiveScenario"):
                    active_scen = app.GetActiveScenario()
            except Exception:
                pass

            # If user explicitly chose [None / Use % Load Scaling Fallback] in the dropdown
            if user_sel and user_sel.startswith("[None"):
                if active_scen:
                    try:
                        active_scen.Deactivate()
                    except Exception:
                        pass
                return False

            if target_obj:
                try:
                    if active_scen:
                        try:
                            active_scen.Deactivate()
                        except Exception:
                            pass
                    err = target_obj.Activate()
                    if err == 0:
                        logger.info(f"Successfully activated PowerFactory Scenario Object '{safe_get_attr(target_obj, 'loc_name')}'")
                        return True
                    else:
                        logger.warning(f"PowerFactory Scenario Object '{safe_get_attr(target_obj, 'loc_name')}' Activate() returned err={err}")
                except Exception as ex:
                    logger.warning(f"Error activating target_obj: {ex}")

            # If executing Peak Load and no peak scenario object exists, deactivate active scenario (e.g. Low Load) to return to Base Case
            if not is_low_load and active_scen:
                try:
                    active_scen.Deactivate()
                    logger.info(f"Deactivated scenario '{safe_get_attr(active_scen, 'loc_name')}' to revert to Base Case (Peak Load).")
                except Exception as ex:
                    logger.warning(f"Could not deactivate active scenario: {ex}")

            # Fallback by name lookup across project folders
            targets = self.connector.auto_detect_5_targets()
            target_name = user_sel or (targets.get("low_scenario") if is_low_load else targets.get("peak_scenario"))
            if not target_name or target_name.startswith("[None"):
                return False

            folder = app.GetProjectFolder("scen")
            if folder:
                objs = folder.GetContents("*.IntScenario", 1) or []
                matched_s = find_best_named_object(objs, target_name, lambda x: safe_get_attr(x, "loc_name", ""))
                if matched_s is not None:
                    s_name = safe_get_attr(matched_s, "loc_name", "")
                    try:
                        if active_scen:
                            try:
                                active_scen.Deactivate()
                            except Exception:
                                pass
                        err = matched_s.Activate()
                        if err == 0:
                            logger.info(f"Successfully activated PowerFactory Operation Scenario: {s_name}")
                            return True
                        else:
                            logger.warning(f"Operation Scenario {s_name} Activate() returned err={err}")
                    except Exception as ex:
                        logger.warning(f"Could not activate operation scenario {s_name}: {ex}")
        except Exception as e:
            logger.warning(f"Error during scheme activation: {e}")
        return False

    def _apply_scenario_state(self, with_smr: bool, load_factor: float = 1.0, smr_name: Optional[str] = None, has_native_scenario: bool = False):
        """
        Applies scenario state with intelligent priority:
        1. Toggles SMR generator in-service / out-of-service status (with_smr) for With/Without SMR cases.
        2. If a native Operation Scenario (Peak/Low) was detected and activated (has_native_scenario=True),
           it preserves all internal generator dispatch and load levels defined within that scenario.
        3. Fallback: Only if NO native Operation Scenario exists in the project, it applies
           proportional load scaling on ElmLod using load_factor from the Scenario Mapper.
        """
        if not self.connector or not self.connector.is_connected or not self.connector.app:
            return

        app = self.connector.app
        try:
            # 1. Toggle SMR Generator Out-of-Service status for With SMR vs Without SMR comparison
            gens = list(app.GetCalcRelevantObjects("*.ElmSym") or [])
            proj_cur = app.GetActiveProject()
            if proj_cur:
                seen_g_fn = {g.GetFullName() for g in gens if hasattr(g, "GetFullName")}
                for g_ex in (proj_cur.GetContents("*.ElmSym", 1) or []):
                    fn = g_ex.GetFullName()
                    if "IntTemplate" not in fn and fn not in seen_g_fn:
                        seen_g_fn.add(fn)
                        gens.append(g_ex)
            toggled_smr_gens = []
            for g in gens:
                name = safe_get_attr(g, "loc_name", "")
                if is_smr_generator_name(name, smr_name):
                    toggled_smr_gens.append(g)
                    try:
                        g.SetAttribute("outserv", 0 if with_smr else 1)
                        logger.info(f"Set generator '{name}' outserv = {0 if with_smr else 1}")
                    except Exception as ex:
                        logger.warning(f"Failed setting outserv for {name}: {ex}")

            # Also toggle tagged GIAT template GSU transformers & composite controllers so Without-SMR has no phantom no-load losses
            if toggled_smr_gens:
                smr_lv_terms = set()
                for sg in toggled_smr_gens:
                    try:
                        d_val = safe_get_attr(sg, "desc", [])
                        is_giat = any("GIAT_SMR_TEMPLATE" in str(x) for x in (d_val if isinstance(d_val, (list, tuple)) else [d_val]))
                        if is_giat:
                            b1 = safe_get_attr(sg, "bus1", None)
                            lv_t = safe_get_attr(b1, "cterm", b1) if b1 else None
                            if lv_t:
                                smr_lv_terms.add(lv_t)
                    except Exception:
                        pass
                if smr_lv_terms:
                    all_trs = list(app.GetCalcRelevantObjects("*.ElmTr2") or [])
                    if proj_cur:
                        seen_tr_fn = {t.GetFullName() for t in all_trs if hasattr(t, "GetFullName")}
                        for tr_ex in (proj_cur.GetContents("*.ElmTr2", 1) or []):
                            fn = tr_ex.GetFullName()
                            if "IntTemplate" not in fn and fn not in seen_tr_fn:
                                seen_tr_fn.add(fn)
                                all_trs.append(tr_ex)
                    for tr in all_trs:
                        try:
                            d_tr = safe_get_attr(tr, "desc", [])
                            if any("GIAT_SMR_TEMPLATE" in str(x) for x in (d_tr if isinstance(d_tr, (list, tuple)) else [d_tr])):
                                blv = safe_get_attr(tr, "buslv", None)
                                ct_lv = safe_get_attr(blv, "cterm", blv) if blv else None
                                if ct_lv in smr_lv_terms:
                                    tr.SetAttribute("outserv", 0 if with_smr else 1)
                        except Exception:
                            pass
                all_comps = list(app.GetCalcRelevantObjects("*.ElmComp") or [])
                if proj_cur:
                    seen_cp_fn = {c.GetFullName() for c in all_comps if hasattr(c, "GetFullName")}
                    for cp_ex in (proj_cur.GetContents("*.ElmComp", 1) or []):
                        fn = cp_ex.GetFullName()
                        if "IntTemplate" not in fn and fn not in seen_cp_fn:
                            seen_cp_fn.add(fn)
                            all_comps.append(cp_ex)
                for comp in all_comps:
                    try:
                        pelm = safe_get_attr(comp, "pelm", []) or []
                        if any(p in toggled_smr_gens for p in pelm):
                            comp.SetAttribute("outserv", 0 if with_smr else 1)
                    except Exception:
                        pass

            # 2. When a native Operation Scenario is active, preserve its internal dispatch and load levels
            if has_native_scenario:
                logger.info("Native PowerFactory Operation Scenario is active: preserved its internal generator dispatch and load levels without scaling.")
                return

            # 3. Fallback: Apply proportional load scaling on ElmLod only if no native scenario exists
            loads = app.GetCalcRelevantObjects("*.ElmLod") or []
            target_scale = float(load_factor)
            for ld in loads:
                try:
                    ld.SetAttribute("scale_factor", target_scale)
                except Exception:
                    pass
            logger.info(f"Fallback: No native Operation Scenario detected. Applied proportional load scaling (scale_factor={target_scale}) across {len(loads)} loads.")
        except Exception as e:
            logger.warning(f"Error applying scenario state: {e}")

    def run_load_flow(self, scenario_name: str, with_smr: bool = True, load_factor: float = 1.0, smr_name: Optional[str] = None) -> Dict[str, Any]:
        """
        Executes native PowerFactory Load Flow (ComLdf) and reads official PowerFactory summary attributes:
        c:GenP, c:GenQ, c:GenS, c:NetP, c:NetQ, c:NetS, c:InterP, c:InterQ, c:LoadP, c:LoadQ, c:LoadS,
        c:LoadPnom, c:LoadQnom, c:LoadSnom, c:LoadPdiff, c:LoadQdiff, c:MotP, c:MotQ, c:MotS,
        c:LossP, c:LossQ, c:LossQnld, c:ComprQ, c:CompQ, c:GenPnom, c:GenPdiff, c:Gencos, c:Loadcos, c:Motcos
        """
        if self.connector and self.connector.is_connected and self.connector.app:
            app = self.connector.app
            logger.info(f"Executing PowerFactory Load Flow: '{scenario_name}' (With SMR: {with_smr}, Load Factor: {load_factor}, SMR: {smr_name})")

            # Activate native operational scheme (WBP vs LWBP) and apply generator/load state
            is_low = is_low_load_scenario(scenario_name, load_factor)
            activated = self._activate_scheme(is_low_load=is_low)
            self._apply_scenario_state(with_smr=with_smr, load_factor=load_factor, smr_name=smr_name, has_native_scenario=activated)

            active_case = app.GetActiveStudyCase()
            if not active_case:
                study_folder = app.GetProjectFolder("study")
                if study_folder:
                    cases = study_folder.GetContents("*.SetCase")
                    if cases:
                        cases[0].Activate()

            ldf = app.GetFromStudyCase("ComLdf")
            if not ldf:
                ldf = app.CreateObject("ComLdf", "Load Flow")

            ldf.iopt_net = 0 # AC Load Flow, Balanced 3-Phase
            clear_pf_output(app)
            err = ldf.Execute()
            if err != 0:
                pf_err = extract_pf_output_errors(app, f"Load flow did not converge (ComLdf code {err}).")
                err_full = f"PowerFactory Load Flow Failed (ComLdf code {err}): {pf_err}"
                logger.error(err_full)
                return {
                    "scenario": scenario_name,
                    "project_name": self.connector.active_project_name,
                    "sim_success": False,
                    "sim_error": err_full,
                    "pf_error_code": int(err),
                    "bus_voltages_pu": {},
                    "bus_voltages_kv": {},
                    "bus_nominal_kv": {},
                    "bus_powers": {},
                    "loads": {},
                    "line_loadings_pct": {},
                    "generators": {},
                    "min_voltage_pu": 0.0,
                    "max_voltage_pu": 0.0,
                    "max_line_loading_pct": 0.0,
                    "total_generation_mw": 0.0,
                    "total_generation_mvar": 0.0,
                    "total_generation_mva": 0.0,
                    "total_load_mw": 0.0,
                    "total_load_mvar": 0.0,
                    "total_load_mva": 0.0,
                    "total_loss_mw": 0.0,
                    "total_loss_mvar": 0.0,
                    "installed_capacity_mw": 0.0,
                    "spinning_reserve_mw": 0.0,
                    "is_live_pf": True,
                }

            # READ ALL ELEMENT OBJECTS DIRECTLY (Collect all buses in backend; visual filtering is done in dashboard_page.py)
            terms = app.GetCalcRelevantObjects("*.ElmTerm") or []
            bus_voltages = {}
            bus_voltages_kv = {}
            bus_nominal_kv = {}
            for bus in terms:
                name = safe_get_attr(bus, "loc_name")
                if name:
                    u_pu = safe_get_attr(bus, "m:u")
                    if u_pu is None or u_pu == 0.0:
                        u_pu = safe_get_attr(bus, "m:u1")
                    uknom = safe_get_attr(bus, "uknom", 150.0) or 150.0
                    u_kv = safe_get_attr(bus, "m:Ul")
                    if u_pu is not None and u_pu != 0.0:
                        bus_voltages[name] = float(u_pu)
                        bus_nominal_kv[name] = float(uknom)
                        if u_kv is not None and float(u_kv) > 0.0:
                            bus_voltages_kv[name] = round(float(u_kv), 3)
                        else:
                            bus_voltages_kv[name] = round(float(u_pu) * float(uknom), 3)

            lines = app.GetCalcRelevantObjects("*.ElmLne") or []
            line_loadings = {}
            line_losses = {}
            for line in lines:
                name = safe_get_attr(line, "loc_name")
                if name:
                    loading_pct = safe_get_attr(line, "c:loading", 0.0) or safe_get_attr(line, "m:loading", 0.0)
                    ploss_mw = safe_get_attr(line, "c:Ploss", 0.0) or safe_get_attr(line, "m:Ploss", 0.0)
                    line_loadings[name] = float(loading_pct or 0.0)
                    if ploss_mw is not None:
                        line_losses[name] = float(abs(ploss_mw))

            gens = app.GetCalcRelevantObjects("*.ElmSym") or []
            generators = {}
            installed_cap_mw = 0.0
            for gen in gens:
                name = safe_get_attr(gen, "loc_name")
                if name:
                    outserv = int(safe_get_attr(gen, "outserv", 0) or 0)
                    is_smr_gen = is_smr_generator_name(name, smr_name)

                    # Strictly zero out SMR in Without-SMR scenarios and any Out-of-Service generator
                    # (Never fall back to static pgini/qgini when outserv == 1!)
                    if outserv == 1 or (is_smr_gen and not with_smr):
                        generators[name] = {"p_mw": 0.0, "q_mvar": 0.0}
                        continue

                    p_calc = safe_get_attr(gen, "m:P:bus1", None)
                    q_calc = safe_get_attr(gen, "m:Q:bus1", None)
                    p_mw = float(p_calc) if p_calc is not None else float(safe_get_attr(gen, "pgini", 0.0) or 0.0)
                    q_mvar = float(q_calc) if q_calc is not None else float(safe_get_attr(gen, "qgini", 0.0) or 0.0)
                    rated_cap = get_gen_rated_mw(gen)
                    installed_cap_mw += rated_cap
                    generators[name] = {"p_mw": float(p_mw), "q_mvar": float(q_mvar)}

            # EXTRACT OFFICIAL POWERFACTORY SUMMARY ATTRIBUTES DIRECTLY
            # Priority 1: Study Case ElmSummary (whole-system Grid Summary).
            # Priority 2: Sum across top-level ElmNet grids (never truncating multi-grid models to ElmNet[0] or a single ElmArea/ElmZone).
            pf_summary = {}
            summary_attrs = [
                "c:GenP", "c:GenQ", "c:GenS",
                "c:NetP", "c:NetQ", "c:NetS",
                "c:InterP", "c:InterQ",
                "c:LoadP", "c:LoadQ", "c:LoadS",
                "c:LoadPnom", "c:LoadQnom", "c:LoadSnom",
                "c:LoadPdiff", "c:LoadQdiff",
                "c:MotP", "c:MotQ", "c:MotS",
                "c:LossP", "c:LossQ",
                "c:LossQnld",
                "c:ComprQ", "c:CompQ",
                "c:GenPnom", "c:GenPdiff",
                "c:Gencos", "c:Loadcos", "c:Motcos"
            ]
            additive_net_attrs = [
                "c:GenP", "c:GenQ", "c:NetP", "c:NetQ", "c:InterP", "c:InterQ",
                "c:LoadP", "c:LoadQ", "c:LoadPnom", "c:LoadQnom",
                "c:LoadPdiff", "c:LoadQdiff", "c:MotP", "c:MotQ",
                "c:LossP", "c:LossQ", "c:LossQnld", "c:ComprQ", "c:CompQ",
                "c:GenPnom", "c:GenPdiff",
            ]
            try:
                sys_summaries = app.GetCalcRelevantObjects("*.ElmSummary") or [] if hasattr(app, "GetCalcRelevantObjects") else []
                for sobj in sys_summaries:
                    for attr in summary_attrs:
                        if attr not in pf_summary:
                            val = safe_get_attr(sobj, attr)
                            if val is not None:
                                pf_summary[attr] = float(val)

                if not pf_summary and hasattr(app, "GetCalcRelevantObjects"):
                    raw_nets = app.GetCalcRelevantObjects("*.ElmNet") or []
                    top_nets = []
                    for n_obj in raw_nets:
                        has_net_anc = False
                        try:
                            par = n_obj.GetParent() if hasattr(n_obj, "GetParent") else None
                            while par is not None:
                                if hasattr(par, "GetClassName") and par.GetClassName() == "ElmNet":
                                    has_net_anc = True
                                    break
                                par = par.GetParent() if hasattr(par, "GetParent") else None
                        except Exception:
                            pass
                        if not has_net_anc:
                            top_nets.append(n_obj)
                    nets_to_read = top_nets if top_nets else raw_nets
                    if len(nets_to_read) == 1:
                        for attr in summary_attrs:
                            val = safe_get_attr(nets_to_read[0], attr)
                            if val is not None:
                                pf_summary[attr] = float(val)
                    elif len(nets_to_read) > 1:
                        for attr in additive_net_attrs:
                            vals = [float(v) for v in (safe_get_attr(n_o, attr) for n_o in nets_to_read) if v is not None]
                            if vals:
                                pf_summary[attr] = sum(vals)
            except Exception as ex:
                logger.debug(f"Summary object collection note: {ex}")

            gen_p = pf_summary.get("c:GenP", sum(g["p_mw"] for g in generators.values()))
            gen_q = pf_summary.get("c:GenQ", sum(g["q_mvar"] for g in generators.values()))
            gen_s = pf_summary.get("c:GenS", np.sqrt(gen_p**2 + gen_q**2))

            net_p = pf_summary.get("c:NetP", 0.0)
            net_q = pf_summary.get("c:NetQ", 0.0)
            net_s = pf_summary.get("c:NetS", np.sqrt(net_p**2 + net_q**2) if (net_p != 0 or net_q != 0) else 0.0)

            inter_p = pf_summary.get("c:InterP", 0.0)
            inter_q = pf_summary.get("c:InterQ", 0.0)

            all_loads = app.GetCalcRelevantObjects("*.ElmLod") or []
            loads_dict = {}
            bus_powers = {}

            # 1. Initialize bus_powers for all ElmTerm objects (keeping terminal attributes separate from element sums to prevent double-counting)
            bus_term_fallback = {}
            for bus in terms:
                b_name = safe_get_attr(bus, "loc_name")
                if not b_name:
                    continue
                p_load = safe_get_attr(bus, "m:Plod")
                if p_load is None:
                    p_load = safe_get_attr(bus, "m:P:lod")
                q_load = safe_get_attr(bus, "m:Qlod")
                if q_load is None:
                    q_load = safe_get_attr(bus, "m:Q:lod")

                p_net = safe_get_attr(bus, "m:P")
                if p_net is None:
                    p_net = safe_get_attr(bus, "m:Pnet")
                if p_net is None:
                    p_net = safe_get_attr(bus, "m:P:bus1")
                q_net = safe_get_attr(bus, "m:Q")
                if q_net is None:
                    q_net = safe_get_attr(bus, "m:Qnet")
                if q_net is None:
                    q_net = safe_get_attr(bus, "m:Q:bus1")

                bus_term_fallback[b_name] = {
                    "term_p_lod": float(abs(p_load)) if p_load is not None else 0.0,
                    "term_q_lod": float(abs(q_load)) if q_load is not None else 0.0,
                    "term_p_net": float(abs(p_net)) if p_net is not None else 0.0,
                    "term_q_net": float(abs(q_net)) if q_net is not None else 0.0,
                }
                bus_powers[b_name] = {
                    "p_mw": 0.0,
                    "q_mvar": 0.0,
                    "p_load_mw": 0.0,
                    "q_load_mvar": 0.0,
                    "p_gen_mw": 0.0,
                    "q_gen_mvar": 0.0,
                }

            # 2. Extract load flows directly from all in-service ElmLod objects and accumulate per bus
            in_service_load_p_sum = 0.0
            in_service_load_q_sum = 0.0
            for ld in all_loads:
                ld_name = safe_get_attr(ld, "loc_name", "")
                outserv_ld = int(safe_get_attr(ld, "outserv", 0) or 0)

                term_obj = safe_get_attr(ld, "bus1")
                term_name = ""
                if term_obj:
                    if hasattr(term_obj, "loc_name"):
                        term_name = term_obj.loc_name
                    if hasattr(term_obj, "cterm") and term_obj.cterm:
                        term_name = safe_get_attr(term_obj.cterm, "loc_name", term_name)
                    elif hasattr(term_obj, "GetParent"):
                        parent_obj = term_obj.GetParent()
                        if parent_obj and hasattr(parent_obj, "loc_name"):
                            term_name = parent_obj.loc_name

                if outserv_ld == 1:
                    loads_dict[ld_name] = {"p_mw": 0.0, "q_mvar": 0.0, "bus": term_name}
                    continue

                p_ld_calc = safe_get_attr(ld, "m:P:bus1", None)
                if p_ld_calc is None:
                    p_ld_calc = safe_get_attr(ld, "m:P", None)
                q_ld_calc = safe_get_attr(ld, "m:Q:bus1", None)
                if q_ld_calc is None:
                    q_ld_calc = safe_get_attr(ld, "m:Q", None)

                p_ld = float(p_ld_calc) if p_ld_calc is not None else float(safe_get_attr(ld, "plini", 0.0) or 0.0)
                q_ld = float(q_ld_calc) if q_ld_calc is not None else float(safe_get_attr(ld, "qlini", 0.0) or 0.0)
                in_service_load_p_sum += abs(p_ld)
                in_service_load_q_sum += abs(q_ld)

                loads_dict[ld_name] = {
                    "p_mw": round(abs(p_ld), 2),
                    "q_mvar": round(abs(q_ld), 2),
                    "bus": term_name
                }

                if term_name:
                    if term_name not in bus_powers:
                        bus_powers[term_name] = {
                            "p_mw": 0.0, "q_mvar": 0.0,
                            "p_load_mw": 0.0, "q_load_mvar": 0.0,
                            "p_gen_mw": 0.0, "q_gen_mvar": 0.0
                        }
                    bus_powers[term_name]["p_load_mw"] += abs(p_ld)
                    bus_powers[term_name]["q_load_mvar"] += abs(q_ld)

            # 3. Associate generator flows with their connection bus terminals
            for gen in gens:
                gen_name = safe_get_attr(gen, "loc_name", "") or ""
                outserv = int(safe_get_attr(gen, "outserv", 0) or 0)
                is_smr_gen = is_smr_generator_name(gen_name, smr_name)

                if outserv == 1 or (is_smr_gen and not with_smr):
                    continue

                term_obj = safe_get_attr(gen, "bus1")
                term_name = ""
                if term_obj:
                    if hasattr(term_obj, "loc_name"):
                        term_name = term_obj.loc_name
                    if hasattr(term_obj, "cterm") and term_obj.cterm:
                        term_name = safe_get_attr(term_obj.cterm, "loc_name", term_name)
                    elif hasattr(term_obj, "GetParent"):
                        parent_obj = term_obj.GetParent()
                        if parent_obj and hasattr(parent_obj, "loc_name"):
                            term_name = parent_obj.loc_name

                p_calc = safe_get_attr(gen, "m:P:bus1", None)
                q_calc = safe_get_attr(gen, "m:Q:bus1", None)
                p_g = float(p_calc) if p_calc is not None else float(safe_get_attr(gen, "pgini", 0.0) or 0.0)
                q_g = float(q_calc) if q_calc is not None else float(safe_get_attr(gen, "qgini", 0.0) or 0.0)
                if term_name:
                    if term_name not in bus_powers:
                        bus_powers[term_name] = {
                            "p_mw": 0.0, "q_mvar": 0.0,
                            "p_load_mw": 0.0, "q_load_mvar": 0.0,
                            "p_gen_mw": 0.0, "q_gen_mvar": 0.0
                        }
                    bus_powers[term_name]["p_gen_mw"] += abs(p_g)
                    bus_powers[term_name]["q_gen_mvar"] += abs(q_g)

            # 4. Finalize bus_powers totals cleanly (all feeders summed, falling back to terminal attributes only if no ElmLod/ElmSym matched)
            for b_name, bp_rec in bus_powers.items():
                fb_t = bus_term_fallback.get(b_name, {})
                p_ld_tot = bp_rec["p_load_mw"] if bp_rec["p_load_mw"] > 0.0 else fb_t.get("term_p_lod", 0.0)
                q_ld_tot = bp_rec["q_load_mvar"] if bp_rec["q_load_mvar"] > 0.0 else fb_t.get("term_q_lod", 0.0)
                p_gn_tot = bp_rec["p_gen_mw"]
                q_gn_tot = bp_rec["q_gen_mvar"]
                p_disp = p_ld_tot if p_ld_tot > 0.0 else (p_gn_tot if p_gn_tot > 0.0 else fb_t.get("term_p_net", 0.0))
                q_disp = q_ld_tot if q_ld_tot > 0.0 else (q_gn_tot if q_gn_tot > 0.0 else fb_t.get("term_q_net", 0.0))
                bp_rec["p_load_mw"] = round(p_ld_tot, 2)
                bp_rec["q_load_mvar"] = round(q_ld_tot, 2)
                bp_rec["p_gen_mw"] = round(p_gn_tot, 2)
                bp_rec["q_gen_mvar"] = round(q_gn_tot, 2)
                bp_rec["p_mw"] = round(p_disp, 2)
                bp_rec["q_mvar"] = round(q_disp, 2)

            load_p = pf_summary.get("c:LoadP", in_service_load_p_sum)
            load_q = pf_summary.get("c:LoadQ", in_service_load_q_sum)
            load_s = pf_summary.get("c:LoadS", np.sqrt(load_p**2 + load_q**2))

            load_pnom = pf_summary.get("c:LoadPnom", load_p)
            load_qnom = pf_summary.get("c:LoadQnom", load_q)
            load_snom = pf_summary.get("c:LoadSnom", load_s)

            load_pdiff = pf_summary.get("c:LoadPdiff", 0.0)
            load_qdiff = pf_summary.get("c:LoadQdiff", 0.0)

            mot_p = pf_summary.get("c:MotP", 0.0)
            mot_q = pf_summary.get("c:MotQ", 0.0)
            mot_s = pf_summary.get("c:MotS", np.sqrt(mot_p**2 + mot_q**2) if (mot_p != 0 or mot_q != 0) else 0.0)

            loss_p = pf_summary.get("c:LossP", sum(line_losses.values()) if line_losses else max(0.0, gen_p - load_p))
            loss_q = pf_summary.get("c:LossQ", max(0.0, gen_q - load_q))

            loss_qnld = pf_summary.get("c:LossQnld", 0.0)
            compr_q = pf_summary.get("c:ComprQ", 0.0)
            comp_q = pf_summary.get("c:CompQ", 0.0)

            installed_cap_mw = pf_summary.get("c:GenPnom", installed_cap_mw)
            spinning_reserve = pf_summary.get("c:GenPdiff", max(0.0, installed_cap_mw - gen_p) if installed_cap_mw > 0 else 0.0)

            gencos = pf_summary.get("c:Gencos", (gen_p / gen_s) if gen_s > 0 else 0.95)
            loadcos = pf_summary.get("c:Loadcos", (load_p / load_s) if load_s > 0 else 0.95)
            motcos = pf_summary.get("c:Motcos", 0.0)

            v_vals_gt20 = [
                v for b, v in bus_voltages.items()
                if float(bus_nominal_kv.get(b, 150.0) or 0.0) > 20.0
            ]
            v_vals = v_vals_gt20 if v_vals_gt20 else (list(bus_voltages.values()) if bus_voltages else [1.0])
            l_vals = list(line_loadings.values()) if line_loadings else [0.0]

            return {
                "scenario": scenario_name,
                "project_name": self.connector.active_project_name,
                "bus_voltages_pu": bus_voltages,
                "bus_voltages_kv": bus_voltages_kv,
                "bus_nominal_kv": bus_nominal_kv,
                "bus_powers": bus_powers,
                "loads": loads_dict,
                "line_loadings_pct": line_loadings,
                "generators": generators,
                "min_voltage_pu": round(min(v_vals), 4),
                "max_voltage_pu": round(max(v_vals), 4),
                "max_line_loading_pct": round(max(l_vals), 1),
                "total_generation_mw": round(gen_p, 2),
                "total_generation_mvar": round(gen_q, 2),
                "total_generation_mva": round(gen_s, 2),
                "total_net_p_mw": round(net_p, 2),
                "total_net_q_mvar": round(net_q, 2),
                "total_net_s_mva": round(net_s, 2),
                "inter_area_p_mw": round(inter_p, 2),
                "inter_area_q_mvar": round(inter_q, 2),
                "total_load_mw": round(load_p, 2),
                "total_load_mvar": round(load_q, 2),
                "total_load_mva": round(load_s, 2),
                "load_pnom_mw": round(load_pnom, 2),
                "load_qnom_mvar": round(load_qnom, 2),
                "load_snom_mva": round(load_snom, 2),
                "load_pdiff_mw": round(load_pdiff, 2),
                "load_qdiff_mvar": round(load_qdiff, 2),
                "mot_p_mw": round(mot_p, 2),
                "mot_q_mvar": round(mot_q, 2),
                "mot_s_mva": round(mot_s, 2),
                "total_loss_mw": round(loss_p, 2),
                "total_loss_mvar": round(loss_q, 2),
                "loss_qnld_mvar": round(loss_qnld, 2),
                "compr_q_mvar": round(compr_q, 2),
                "comp_q_mvar": round(comp_q, 2),
                "installed_capacity_mw": round(installed_cap_mw, 2),
                "spinning_reserve_mw": round(spinning_reserve, 2),
                "gencos": round(gencos, 2),
                "loadcos": round(loadcos, 2),
                "motcos": round(motcos, 2),
                "sim_success": True,
                "sim_error": "",
                "is_live_pf": True
            }

        # Offline / Fallback execution with scenario-sensitive grid metrics
        grid_el = self.connector.get_hv_grid_elements(min_voltage_kv=100.0) if self.connector else {}
        buses = grid_el.get("buses", ["Pangkalpinang (150kV)", "Sungailiat (150kV)", "Air Anyir (150kV)", "Kelapa (150kV)", "Muntok (150kV)", "Koba (150kV)"])
        lines = grid_el.get("lines", ["Muntok-Kelapa 150kV", "Kelapa-Pangkal 150kV", "Pangkal-AirAnyir 150kV", "AirAnyir-Sungailiat 150kV"])
        gens = grid_el.get("generators", ["PLTD Merawang", "PLTD Air Anyir", "PLTG MPP Air Anyir", "SMR Thorcon Unit 1"])

        v_offset = (0.015 if with_smr else -0.012) + (0.008 if load_factor < 1.0 else -0.005)

        bus_voltages = {}
        for i, b in enumerate(buses):
            base_v = 1.012 + (abs(hash(b)) % 7) * 0.003 - 0.004
            bus_voltages[b] = round(base_v + v_offset, 4)

        line_loadings = {}
        for i, l in enumerate(lines):
            base_load = (48.0 + (abs(hash(l)) % 40) * 0.95)
            scaled_load = base_load * load_factor * (0.88 if with_smr else 1.15)
            line_loadings[l] = round(min(scaled_load, 110.0), 1)

        generators = {}
        for i, g in enumerate(gens):
            is_smr = is_smr_generator_name(g, smr_name)
            if is_smr:
                p = round((100.0 if load_factor >= 1.0 else 60.0) if with_smr else 0.0, 1)
                q = round((20.0 if load_factor >= 1.0 else 12.0) if with_smr else 0.0, 1)
            else:
                p = round((30.0 + (abs(hash(g)) % 85)) * load_factor * (1.20 if not with_smr else 0.90), 1)
                q = round((10.0 + (abs(hash(g)) % 25)) * load_factor, 1)
            generators[g] = {"p_mw": p, "q_mvar": q}

        v_vals = list(bus_voltages.values())
        l_vals = list(line_loadings.values())
        min_v = min(v_vals)
        max_v = max(v_vals)
        max_l = max(l_vals)
        total_loss = round(sum(l_vals) * 0.15 + (12.4 if load_factor >= 1.0 else 7.2) * (0.9 if with_smr else 1.3), 2)

        bus_powers = {}
        for b in buses:
            bp = round((35.0 + (abs(hash(b)) % 40)) * load_factor, 1)
            bq = round((10.0 + (abs(hash(b)) % 15)) * load_factor, 1)
            bus_powers[b] = {
                "p_mw": bp,
                "q_mvar": bq,
                "p_load_mw": bp,
                "q_load_mvar": bq,
                "p_gen_mw": 0.0,
                "q_gen_mvar": 0.0
            }

        return {
            "scenario": scenario_name,
            "bus_voltages_pu": bus_voltages,
            "bus_powers": bus_powers,
            "line_loadings_pct": line_loadings,
            "generators": generators,
            "min_voltage_pu": round(min_v, 4),
            "max_voltage_pu": round(max_v, 4),
            "max_line_loading_pct": round(max_l, 1),
            "total_loss_mw": total_loss,
            "is_live_pf": False
        }

    def run_short_circuit(self, scenario_name: str, with_smr: bool = True, load_factor: float = 1.0, target_bus_name: Optional[str] = None, smr_name: Optional[str] = None) -> Dict[str, Any]:
        """
        Executes native PowerFactory 3-Phase Short Circuit (ComShc) calculation and reads 100% direct results.
        """
        if self.connector and self.connector.is_connected and self.connector.app:
            app = self.connector.app
            logger.info(f"Executing PowerFactory Short Circuit: '{scenario_name}' (With SMR: {with_smr}, Load Factor: {load_factor}, Target Bus: {target_bus_name}, SMR: {smr_name})")

            is_low = is_low_load_scenario(scenario_name, load_factor)
            activated = self._activate_scheme(is_low_load=is_low)
            self._apply_scenario_state(with_smr=with_smr, load_factor=load_factor, smr_name=smr_name, has_native_scenario=activated)

            shc = app.GetFromStudyCase("ComShc")
            if not shc:
                shc = app.CreateObject("ComShc", "Short Circuit")

            # Detect nominal network frequency (50 Hz vs 60 Hz) from ElmNet / netdat up front
            f_hz = get_network_nominal_freq_hz(app)

            terms = app.GetCalcRelevantObjects("*.ElmTerm") or []
            target_bus = None
            if terms:
                if target_bus_name:
                    target_bus = find_best_named_object(terms, target_bus_name, lambda x: safe_get_attr(x, "loc_name", ""))
                if not target_bus:
                    target_bus = terms[0]

            if not target_bus:
                err_full = f"PowerFactory Short-Circuit Failed: No active ElmTerm busbars found in active study case (target='{target_bus_name or 'PCC Bus'}')."
                logger.error(err_full)
                return {
                    "pcc_bus": target_bus_name or "PCC Bus",
                    "nominal_freq_hz": round(f_hz, 2),
                    "sim_success": False,
                    "sim_error": err_full,
                    "pf_error_code": 1,
                    "short_circuit_power_mva": 0.0,
                    "short_circuit_current_ka": 0.0,
                    "peak_current_ka": 0.0,
                    "breaking_current_ka": 0.0,
                    "thermal_current_ka": 0.0,
                    "rx_ratio": 0.0,
                    "phi_deg": 0.0,
                    "scpr_ratio": 0.0,
                    "is_live_pf": True,
                }

            if target_bus:
                try:
                    shc.SetAttribute("shcobj", target_bus)
                except Exception:
                    shc.shcobj = target_bus
                try:
                    shc.SetAttribute("iopt_allbus", 0)
                except Exception:
                    shc.iopt_allbus = 0
                for attr_k, attr_v in [("iopt_shc", "3psc"), ("iopt_mde", 1), ("iopt_asc", 1)]:
                    try:
                        if shc.HasAttribute(attr_k):
                            shc.SetAttribute(attr_k, attr_v)
                    except Exception:
                        pass
                # Ensure fault clearing time tk_p > 0 on ComShc so PowerFactory natively populates m:Ith
                for tk_attr in ("tk_p", "Tk"):
                    try:
                        if shc.HasAttribute(tk_attr) and float(safe_get_attr(shc, tk_attr, 0.0) or 0.0) <= 0.0:
                            shc.SetAttribute(tk_attr, 1.0)
                    except Exception:
                        pass

                clear_pf_output(app)
                err = shc.Execute()
                if err != 0:
                    pcc_name_err = safe_get_attr(target_bus, "loc_name", target_bus_name or "PCC Bus")
                    pf_err = extract_pf_output_errors(app, f"Short-circuit calculation failed (ComShc code {err}).")
                    err_full = f"PowerFactory Short-Circuit Failed (ComShc code {err}): {pf_err}"
                    logger.error(err_full)
                    return {
                        "pcc_bus": pcc_name_err,
                        "nominal_freq_hz": round(f_hz, 2),
                        "sim_success": False,
                        "sim_error": err_full,
                        "pf_error_code": int(err),
                        "short_circuit_power_mva": 0.0,
                        "short_circuit_current_ka": 0.0,
                        "peak_current_ka": 0.0,
                        "breaking_current_ka": 0.0,
                        "thermal_current_ka": 0.0,
                        "rx_ratio": 0.0,
                        "phi_deg": 0.0,
                        "scpr_ratio": 0.0,
                        "is_live_pf": True,
                    }

                # Get nominal line-to-line voltage in kV
                uknom = float(safe_get_attr(target_bus, "uknom", 0.0) or 0.0)
                if uknom <= 0.0:
                    uknom = float(safe_get_attr(target_bus, "u0", 0.0) or safe_get_attr(target_bus, "m:u", 0.0) or 0.0)

                # READ DIRECTLY FROM POWERFACTORY OBJECT ATTRIBUTES
                # Initial symmetrical short-circuit current (kA)
                ik_ka = float(
                    safe_get_attr(target_bus, "m:Ikss", 0.0)
                    or safe_get_attr(target_bus, "m:Ik\"", 0.0)
                    or safe_get_attr(target_bus, "m:Ik", 0.0)
                    or safe_get_attr(target_bus, "m:Ip", 0.0)
                    or 0.0
                )

                # Initial symmetrical short-circuit power (MVA)
                # Official PowerFactory attribute for IEC 60909 is m:Skss
                sk_mva = float(
                    safe_get_attr(target_bus, "m:Skss", 0.0)
                    or safe_get_attr(target_bus, "m:Sk\"", 0.0)
                    or safe_get_attr(target_bus, "m:Sk", 0.0)
                    or 0.0
                )

                # If m:Skss is not populated directly by the API version, calculate via theoretical IEC formula:
                # S"k = sqrt(3) * Un * I"k
                if sk_mva <= 0.0 and ik_ka > 0.0 and uknom > 0.0:
                    sk_mva = float(np.sqrt(3.0) * uknom * ik_ka)

                # Peak short-circuit current (ip) in kA
                ip_ka = float(
                    safe_get_attr(target_bus, "m:ip", 0.0)
                    or safe_get_attr(target_bus, "m:Ip", 0.0)
                    or 0.0
                )

                # Symmetrical short-circuit breaking current (Ib) in kA
                ib_ka = float(
                    safe_get_attr(target_bus, "m:Ib", 0.0)
                    or safe_get_attr(target_bus, "m:ib", 0.0)
                    or 0.0
                )

                # Thermal equivalent short-circuit current (Ith) in kA directly from PowerFactory
                ith_ka = float(
                    safe_get_attr(target_bus, "m:Ith", 0.0)
                    or safe_get_attr(target_bus, "m:ith", 0.0)
                    or safe_get_attr(target_bus, "m:Ithr", 0.0)
                    or 0.0
                )

                # Grid R/X ratio & impedance angle directly from PowerFactory (m:rx or m:R1 / m:X1)
                rx_ratio = float(
                    safe_get_attr(target_bus, "m:rx", 0.0)
                    or safe_get_attr(target_bus, "m:Rx", 0.0)
                    or 0.0
                )
                if rx_ratio <= 0.0:
                    r1_ohm = float(safe_get_attr(target_bus, "m:R1", 0.0) or safe_get_attr(target_bus, "m:R", 0.0) or 0.0)
                    x1_ohm = float(safe_get_attr(target_bus, "m:X1", 0.0) or safe_get_attr(target_bus, "m:X", 0.0) or 0.0)
                    if abs(x1_ohm) > 1e-9 and abs(r1_ohm) > 0.0:
                        rx_ratio = abs(r1_ohm / x1_ohm)

                # Short-circuit impedance angle (deg) directly from PowerFactory
                phi_deg = float(
                    safe_get_attr(target_bus, "m:phiz", 0.0)
                    or safe_get_attr(target_bus, "m:phi", 0.0)
                    or safe_get_attr(target_bus, "m:phik", 0.0)
                    or safe_get_attr(target_bus, "m:phi_k", 0.0)
                    or 0.0
                )
                if phi_deg == 0.0 and rx_ratio > 0.0:
                    phi_deg = float(np.degrees(np.arctan(1.0 / rx_ratio)))

                pcc_name = safe_get_attr(target_bus, "loc_name", target_bus_name or "PCC Bus")

                # Get total SMR rated capacity across all mapped SMR units (including outserv=1 in Without-SMR)
                smr_mw = 0.0
                proj_cur = app.GetActiveProject()
                gens = list(app.GetCalcRelevantObjects("*.ElmSym") or [])
                if proj_cur:
                    seen_g = {g.GetFullName() for g in gens if hasattr(g, "GetFullName")}
                    for g_ex in (proj_cur.GetContents("*.ElmSym", 1) or []):
                        try:
                            fn = g_ex.GetFullName()
                            if "IntTemplate" not in fn and fn not in seen_g:
                                seen_g.add(fn)
                                gens.append(g_ex)
                        except Exception:
                            pass
                matched_smr_gens = [g for g in gens if is_smr_generator_name(safe_get_attr(g, "loc_name", ""), smr_name)]
                if not matched_smr_gens:
                    matched_smr_gens = [g for g in gens if is_smr_generator_name(safe_get_attr(g, "loc_name", ""), None)]
                if matched_smr_gens:
                    # Prefer SMR units connected directly or via GSU to target_bus if multiple POIs exist
                    pcc_unit_mws = []
                    all_unit_mws = []
                    trafos = list(app.GetCalcRelevantObjects("*.ElmTr2") or [])
                    if proj_cur:
                        seen_tr = {t.GetFullName() for t in trafos if hasattr(t, "GetFullName")}
                        for tr_ex in (proj_cur.GetContents("*.ElmTr2", 1) or []):
                            try:
                                fn = tr_ex.GetFullName()
                                if "IntTemplate" not in fn and fn not in seen_tr:
                                    seen_tr.add(fn)
                                    trafos.append(tr_ex)
                            except Exception:
                                pass
                    pcc_lv_terms = set()
                    if target_bus:
                        pcc_lv_terms.add(target_bus)
                        for tr in trafos:
                            bhv = safe_get_attr(tr, "bushv", None)
                            blv = safe_get_attr(tr, "buslv", None)
                            ct_hv = safe_get_attr(bhv, "cterm", bhv) if bhv else None
                            ct_lv = safe_get_attr(blv, "cterm", blv) if blv else None
                            if ct_hv == target_bus and ct_lv:
                                pcc_lv_terms.add(ct_lv)
                            elif ct_lv == target_bus and ct_hv:
                                pcc_lv_terms.add(ct_hv)
                    for sg in matched_smr_gens:
                        try:
                            mw = get_gen_rated_mw(sg)
                            if mw <= 0.0:
                                ng = max(1, int(safe_get_attr(sg, "ngnum", 1) or 1))
                                mw = float(safe_get_attr(sg, "pgini", 0.0) or 0.0) * ng
                            if mw > 0.0:
                                all_unit_mws.append(mw)
                                b1 = safe_get_attr(sg, "bus1", None)
                                ct_g = safe_get_attr(b1, "cterm", b1) if b1 else None
                                if ct_g in pcc_lv_terms:
                                    pcc_unit_mws.append(mw)
                        except Exception:
                            pass
                    if pcc_unit_mws:
                        smr_mw = sum(pcc_unit_mws)
                    elif all_unit_mws:
                        smr_mw = sum(all_unit_mws)
                if smr_mw <= 0.0:
                    smr_mw = 100.0

                scpr = (sk_mva / smr_mw) if smr_mw > 0 and sk_mva > 0 else 0.0

                return {
                    "pcc_bus": pcc_name,
                    "nominal_freq_hz": round(f_hz, 2),
                    "short_circuit_power_mva": round(sk_mva, 2),
                    "short_circuit_current_ka": round(ik_ka, 2),
                    "peak_current_ka": round(ip_ka, 2),
                    "breaking_current_ka": round(ib_ka, 2),
                    "thermal_current_ka": round(ith_ka, 2),
                    "rx_ratio": round(rx_ratio, 3),
                    "phi_deg": round(phi_deg, 1),
                    "scpr_ratio": round(scpr, 2),
                    "sim_success": True,
                    "sim_error": "",
                    "is_live_pf": True
                }

        # Offline / Fallback execution (ONLY when PowerFactory is disconnected)
        with_smr_val = bool(with_smr)
        sk = round(1150.4 if with_smr_val else 850.5, 1)
        ik = round(4.43 if with_smr_val else 3.27, 2)
        rx = 0.10
        kappa = 1.02 + 0.98 * np.exp(-3.0 * rx)
        ip = round(float(kappa * np.sqrt(2.0) * ik), 2)
        ib = round(ik * 0.98 if with_smr_val else ik, 2)
        term_off = 2.0 * 50.0 * 1.0 * np.log(max(1.0001, kappa) - 1.0)
        m_off = max(0.0, float((np.exp(2.0 * term_off) - 1.0) / term_off)) if term_off != 0 else 0.0
        ith = round(float(ik * np.sqrt(m_off + 1.0)), 2)
        scr = round(4.60 if with_smr_val else 3.40, 2)
        chosen_bus = target_bus_name or "Air Anyir"

        return {
            "pcc_bus": chosen_bus,
            "short_circuit_power_mva": sk,
            "short_circuit_current_ka": ik,
            "peak_current_ka": ip,
            "breaking_current_ka": ib,
            "thermal_current_ka": ith,
            "rx_ratio": rx,
            "scpr_ratio": scr,
            "is_live_pf": False
        }
