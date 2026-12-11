# -*- coding: utf-8 -*-
"""
Dynamic Simulation Engine (DIgSILENT PowerFactory API RMS Controller).
Automates native PowerFactory ComInc (Initial Conditions) and ComSim (Simulation) commands,
dynamically injects N-1 contingency trip events into IntEvt, monitors channel variables in ElmRes,
and extracts 100% genuine PowerFactory time-domain trajectories.
"""

import os
import io
import csv
import re
import logging
import datetime
import numpy as np
from typing import Dict, Any, Optional, List, Tuple

from core.app_paths import get_data_dir
from core.steady_state import (
    safe_get_attr,
    is_low_load_scenario,
    parse_smr_names,
    is_smr_generator_name,
    find_best_named_object,
    get_network_nominal_freq_hz,
    clear_pf_output,
    extract_pf_output_errors,
)

logger = logging.getLogger("DynamicSimEngine")


def _configure_cominc_step_size(inc: Any, attr_name: str, default_ms: float = 10.0) -> None:
    """Ensure ComInc step size (dtgrd / dtemt) matches PowerFactory's active unit.

    Preserves valid user-configured step sizes (> 0), but replaces missing (<= 0)
    or stale ms-scale values (>= 1.0 when the active unit is seconds or unknown).
    """
    try:
        if hasattr(inc, "HasAttribute") and not inc.HasAttribute(attr_name):
            return
    except Exception:
        pass

    try:
        cur_dt = float(safe_get_attr(inc, attr_name, 0.0) or 0.0)
        raw_unit = ""
        try:
            if hasattr(inc, "GetAttributeUnit"):
                raw_unit = str(inc.GetAttributeUnit(attr_name) or "")
        except Exception:
            raw_unit = ""

        dt_unit = raw_unit.strip().lower().strip("[]()")
        is_ms = dt_unit in ("ms", "msec", "msecs", "millisecond", "milliseconds")
        target_dt = float(default_ms) if is_ms else float(default_ms) / 1000.0

        if cur_dt <= 0.0:
            inc.SetAttribute(attr_name, target_dt)
            logger.info(
                f"ComInc.{attr_name} initialized to {target_dt} "
                f"(unit='{raw_unit or 'unknown->s'}')"
            )
        elif not is_ms and cur_dt >= 1.0:
            inc.SetAttribute(attr_name, target_dt)
            logger.warning(
                f"ComInc.{attr_name} was {cur_dt} with unit='{raw_unit or 'unknown->s'}'; "
                f"corrected to {target_dt}."
            )
        else:
            logger.debug(
                f"Preserving existing ComInc.{attr_name}={cur_dt} "
                f"(unit='{raw_unit or 'unknown'}')"
            )
    except Exception as ex:
        logger.debug(f"ComInc.{attr_name} step-size check skipped: {ex}")


def find_transient_nadir(
    t_arr,
    f_arr,
    event_type: str = "",
    fault_clearing_time_ms: float = 120.0,
    t_window_end: float = 15.0,
    k: int = 3
) -> Tuple[int, float, float]:
    """
    Finds the downward post-disturbance transient Frequency Nadir (minimum frequency):
      - Starts at t >= 1.00 s for Gen/SMR/Load trips, or t >= 1.00 + clearing_time (e.g. 1.12 s) for Line faults.
      - Requires k-sample persistence (~30 ms) and meaningful downward deviation from pre-event f0
        so 1-step switching spikes and pre-fault ripples are ignored.
      - Falls back to the post-event transient window minimum if frequency collapses monotonically.
    Returns (global_idx, t_nadir, f_nadir).
    """
    t = np.asarray(t_arr, dtype=float)
    f = np.asarray(f_arr, dtype=float)
    if len(t) == 0 or len(f) == 0:
        return 0, 0.0, 50.0

    evt_low = str(event_type or "").lower()
    is_line = "line" in evt_low
    t_start = 1.0 + (float(fault_clearing_time_ms) / 1000.0 if is_line else 0.0)

    pre_mask = t < 1.0
    f0 = float(np.median(f[pre_mask])) if np.any(pre_mask) else float(f[0])

    t_end = min(float(t[-1]), max(t_start + 0.5, float(t_window_end)))
    win_idx = np.where((t >= t_start) & (t <= t_end))[0]
    if len(win_idx) == 0:
        win_idx = np.where(t >= 1.0)[0]
    if len(win_idx) == 0:
        win_idx = np.arange(len(t))

    f_win = f[win_idx]
    max_drop = float(f0 - np.min(f_win))
    min_req_dev = max(0.01, 0.25 * max_drop)

    if max_drop >= 0.01 and len(win_idx) > 2 * k:
        for pos in range(k, len(win_idx) - k):
            val = f_win[pos]
            neighborhood = f_win[pos - k : pos + k + 1]
            if val <= np.min(neighborhood) and (f0 - val) >= min_req_dev:
                g_idx = int(win_idx[pos])
                return g_idx, float(t[g_idx]), float(f[g_idx])

    best_pos = int(np.argmin(f_win))
    g_idx = int(win_idx[best_pos])
    if float(f[g_idx]) > f0 and np.any(pre_mask):
        pre_idx = np.where(pre_mask)[0]
        p_idx = int(pre_idx[-1])
        return p_idx, float(t[p_idx]), float(f0)
    return g_idx, float(t[g_idx]), float(f[g_idx])


def find_transient_peak(
    t_arr,
    f_arr,
    event_type: str = "",
    fault_clearing_time_ms: float = 120.0,
    t_window_end: float = 15.0,
    k: int = 3
) -> Tuple[int, float, float]:
    """
    Finds the upward post-disturbance transient Frequency Peak / Zenith (maximum frequency):
      - Starts at t >= 1.00 s for Gen/SMR/Load trips, or t >= 1.00 + clearing_time (e.g. 1.12 s) for Line faults.
      - Requires k-sample persistence (~30 ms) and meaningful upward deviation from pre-event f0.
      - Falls back to the post-event transient window maximum.
    Returns (global_idx, t_peak, f_peak).
    """
    t = np.asarray(t_arr, dtype=float)
    f = np.asarray(f_arr, dtype=float)
    if len(t) == 0 or len(f) == 0:
        return 0, 0.0, 50.0

    evt_low = str(event_type or "").lower()
    is_line = "line" in evt_low
    t_start = 1.0 + (float(fault_clearing_time_ms) / 1000.0 if is_line else 0.0)

    pre_mask = t < 1.0
    f0 = float(np.median(f[pre_mask])) if np.any(pre_mask) else float(f[0])

    t_end = min(float(t[-1]), max(t_start + 0.5, float(t_window_end)))
    win_idx = np.where((t >= t_start) & (t <= t_end))[0]
    if len(win_idx) == 0:
        win_idx = np.where(t >= 1.0)[0]
    if len(win_idx) == 0:
        win_idx = np.arange(len(t))

    f_win = f[win_idx]
    max_rise = float(np.max(f_win) - f0)
    min_req_dev = max(0.01, 0.25 * max_rise)

    if max_rise >= 0.01 and len(win_idx) > 2 * k:
        for pos in range(k, len(win_idx) - k):
            val = f_win[pos]
            neighborhood = f_win[pos - k : pos + k + 1]
            if val >= np.max(neighborhood) and (val - f0) >= min_req_dev:
                g_idx = int(win_idx[pos])
                return g_idx, float(t[g_idx]), float(f[g_idx])

    best_pos = int(np.argmax(f_win))
    g_idx = int(win_idx[best_pos])
    if float(f[g_idx]) < f0 and np.any(pre_mask):
        pre_idx = np.where(pre_mask)[0]
        p_idx = int(pre_idx[-1])
        return p_idx, float(t[p_idx]), float(f0)
    return g_idx, float(t[g_idx]), float(f[g_idx])


class DynamicSimEngine:
    """Executes RMS Time-Domain Dynamic Simulations inside DIgSILENT PowerFactory."""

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
            target_obj = (
                getattr(self.connector, "low_scen_obj", None)
                if is_low_load
                else getattr(self.connector, "peak_scen_obj", None)
            )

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
                        return True
                except Exception as ex:
                    logger.debug(f"Target scen activate note: {ex}")

            if not is_low_load and active_scen:
                try:
                    active_scen.Deactivate()
                except Exception:
                    pass

            targets = self.connector.auto_detect_5_targets()
            target_name = user_sel or (targets.get("low_scenario") if is_low_load else targets.get("peak_scenario"))
            if not target_name or target_name.startswith("[None"):
                return False

            folder = app.GetProjectFolder("scen")
            if folder:
                objs = folder.GetContents("*.IntScenario", 1) or []
                matched_s = find_best_named_object(objs, target_name, lambda x: safe_get_attr(x, "loc_name", ""))
                if matched_s is not None:
                    try:
                        if active_scen:
                            active_scen.Deactivate()
                        if matched_s.Activate() == 0:
                            return True
                    except Exception:
                        pass
        except Exception as e:
            logger.warning(f"Error during dynamic scheme activation: {e}")
        return False

    def _apply_scenario_state(
        self,
        with_smr: bool = True,
        load_factor: float = 1.0,
        smr_name: Optional[str] = None,
        has_native_scenario: bool = False
    ):
        """
        Applies scenario state with intelligent priority:
        1. Toggles SMR generator in-service / out-of-service status (with_smr) for With/Without SMR cases.
        2. If a native Operation Scenario (Peak/Low) was detected and activated (has_native_scenario=True),
           it preserves all generator dispatch and load levels defined within that scenario.
        3. Fallback: Only if NO native Operation Scenario exists in the project, it applies
           proportional load scaling on ElmLod using load_factor from the Scenario Mapper.
        """
        if not self.connector or not self.connector.is_connected or not self.connector.app:
            return

        app = self.connector.app
        try:
            # 1. Toggle SMR status for With SMR vs Without SMR comparison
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
                    except Exception as ex:
                        logger.debug(f"Failed setting outserv for {name}: {ex}")

            if toggled_smr_gens:
                smr_lv_terms = set()
                for sg in toggled_smr_gens:
                    try:
                        d_val = safe_get_attr(sg, "desc", [])
                        if any("GIAT_SMR_TEMPLATE" in str(x) for x in (d_val if isinstance(d_val, (list, tuple)) else [d_val])):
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

            # 2. When a native Operation Scenario is active, do NOT override its internal dispatch or load levels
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
            logger.warning(f"Error applying dynamic scenario state: {e}")

    GIAT_TEMP_EVT_NAME = "GIAT_Temp_Events"

    def _get_or_create_evt_folder(self, app):
        """
        Finds or creates an ISOLATED temporary IntEvt folder ('GIAT_Temp_Events') in the active
        study case so GIAT never modifies or deletes the user's existing dynamic events.
        Saves the original ComInc/ComSim p_event references in self._orig_cmd_events for restoration.
        """
        self._orig_cmd_events = {}
        study_case = app.GetActiveStudyCase()
        if not study_case:
            study_folder = app.GetProjectFolder("study")
            if study_folder:
                cases = study_folder.GetContents("*.SetCase")
                if cases:
                    cases[0].Activate()
                    study_case = app.GetActiveStudyCase()

        if not study_case:
            return None

        # Snapshot original p_event pointers before switching to GIAT_Temp_Events
        user_orig_evt = None
        try:
            for ef in (study_case.GetContents("*.IntEvt") or []):
                if safe_get_attr(ef, "loc_name", "") != self.GIAT_TEMP_EVT_NAME:
                    user_orig_evt = ef
                    break
        except Exception:
            pass

        for cmd_name in ["ComInc", "ComSim"]:
            cmd = app.GetFromStudyCase(cmd_name)
            if cmd:
                for attr in ["p_event", "pEvent", "p_events", "events"]:
                    if hasattr(cmd, "HasAttribute") and cmd.HasAttribute(attr):
                        cur_ev = safe_get_attr(cmd, attr, None)
                        if cur_ev is not None and safe_get_attr(cur_ev, "loc_name", "") == self.GIAT_TEMP_EVT_NAME:
                            cur_ev = user_orig_evt
                        self._orig_cmd_events[cmd_name] = (cmd, attr, cur_ev if cur_ev is not None else user_orig_evt)
                        break

        evt_folder = None
        try:
            existing_temp = study_case.GetContents(f"{self.GIAT_TEMP_EVT_NAME}.IntEvt") or []
            if existing_temp:
                evt_folder = existing_temp[0]
            else:
                evt_folder = study_case.CreateObject("IntEvt", self.GIAT_TEMP_EVT_NAME)
        except Exception as ex:
            logger.debug(f"Could not create isolated {self.GIAT_TEMP_EVT_NAME} IntEvt folder: {ex}")

        # Explicitly bind isolated GIAT_Temp_Events folder to ComInc and ComSim commands
        for cmd_name in ["ComInc", "ComSim"]:
            cmd = app.GetFromStudyCase(cmd_name)
            if cmd and evt_folder:
                for attr in ["p_event", "pEvent", "p_events", "events"]:
                    try:
                        cmd.SetAttribute(attr, evt_folder)
                    except Exception:
                        pass

        return evt_folder

    def _restore_user_evt_folder(self, evt_folder):
        """Clears GIAT_Temp_Events and restores ComInc/ComSim p_event back to the user's original IntEvt folder."""
        orig_map = getattr(self, "_orig_cmd_events", None) or {}
        for _, (cmd, attr, orig_ev) in orig_map.items():
            try:
                cmd.SetAttribute(attr, orig_ev)
            except Exception:
                pass
        self._orig_cmd_events = {}

        if evt_folder and safe_get_attr(evt_folder, "loc_name", "") == self.GIAT_TEMP_EVT_NAME:
            self._clear_events(evt_folder)
            try:
                evt_folder.Delete()
            except Exception:
                pass

    def _clear_events(self, evt_folder):
        """Clears or disables previous transient events to ensure a clean simulation."""
        if not evt_folder:
            return
        try:
            contents = evt_folder.GetContents() or []
            for ev in contents:
                # Always disable via outserv=1 first in case PowerFactory locks deletion of inherited/scenario events
                try:
                    ev.SetAttribute("outserv", 1)
                except Exception:
                    pass
                try:
                    ev.Delete()
                except Exception:
                    pass
        except Exception as ex:
            logger.debug(f"Event cleanup notice: {ex}")

    def _find_element(self, app, class_name: str, target_name: Optional[str], allow_fallback_first: bool = False):
        """
        Finds a calculation-relevant element matching target_name using strict multi-pass priority.
        Returns None when target_name is specified and no match exists (unless allow_fallback_first=True),
        so GIAT never silently trips an unrelated element.
        """
        elems = app.GetCalcRelevantObjects(f"*.{class_name}") or []
        if not elems:
            return None
        if not target_name or not str(target_name).strip():
            return elems[0] if allow_fallback_first else None

        matched = find_best_named_object(elems, target_name, lambda el: safe_get_attr(el, "loc_name", ""))
        if matched is not None:
            return matched
        return elems[0] if allow_fallback_first else None

    def _get_direct_terminal_bus(self, elem: Any) -> Optional[Any]:
        """Returns the direct local terminal bus (ElmTerm) to which elem is connected (without traversing transformers)."""
        if not elem:
            return None

        for attr_b in ("bus1", "bushv", "buslv"):
            b_ref = safe_get_attr(elem, attr_b, None)
            if b_ref:
                cterm = safe_get_attr(b_ref, "cterm", None) or getattr(b_ref, "cterm", None) or b_ref
                if cterm and hasattr(cterm, "GetClassName") and "ElmTerm" in cterm.GetClassName():
                    return cterm
                if hasattr(b_ref, "GetParent"):
                    try:
                        par = b_ref.GetParent()
                        if par and hasattr(par, "GetClassName") and "ElmTerm" in par.GetClassName():
                            return par
                    except Exception:
                        pass

        if hasattr(elem, "GetTerminal"):
            try:
                t0 = elem.GetTerminal(0)
                if t0 and hasattr(t0, "GetClassName") and "ElmTerm" in t0.GetClassName():
                    return t0
            except Exception:
                pass

        if hasattr(elem, "GetConnectedElements"):
            for args in ((0,), ()):
                try:
                    conns = elem.GetConnectedElements(*args) or []
                    for c in conns:
                        if hasattr(c, "GetClassName") and "ElmTerm" in c.GetClassName():
                            return c
                except Exception:
                    pass

        return None

    def _get_connected_bus(self, elem: Any) -> Optional[Any]:
        """
        Automatically resolves the grid-connected bus object (ElmTerm) for the element.
        If the element is connected to an isolated local terminal behind a step-up
        transformer (e.g. GSU / Unit Transformer), it traverses across the transformer
        to the High-Voltage (HV) grid bus (the true Point of Common Coupling / grid interface).
        """
        local_bus = self._get_direct_terminal_bus(elem)
        if not local_bus:
            return None

        # Check if local_bus is connected to a Step-Up Transformer (ElmTr2 / ElmTr3)
        # Inspect StaCubic cubicles first, then GetConnectedElements fallbacks in isolated try blocks
        try:
            connected_trafos = []
            seen_tr = set()

            def _add_cand_trafo(cand):
                if not cand or not hasattr(cand, "GetClassName"):
                    return
                c_cls = cand.GetClassName()
                if "ElmTr2" in c_cls or "ElmTr3" in c_cls:
                    key = cand.GetFullName() if hasattr(cand, "GetFullName") else id(cand)
                    if key not in seen_tr:
                        seen_tr.add(key)
                        connected_trafos.append(cand)

            if hasattr(local_bus, "GetContents"):
                try:
                    for cub in (local_bus.GetContents("*.StaCubic") or local_bus.GetContents() or []):
                        _add_cand_trafo(safe_get_attr(cub, "obj_id", None))
                except Exception:
                    pass

            if hasattr(local_bus, "GetConnectedElements"):
                for args in ((), (0,)):
                    try:
                        for c in (local_bus.GetConnectedElements(*args) or []):
                            _add_cand_trafo(c)
                    except Exception:
                        pass

            for tr in connected_trafos:
                tr_buses = []
                for attr_t in ("bushv", "buslv", "bus1", "bus2", "bus3"):
                    cub_t = safe_get_attr(tr, attr_t, None)
                    if cub_t:
                        ct = safe_get_attr(cub_t, "cterm", None) or getattr(cub_t, "cterm", None) or cub_t
                        if ct and hasattr(ct, "GetClassName") and "ElmTerm" in ct.GetClassName() and ct not in tr_buses:
                            tr_buses.append(ct)

                v_local = float(safe_get_attr(local_bus, "uknom", 0.0) or safe_get_attr(local_bus, "Unom", 0.0) or 0.0)
                best_hv = None
                best_v = v_local
                for cand_bus in tr_buses:
                    if cand_bus == local_bus:
                        continue
                    v_cand = float(safe_get_attr(cand_bus, "uknom", 0.0) or safe_get_attr(cand_bus, "Unom", 0.0) or 0.0)
                    if v_cand > best_v:
                        best_hv = cand_bus
                        best_v = v_cand
                    elif best_hv is None and v_local < 50.0 and v_cand >= v_local:
                        best_hv = cand_bus
                        best_v = v_cand

                if best_hv is not None:
                    logger.info(
                        f"Traversed GSU transformer '{safe_get_attr(tr, 'loc_name', '')}': "
                        f"local bus '{safe_get_attr(local_bus, 'loc_name', '')}' ({v_local} kV) -> "
                        f"Grid HV bus '{safe_get_attr(best_hv, 'loc_name', '')}' ({best_v} kV)"
                    )
                    return best_hv
        except Exception as ex:
            logger.debug(f"Transformer grid bus resolution note: {ex}")

        return local_bus

    def _bind_switch_event_target(self, evt_sw, elem_obj) -> None:
        """
        Safely binds an EvtSwitch event to the element (ElmSym, ElmLod, ElmLne) or an
        explicit StaSwitch inside its cubicle. Avoids binding to a bare StaCubic without
        a circuit breaker, which causes ComInc.Execute() to fail with status code 2.
        """
        if not evt_sw or not elem_obj:
            return

        target_to_bind = elem_obj
        try:
            cub = elem_obj.GetCubicle(0) if hasattr(elem_obj, "GetCubicle") else None
            if cub and hasattr(cub, "GetContents"):
                switches = cub.GetContents("*.StaSwitch") or cub.GetContents("*.ElmCoup") or []
                if switches:
                    target_to_bind = switches[0]
        except Exception:
            pass

        for a_name in ["p_target", "partobj", "p_obj", "target", "p_switch", "element", "p_elem"]:
            try:
                evt_sw.SetAttribute(a_name, target_to_bind)
                break
            except Exception:
                pass

        for a_name in ["i_switch", "iopt_act", "i_open", "on_off"]:
            try:
                evt_sw.SetAttribute(a_name, 0)  # 0 = open
            except Exception:
                pass

        try:
            evt_sw.SetAttribute("i_allph", 1)  # Open all phases
        except Exception:
            pass

    def _get_line_terminal_buses(self, elem: Any) -> List[Any]:
        """Returns the grid-connected terminal bus objects (ElmTerm) at both ends (bus1, bus2) of a line/branch."""
        if not elem:
            return []
        buses = []
        seen_names = set()
        for b_attr in ["bus1", "bus2", "bushv", "buslv"]:
            try:
                cub = safe_get_attr(elem, b_attr, None)
                if not cub:
                    continue
                cterm = getattr(cub, "cterm", None) or safe_get_attr(cub, "cterm", None)
                if not cterm and hasattr(cub, "GetParent"):
                    cterm = cub.GetParent()
                if cterm and hasattr(cterm, "GetClassName") and "ElmTerm" in cterm.GetClassName():
                    b_name = safe_get_attr(cterm, "loc_name", "")
                    if b_name and b_name not in seen_names:
                        seen_names.add(b_name)
                        buses.append(cterm)
            except Exception:
                pass
        if not buses:
            b_single = self._get_connected_bus(elem)
            if b_single:
                buses.append(b_single)
        return buses

    def _resolve_substation_loads_and_buses(
        self,
        app,
        target_element_name: Optional[str]
    ) -> Tuple[List[Any], List[Any], Dict[str, List[Any]]]:
        """
        Resolves one or multiple user-selected Load Substation Bus names (e.g. 'Bus 20 | Bus 08')
        into:
          - all_loads_to_trip: list of all ElmLod objects belonging to those substations
          - monitored_buses: list of Substation HV ElmTerm objects (in selection order)
          - bus_loads_map: dict mapping bus_name -> list of ElmLod objects at that substation
        Never includes generators (ElmSym) or transmission lines (ElmLne).
        """
        tokens = []
        if target_element_name:
            tokens = [t.strip() for t in str(target_element_name).split("|") if t.strip()]

        all_loads = app.GetCalcRelevantObjects("*.ElmLod") or []
        all_buses = app.GetCalcRelevantObjects("*.ElmTerm") or []
        if not all_loads:
            return [], [], {}

        bus_by_name = {}
        for b in all_buses:
            nm = safe_get_attr(b, "loc_name", "").strip()
            if nm:
                bus_by_name[nm.lower()] = b

        # Group every in-service ElmLod by its HV Substation Bus (and direct local bus)
        loads_by_hv_bus: Dict[str, List[Any]] = {}
        bus_obj_by_hv_name: Dict[str, Any] = {}
        for ld in all_loads:
            if int(safe_get_attr(ld, "outserv", 0) or 0) == 1:
                continue
            hv_bus = self._get_connected_bus(ld)
            if hv_bus:
                hv_nm = safe_get_attr(hv_bus, "loc_name", "").strip()
                if hv_nm:
                    loads_by_hv_bus.setdefault(hv_nm.lower(), []).append(ld)
                    bus_obj_by_hv_name[hv_nm.lower()] = hv_bus
            # Also index by direct local terminal bus if different from hv_bus
            if hasattr(ld, "bus1") and ld.bus1:
                ct = getattr(ld.bus1, "cterm", ld.bus1)
                loc_nm = safe_get_attr(ct, "loc_name", "").strip()
                if loc_nm and loc_nm.lower() not in loads_by_hv_bus:
                    loads_by_hv_bus.setdefault(loc_nm.lower(), []).append(ld)
                    bus_obj_by_hv_name[loc_nm.lower()] = ct

        matched_loads = []
        seen_load_names = set()
        monitored_buses = []
        seen_bus_names = set()
        bus_loads_map: Dict[str, List[Any]] = {}

        for tok in tokens:
            t_low = tok.lower()
            # 1. Exact, token-boundary, or substring match on Substation Bus name
            matched_bus_key = find_best_named_object(list(loads_by_hv_bus.keys()), tok, lambda k: k)

            if matched_bus_key is not None:
                b_obj = bus_obj_by_hv_name.get(matched_bus_key) or bus_by_name.get(matched_bus_key)
                b_actual_name = safe_get_attr(b_obj, "loc_name", tok) if b_obj else tok
                if b_obj and b_actual_name not in seen_bus_names:
                    seen_bus_names.add(b_actual_name)
                    monitored_buses.append(b_obj)
                for ld_obj in loads_by_hv_bus.get(matched_bus_key, []):
                    ld_nm = safe_get_attr(ld_obj, "loc_name", "")
                    if ld_nm and ld_nm not in seen_load_names:
                        seen_load_names.add(ld_nm)
                        matched_loads.append(ld_obj)
                    bus_loads_map.setdefault(b_actual_name, []).append(ld_obj)
                continue

            # 2. Fallback: Direct match on an individual in-service ElmLod name (legacy compatibility)
            ld_direct = self._find_element(app, "ElmLod", tok, allow_fallback_first=False)
            if ld_direct and int(safe_get_attr(ld_direct, "outserv", 0) or 0) == 0:
                ld_nm = safe_get_attr(ld_direct, "loc_name", "")
                if ld_nm and ld_nm not in seen_load_names:
                    seen_load_names.add(ld_nm)
                    matched_loads.append(ld_direct)
                b_obj = self._get_connected_bus(ld_direct)
                b_actual_name = safe_get_attr(b_obj, "loc_name", tok) if b_obj else tok
                if b_obj and b_actual_name not in seen_bus_names:
                    seen_bus_names.add(b_actual_name)
                    monitored_buses.append(b_obj)
                bus_loads_map.setdefault(b_actual_name, []).append(ld_direct)

        # Fallback ONLY when no target_element_name tokens were provided
        if not tokens and not matched_loads and all_loads:
            in_serv_lds = [ld for ld in all_loads if int(safe_get_attr(ld, "outserv", 0) or 0) == 0]
            ld0 = in_serv_lds[0] if in_serv_lds else all_loads[0]
            matched_loads.append(ld0)
            b0 = self._get_connected_bus(ld0)
            if b0:
                b0_nm = safe_get_attr(b0, "loc_name", "Load Bus")
                monitored_buses.append(b0)
                bus_loads_map[b0_nm] = [ld0]

        return matched_loads, monitored_buses, bus_loads_map

    def _create_contingency_events(
        self,
        app,
        evt_folder,
        event_type: str,
        target_element_name: Optional[str],
        fault_clearing_time_ms: float = 120.0,
        target_element_2_name: Optional[str] = None
    ) -> Tuple[Optional[Any], str]:
        """
        Creates native PowerFactory Event objects inside IntEvt for N-1, N-2, and Multi-Substation Load trips.
        Returns (target_element_obj, description).
        """
        self._last_target_elem_2 = None
        self._last_monitored_load_buses = []
        self._last_substation_loads_map = {}
        self._last_tripped_gen_names = set()
        if not evt_folder:
            return None, "No IntEvt Folder"

        self._clear_events(evt_folder)
        evt_lower = event_type.lower()
        t_fault = 1.0
        t_clear = fault_clearing_time_ms / 1000.0
        t_end = t_fault + t_clear

        # 1. GENERATOR / SMR TRIP (Supports Single Unit N-1 or '|'-delimited Multi-SMR Plant Trip)
        if "smr" in evt_lower or "gen" in evt_lower:
            tokens = parse_smr_names(target_element_name) if (target_element_name and "|" in target_element_name) else [target_element_name]
            gens_to_trip = []
            seen_g = set()
            for tok in tokens:
                g_obj = self._find_element(app, "ElmSym", tok)
                if g_obj:
                    gn = safe_get_attr(g_obj, "loc_name", "")
                    if gn not in seen_g:
                        seen_g.add(gn)
                        gens_to_trip.append(g_obj)
            if not gens_to_trip:
                return None, f"Target generator '{target_element_name}' not found"

            tripped_gen_names = []
            for gen_obj in gens_to_trip:
                gen_name = safe_get_attr(gen_obj, "loc_name", "Generator")
                tripped_gen_names.append(gen_name)
                self._last_tripped_gen_names.add(gen_name.strip().lower())
                try:
                    evt_sw = evt_folder.CreateObject("EvtSwitch", f"Trip {gen_name}")
                    if evt_sw:
                        evt_sw.SetAttribute("time", t_fault)
                        self._bind_switch_event_target(evt_sw, gen_obj)
                except Exception as ex:
                    logger.debug(f"EvtSwitch generator note ({gen_name}): {ex}")

            joined_gens = ", ".join(tripped_gen_names)
            logger.info(f"Created PowerFactory Trip Switch Event(s) for generator(s) '{joined_gens}' at t = {t_fault}s")
            return gens_to_trip[0], f"Trip Generator(s) '{joined_gens}' at t = {t_fault}s"

        # 2. LOAD SUBSTATION TRIP (Single or Multi-Bus Load Rejection — Trips All ElmLod at Selected Substations)
        elif "load" in evt_lower:
            loads_to_trip, monitored_buses, bus_loads_map = self._resolve_substation_loads_and_buses(app, target_element_name)
            if not loads_to_trip:
                return None, f"Target load substation '{target_element_name}' not found"

            self._last_monitored_load_buses = monitored_buses
            self._last_substation_loads_map = bus_loads_map

            tripped_load_names = []
            for ld_obj in loads_to_trip:
                load_name = safe_get_attr(ld_obj, "loc_name", "Load")
                tripped_load_names.append(load_name)
                try:
                    evt_sw = evt_folder.CreateObject("EvtSwitch", f"Trip {load_name}")
                    if evt_sw:
                        evt_sw.SetAttribute("time", t_fault)
                        self._bind_switch_event_target(evt_sw, ld_obj)
                except Exception as ex:
                    logger.debug(f"EvtSwitch load note ({load_name}): {ex}")

            bus_names_str = ", ".join(safe_get_attr(b, "loc_name", "") for b in monitored_buses if b)
            loads_str = ", ".join(tripped_load_names)
            logger.info(
                f"Created PowerFactory Substation Load Trip Events at t = {t_fault}s for "
                f"{len(loads_to_trip)} load(s) [{loads_str}] across substation bus(es) [{bus_names_str}]"
            )
            return loads_to_trip[0], f"Trip Substation Load(s) [{loads_str}] at Bus(es) [{bus_names_str}] at t = {t_fault}s"

        # 3. TRANSMISSION LINE TRIP (N-1 or N-2 Fault + Clearance + Disconnection)
        else:
            line_1_str = target_element_name
            line_2_str = target_element_2_name
            if not line_2_str and target_element_name and "|" in target_element_name:
                parts = [p.strip() for p in target_element_name.split("|") if p.strip()]
                if len(parts) >= 2:
                    line_1_str, line_2_str = parts[0], parts[1]

            line_obj = self._find_element(app, "ElmLne", line_1_str)
            if not line_obj:
                return None, f"Target line '{line_1_str}' not found"

            line_name = safe_get_attr(line_obj, "loc_name", "Line")
            lines_to_trip = [line_obj]

            is_n2 = "n-2" in evt_lower or "n2" in evt_lower or bool(line_2_str)
            if is_n2:
                line_obj_2 = self._find_element(app, "ElmLne", line_2_str) if line_2_str else None
                if not line_obj_2 or safe_get_attr(line_obj_2, "loc_name", "") == line_name:
                    all_lines = app.GetCalcRelevantObjects("*.ElmLne") or []
                    for cand_l in all_lines:
                        if safe_get_attr(cand_l, "loc_name", "") != line_name and safe_get_attr(cand_l, "outserv", 0) == 0:
                            line_obj_2 = cand_l
                            break
                if line_obj_2 and safe_get_attr(line_obj_2, "loc_name", "") != line_name:
                    self._last_target_elem_2 = line_obj_2
                    lines_to_trip.append(line_obj_2)

            tripped_names = []
            for idx_l, l_target in enumerate(lines_to_trip):
                l_nm = safe_get_attr(l_target, "loc_name", f"Line_{idx_l+1}")
                tripped_names.append(l_nm)

                # Step A: 3-Phase Short Circuit at t = 1.0s
                try:
                    evt_shc = evt_folder.CreateObject("EvtShc", f"Fault on {l_nm}")
                    if evt_shc:
                        evt_shc.SetAttribute("time", t_fault)
                        for a_name in ["p_target", "partobj", "p_obj", "target", "p_elem", "element"]:
                            try:
                                evt_shc.SetAttribute(a_name, l_target)
                                break
                            except Exception:
                                pass
                        for opt in ["iopt_shc", "iopt_type"]:
                            try:
                                evt_shc.SetAttribute(opt, 0)  # 3-Phase Short Circuit
                            except Exception:
                                pass
                        for loc_attr in ["shcLocation", "f_loc"]:
                            try:
                                evt_shc.SetAttribute(loc_attr, 50.0)
                            except Exception:
                                pass
                except Exception as ex:
                    logger.debug(f"EvtShc creation note ({l_nm}): {ex}")

                # Step B: Clear Fault at t = 1.0 + t_clear (120ms)
                try:
                    evt_clr = evt_folder.CreateObject("EvtShc", f"Clear Fault {l_nm}")
                    if evt_clr:
                        evt_clr.SetAttribute("time", t_end)
                        for a_name in ["p_target", "partobj", "p_obj", "target", "p_elem", "element"]:
                            try:
                                evt_clr.SetAttribute(a_name, l_target)
                                break
                            except Exception:
                                pass
                        for opt in ["iopt_shc", "iopt_type"]:
                            try:
                                evt_clr.SetAttribute(opt, 4)  # 4 = Clear fault
                            except Exception:
                                pass
                except Exception as ex:
                    logger.debug(f"EvtShc clear note ({l_nm}): {ex}")

                # Step C: Disconnect Transmission Line at t = 1.0 + t_clear
                try:
                    evt_sw = evt_folder.CreateObject("EvtSwitch", f"Trip {l_nm}")
                    if evt_sw:
                        evt_sw.SetAttribute("time", t_end)
                        self._bind_switch_event_target(evt_sw, l_target)
                except Exception as ex:
                    logger.debug(f"Line trip switch note ({l_nm}): {ex}")

            joined_names = " & ".join(tripped_names)
            logger.info(f"Created PowerFactory Line Fault & Trip for '{joined_names}' (Fault: {t_fault}s, Clearing: {t_end}s)")
            return line_obj, f"Fault & Trip Line(s) '{joined_names}' (Fault: {t_fault}s, Clearing: {t_end}s)"

    def _get_nominal_freq_hz(self, app) -> float:
        """Reads the network nominal frequency (frnom in Hz, e.g. 50.0 or 60.0) directly from PowerFactory ElmNet / netdat."""
        return get_network_nominal_freq_hz(app)

    def _get_bus_nominal_kv(self, bus_obj) -> float:
        """Reads the nominal line-to-line voltage (uknom in kV) directly from PowerFactory ElmTerm."""
        if not bus_obj:
            return 150.0
        try:
            uk = safe_get_attr(bus_obj, "uknom", None)
            if uk is not None and float(uk) > 0.0:
                return float(uk)
        except Exception:
            pass
        return 150.0

    def _get_bus_connected_elements(self, app, monitored_bus, exclude_elem=None, exclude_elem_2=None) -> List[Any]:
        """Returns elements connected directly to monitored_bus (healthy branches first) so P(t) and Q(t) can be measured at monitored_bus."""
        if not monitored_bus:
            return []
        connected_healthy_branches = []
        connected_other = []
        excl_names = set()
        if exclude_elem:
            nm1 = safe_get_attr(exclude_elem, "loc_name", "")
            if nm1:
                excl_names.add(nm1)
        if exclude_elem_2:
            nm2 = safe_get_attr(exclude_elem_2, "loc_name", "")
            if nm2:
                excl_names.add(nm2)
        bus_name = safe_get_attr(monitored_bus, "loc_name", "")

        seen_names = set()
        try:
            cubs = []
            if hasattr(monitored_bus, "GetContents"):
                cubs = monitored_bus.GetContents("*.StaCubic") or monitored_bus.GetContents() or []
            for cub in cubs:
                obj = safe_get_attr(cub, "obj_id", None)
                if not obj:
                    continue
                if safe_get_attr(obj, "outserv", 0) == 1:
                    continue
                o_name = safe_get_attr(obj, "loc_name", "")
                if not o_name or o_name in seen_names:
                    continue
                seen_names.add(o_name)
                c_cls = obj.GetClassName() if hasattr(obj, "GetClassName") else ""
                if o_name in excl_names:
                    connected_other.append(obj)
                elif "ElmLne" in c_cls or "ElmTr2" in c_cls:
                    connected_healthy_branches.append(obj)
                else:
                    connected_other.append(obj)
        except Exception:
            pass

        # Fallback scan if GetContents("*.StaCubic") returned empty
        if not connected_healthy_branches and app:
            try:
                for cls_pat in ["*.ElmLne", "*.ElmTr2", "*.ElmSym", "*.ElmLod"]:
                    for obj in (app.GetCalcRelevantObjects(cls_pat) or []):
                        if safe_get_attr(obj, "outserv", 0) == 1:
                            continue
                        o_name = safe_get_attr(obj, "loc_name", "")
                        if not o_name or o_name in seen_names:
                            continue
                        for b_attr in ["bus1", "bus2", "bushv", "buslv"]:
                            cub = safe_get_attr(obj, b_attr, None)
                            cterm = safe_get_attr(cub, "cterm", None) if cub else None
                            if cterm and safe_get_attr(cterm, "loc_name", "") == bus_name:
                                seen_names.add(o_name)
                                c_cls = obj.GetClassName() if hasattr(obj, "GetClassName") else ""
                                if o_name in excl_names:
                                    connected_other.append(obj)
                                elif "ElmLne" in c_cls or "ElmTr2" in c_cls:
                                    connected_healthy_branches.append(obj)
                                else:
                                    connected_other.append(obj)
                                break
            except Exception:
                pass

        return connected_healthy_branches + connected_other

    def _get_bus_side_pq_vars(self, elem, monitored_bus) -> Tuple[str, str, str]:
        """Determines which terminal/cubicle side (bus1, bus2, bushv, buslv) of elem is connected to monitored_bus."""
        if not elem:
            return "m:P:bus1", "m:Q:bus1", "bus1"

        c_name = elem.GetClassName() if hasattr(elem, "GetClassName") else ""
        bus_name = safe_get_attr(monitored_bus, "loc_name", "") if monitored_bus else ""

        if monitored_bus and bus_name:
            for b_attr in ["bus1", "bus2", "bushv", "buslv"]:
                try:
                    cub = safe_get_attr(elem, b_attr, None)
                    if not cub:
                        continue
                    cterm = safe_get_attr(cub, "cterm", None)
                    if not cterm and hasattr(cub, "GetParent"):
                        cterm = cub.GetParent()
                    if cterm and safe_get_attr(cterm, "loc_name", "") == bus_name:
                        return f"m:P:{b_attr}", f"m:Q:{b_attr}", b_attr
                except Exception:
                    pass

        if "ElmTr2" in c_name:
            return "m:P:bushv", "m:Q:bushv", "bushv"
        return "m:P:bus1", "m:Q:bus1", "bus1"

    def _setup_res_variables(
        self,
        app,
        monitored_elements: List[Any],
        monitored_bus: Any = None,
        reset_existing: bool = False,
    ) -> Optional[Any]:
        """Configures ElmRes result file to record key dynamic variables (including direct Hz, kV, and exact bus-side P/Q channels)."""
        study_case = app.GetActiveStudyCase()
        if not study_case:
            return None

        res = None
        try:
            giat_res_list = study_case.GetContents("GIAT_Dynamic_Results.ElmRes") or []
            if giat_res_list:
                res = giat_res_list[0]
                if reset_existing:
                    # Clear previous scenario's IntMon channel definitions so GIAT_Dynamic_Results stays clean
                    try:
                        if hasattr(res, "Clear"):
                            res.Clear()
                    except Exception:
                        pass
                    try:
                        for mon_old in (res.GetContents("*.IntMon") or []):
                            try:
                                mon_old.Delete()
                            except Exception:
                                pass
                    except Exception:
                        pass
            else:
                res = study_case.CreateObject("ElmRes", "GIAT_Dynamic_Results")
        except Exception as ex:
            logger.debug(f"ElmRes create note: {ex}")

        if not res:
            res = app.GetFromStudyCase("ElmRes")
        if not res:
            res_list = study_case.GetContents("*.ElmRes")
            if res_list:
                res = res_list[0]

        if not res:
            return None

        # Link ElmRes to ComInc and ComSim (p_resvar is standard in PowerFactory ComInc)
        for cmd_name in ["ComInc", "ComSim"]:
            cmd = app.GetFromStudyCase(cmd_name)
            if cmd:
                for attr_res in ["p_resvar", "p_res", "pResult"]:
                    try:
                        cmd.SetAttribute(attr_res, res)
                    except Exception:
                        pass

        # Register channel variables on monitored elements (recording only the exact cubicle side connected to monitored_bus)
        for elem in monitored_elements:
            if not elem:
                continue
            c_name = elem.GetClassName() if hasattr(elem, "GetClassName") else ""
            var_list = []
            if "ElmTerm" in c_name:
                var_list = ["m:fehz", "m:Ul", "m:u", "m:fe", "m:u1", "m:Pflow", "m:Qflow", "m:Pout", "m:Qout"]
            else:
                p_var, q_var, side_attr = self._get_bus_side_pq_vars(elem, monitored_bus)
                if "ElmSym" in c_name:
                    var_list = [
                        "m:fehz", "s:xspeed", "s:fe", "m:fe",
                        p_var, q_var, "m:P:bus1", "m:Q:bus1", "s:P1", "s:Q1",
                        f"m:Ul:{side_attr}", f"m:u:{side_attr}", "m:Ul:bus1", "m:u:bus1", "m:u1"
                    ]
                elif "ElmLod" in c_name:
                    var_list = [p_var, q_var, f"m:Ul:{side_attr}", f"m:u:{side_attr}"]
                elif "ElmLne" in c_name:
                    var_list = [p_var, q_var, "c:loading", f"m:I:{side_attr}"]
                elif "ElmTr2" in c_name:
                    var_list = [p_var, q_var, "m:P:bus1", "m:Q:bus1"]

            for var in var_list:
                try:
                    res.AddVariable(elem, var)
                except Exception:
                    try:
                        res.AddVars(elem, var)
                    except Exception:
                        pass

        return res

    def _parse_pf_exported_csv(
        self,
        csv_filepath: str,
        target_gen_name: Optional[str] = None,
        target_bus_name: Optional[str] = None,
        target_elem_name: Optional[str] = None,
        nominal_freq_hz: float = 50.0,
        nominal_voltage_kv: float = 150.0,
        bus_connected_names: Optional[List[str]] = None,
        prefer_gen_channels: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Parses exported PowerFactory CSV results file into standardized numpy-compatible arrays."""
        if not os.path.exists(csv_filepath) or os.path.getsize(csv_filepath) < 50:
            return None

        def safe_float(val: Any, default: float = 0.0) -> float:
            if val is None:
                return default
            s = str(val).strip().replace(",", ".")
            if not s or s.lower() in ("nan", "none", "null", "-", "***", "1.#ind", "1.#qnan", "?"):
                return default
            try:
                return float(s)
            except (ValueError, TypeError):
                return default

        try:
            with open(csv_filepath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()

            if not content.strip():
                return None

            # Detect delimiter (comma vs semicolon)
            first_lines = [line.strip() for line in content.splitlines() if line.strip()][:5]
            if not first_lines:
                return None

            delimiter = ","
            first_line = first_lines[0]
            if ";" in first_line and "," not in first_line:
                delimiter = ";"
            elif first_line.count(";") > first_line.count(","):
                delimiter = ";"

            reader = csv.reader(io.StringIO(content), delimiter=delimiter)
            rows = [r for r in reader if r]

            if len(rows) < 3:
                return None

            # Find header row(s):
            # In PowerFactory ComRes CSV export with iopt_locn=1:
            # Row 0 contains Element Names (e.g. 'Results;Bus 01;Bus 25;Bus 39;G 01;...')
            # Row 1 contains Variable Descriptions (e.g. '"Time in s";"u, Magnitude in p.u.";...')
            header_idx = -1
            for i, r in enumerate(rows[:5]):
                line_str = " ".join(r).lower()
                if "tnow" in line_str or "time" in line_str or "b:tnow" in line_str or "sec" in line_str:
                    header_idx = i
                    break

            if header_idx == 1:
                # Row 0 is the element names row, Row 1 is the variable names/descriptions row!
                headers = [h.strip() for h in rows[0]]
                next_headers = [h.strip() for h in rows[1]]
                data_start_idx = 2
            else:
                if header_idx == -1:
                    header_idx = 0
                headers = [h.strip() for h in rows[header_idx]]
                next_headers = []
                data_start_idx = header_idx + 1

                # Check if next row also contains header descriptors (e.g. element name in row 0, variable in row 1)
                if header_idx + 1 < len(rows):
                    next_line_str = " ".join(rows[header_idx + 1]).lower()
                    if any(v in next_line_str for v in ["speed", "xspeed", "fe", "freq", "m:u", "ul", "u1", ":p", ":q", "load", "bus", "tnow", "magnitude"]):
                        next_headers = [h.strip() for h in rows[header_idx + 1]]
                        data_start_idx = header_idx + 2

            # Check if next row is units row (e.g. s, p.u., MW, Hz, etc.)
            if data_start_idx < len(rows):
                unit_line_str = " ".join(rows[data_start_idx]).lower()
                if any(u in unit_line_str for u in ["p.u.", "mw", "mvar", "hz", "kv", "ka", "sec", " s "]) or unit_line_str.strip().startswith("s,") or unit_line_str.strip().startswith("s;"):
                    data_start_idx += 1

            data_rows = rows[data_start_idx:]
            if not data_rows:
                return None

            # Merge headers for robust variable identification (Element Name + Variable Description)
            num_cols = max(len(headers), len(next_headers) if next_headers else 0)
            merged_headers = []
            elem_headers = []
            var_headers = []
            for c in range(num_cols):
                h1 = headers[c] if c < len(headers) else ""
                h2 = next_headers[c] if next_headers and c < len(next_headers) else ""
                elem_headers.append(h1.strip().lower())
                var_headers.append(h2.strip().lower())
                merged_headers.append(f"{h1} {h2}".strip().lower())

            # Map column indices with direct Hz / kV priority + p.u. fallbacks
            time_col = 0
            freq_hz_candidates = []
            speed_pu_candidates = []
            volt_kv_candidates = []
            volt_pu_candidates = []
            p_candidates = []
            q_candidates = []

            for col_idx, hl in enumerate(merged_headers):
                if "tnow" in hl or "time in s" in hl or "b:tnow" in hl or (col_idx == 0 and "time" in hl):
                    time_col = col_idx
                # Frequency / Speed candidates
                if "fehz" in hl or ("freq" in hl and "in hz" in hl):
                    freq_hz_candidates.append(col_idx)
                elif "xspeed" in hl or "speed" in hl or ":fe" in hl or "m:fe" in hl or "freq" in hl:
                    speed_pu_candidates.append(col_idx)
                # Voltage candidates (kV vs p.u.)
                if "m:ul" in hl or ":ul" in hl or ("voltage" in hl and "in kv" in hl) or ("magnitude in kv" in hl):
                    volt_kv_candidates.append(col_idx)
                elif ":u" in hl or "voltage" in hl or "m:u" in hl or "u1" in hl or "u, magnitude" in hl:
                    volt_pu_candidates.append(col_idx)
                # Active & Reactive Power candidates
                if ":p" in hl or "active power" in hl or "m:p" in hl:
                    p_candidates.append(col_idx)
                if ":q" in hl or "reactive power" in hl or "m:q" in hl:
                    q_candidates.append(col_idx)

            all_speed_candidates = freq_hz_candidates + speed_pu_candidates
            all_volt_candidates = volt_kv_candidates + volt_pu_candidates

            # Precision element-name filtering (exact element match -> token boundary -> substring fallback):
            def match_elem_col(candidates: List[int], target_name_str: Optional[str]) -> int:
                if not target_name_str or not candidates:
                    return -1
                t_low = target_name_str.lower().strip()
                t_base = re.sub(r"\s*\(\d+(?:\.\d+)?\s*kv\)\s*$", "", t_low, flags=re.IGNORECASE).strip()
                # 1. Exact match on element header row
                for c in candidates:
                    if elem_headers[c] == t_low or (t_base and elem_headers[c] == t_base):
                        return c
                # 2. Token-boundary match (prevents 'g 1' or 'bus 1' matching 'g 10' or 'bus 12')
                pat_tok = re.compile(rf"(?<![a-z0-9]){re.escape(t_base or t_low)}(?![a-z0-9])")
                for c in candidates:
                    if pat_tok.search(elem_headers[c]) or pat_tok.search(merged_headers[c]):
                        return c
                # 3. Substring fallback
                for c in candidates:
                    if t_low in elem_headers[c] or t_low in merged_headers[c]:
                        return c
                return -1

            # 1. Frequency column selection:
            if prefer_gen_channels and target_gen_name:
                freq_hz_col = match_elem_col(freq_hz_candidates, target_gen_name)
                if freq_hz_col == -1:
                    freq_hz_col = match_elem_col(freq_hz_candidates, target_bus_name)
                speed_pu_col = match_elem_col(speed_pu_candidates, target_gen_name)
                if speed_pu_col == -1:
                    speed_pu_col = match_elem_col(speed_pu_candidates, target_bus_name)
            else:
                freq_hz_col = match_elem_col(freq_hz_candidates, target_bus_name)
                if freq_hz_col == -1:
                    freq_hz_col = match_elem_col(freq_hz_candidates, target_gen_name)
                speed_pu_col = match_elem_col(speed_pu_candidates, target_bus_name)
                if speed_pu_col == -1:
                    speed_pu_col = match_elem_col(speed_pu_candidates, target_gen_name)

                if freq_hz_col == -1 and freq_hz_candidates:
                    freq_hz_col = freq_hz_candidates[0]
                if speed_pu_col == -1 and speed_pu_candidates:
                    speed_pu_col = speed_pu_candidates[0]

            speed_col = freq_hz_col if freq_hz_col != -1 else speed_pu_col

            # 2. Voltage column selection: resolve (m:Ul, m:u) from the SAME element so HV bus kV and LV gen p.u. never mix
            if prefer_gen_channels and target_gen_name:
                volt_kv_col = match_elem_col(volt_kv_candidates, target_gen_name)
                volt_pu_col = match_elem_col(volt_pu_candidates, target_gen_name)
                if volt_kv_col == -1 and volt_pu_col == -1:
                    # Fallback to bus p.u. only so v_kv scales cleanly with target_gen's nominal_voltage_kv
                    volt_pu_col = match_elem_col(volt_pu_candidates, target_bus_name)
            else:
                volt_kv_col = match_elem_col(volt_kv_candidates, target_bus_name)
                volt_pu_col = match_elem_col(volt_pu_candidates, target_bus_name)

                if volt_kv_col == -1 and volt_pu_col == -1 and all_volt_candidates:
                    fb_col = all_volt_candidates[0]
                    fb_elem = elem_headers[fb_col] if fb_col < len(elem_headers) else ""
                    if fb_elem:
                        volt_kv_col = match_elem_col(volt_kv_candidates, fb_elem)
                        volt_pu_col = match_elem_col(volt_pu_candidates, fb_elem)
                    elif fb_col in volt_kv_candidates:
                        volt_kv_col = fb_col
                    else:
                        volt_pu_col = fb_col

            # 3. Active & Reactive Power column selection:
            def col_has_signal(c_idx: int) -> bool:
                if c_idx < 0:
                    return False
                for row_sample in data_rows[:15]:
                    if c_idx < len(row_sample) and abs(safe_float(row_sample[c_idx], 0.0)) > 1e-4:
                        return True
                return False

            if prefer_gen_channels and target_gen_name:
                p_col = match_elem_col(p_candidates, target_gen_name)
                q_col = match_elem_col(q_candidates, target_gen_name)
            else:
                p_col = match_elem_col(p_candidates, target_bus_name)
                q_col = match_elem_col(q_candidates, target_bus_name)
                if not col_has_signal(p_col):
                    p_col = -1
                if not col_has_signal(q_col):
                    q_col = -1

                if (p_col == -1 or q_col == -1) and bus_connected_names:
                    for b_elem_name in bus_connected_names:
                        if p_col == -1:
                            cand_p = match_elem_col(p_candidates, b_elem_name)
                            if col_has_signal(cand_p):
                                p_col = cand_p
                        if q_col == -1:
                            cand_q = match_elem_col(q_candidates, b_elem_name)
                            if col_has_signal(cand_q):
                                q_col = cand_q
                        if p_col != -1 and q_col != -1:
                            break

                telem_target = target_elem_name or target_gen_name
                if p_col == -1:
                    p_col = match_elem_col(p_candidates, telem_target)
                if q_col == -1:
                    q_col = match_elem_col(q_candidates, telem_target)
                if p_col == -1 and target_gen_name:
                    p_col = match_elem_col(p_candidates, target_gen_name)
                if q_col == -1 and target_gen_name:
                    q_col = match_elem_col(q_candidates, target_gen_name)
                if p_col == -1 and p_candidates:
                    p_col = p_candidates[0]
                if q_col == -1 and q_candidates:
                    q_col = q_candidates[0]

            # Record the exact element name (and terminal/cubicle side) used for P(t) and Q(t)
            pq_measured_element = target_bus_name or target_elem_name or target_gen_name or ""
            if 0 <= p_col < len(headers) and headers[p_col].strip():
                raw_elem_hdr = headers[p_col].strip()
                raw_var_hdr = var_headers[p_col] if p_col < len(var_headers) else ""
                side_tag = ""
                for b_side in ("bus1", "bus2", "bushv", "buslv"):
                    if b_side in raw_var_hdr:
                        side_tag = f" ({b_side})"
                        break
                pq_measured_element = f"{raw_elem_hdr}{side_tag}"

            t_vals = []
            f_vals = []
            v_pu_vals = []
            v_kv_vals = []
            p_vals = []
            q_vals = []

            # Detect nominal frequency from data if direct Hz column is present
            eff_nom_freq_hz = float(nominal_freq_hz) if nominal_freq_hz and nominal_freq_hz > 10.0 else 50.0
            for r in data_rows[:10]:
                for c in all_speed_candidates:
                    if c < len(r):
                        val_f = safe_float(r[c], default=0.0)
                        if 55.0 <= val_f <= 65.0:
                            eff_nom_freq_hz = 60.0
                            break
                        elif 45.0 <= val_f <= 55.0:
                            eff_nom_freq_hz = 50.0
                            break

            eff_nom_kv = float(nominal_voltage_kv) if nominal_voltage_kv and nominal_voltage_kv > 0.0 else 150.0

            for r in data_rows:
                if len(r) <= time_col:
                    continue

                # Parse time
                t_str = r[time_col].strip().replace(",", ".")
                try:
                    t = float(t_str)
                except (ValueError, TypeError):
                    continue

                # Parse frequency in Hz (direct Hz from m:fehz, or p.u. * eff_nom_freq_hz)
                f_val = eff_nom_freq_hz
                if speed_col != -1 and speed_col < len(r):
                    raw_f = safe_float(r[speed_col], default=-1.0)
                    if raw_f > 0.0:
                        if raw_f < 2.0:  # in p.u.
                            f_val = round(raw_f * eff_nom_freq_hz, 3)
                        else:  # already in Hz (from m:fehz)
                            f_val = round(raw_f, 3)
                    elif not prefer_gen_channels and len(all_speed_candidates) > 1:
                        for alt_col in all_speed_candidates:
                            if alt_col < len(r):
                                alt_raw = safe_float(r[alt_col], default=-1.0)
                                if alt_raw > 0.0:
                                    f_val = round(alt_raw * eff_nom_freq_hz, 3) if alt_raw < 2.0 else round(alt_raw, 3)
                                    break

                # Parse voltage in kV (m:Ul) and p.u. (m:u)
                raw_v_kv = safe_float(r[volt_kv_col], default=-1.0) if (volt_kv_col != -1 and volt_kv_col < len(r)) else -1.0
                raw_v_pu = safe_float(r[volt_pu_col], default=-1.0) if (volt_pu_col != -1 and volt_pu_col < len(r)) else -1.0

                if not prefer_gen_channels and volt_kv_col == -1 and volt_pu_col == -1 and raw_v_pu <= 0.0 and raw_v_kv <= 0.0 and volt_pu_candidates:
                    for alt_col in volt_pu_candidates:
                        if alt_col < len(r):
                            alt_v = safe_float(r[alt_col], default=-1.0)
                            if alt_v > 0.0:
                                raw_v_pu = alt_v
                                break

                if raw_v_kv > 0.0 and raw_v_pu > 0.0:
                    v_kv = round(raw_v_kv, 3)
                    v_pu = round(raw_v_pu, 4)
                elif raw_v_kv > 0.0:
                    v_kv = round(raw_v_kv, 3)
                    v_pu = round(raw_v_kv / eff_nom_kv, 4) if eff_nom_kv > 0 else 1.0
                elif raw_v_pu > 0.0:
                    if raw_v_pu > 2.5:  # Column actually contains kV
                        v_kv = round(raw_v_pu, 3)
                        v_pu = round(raw_v_pu / eff_nom_kv, 4) if eff_nom_kv > 0 else 1.0
                    else:
                        v_pu = round(raw_v_pu, 4)
                        v_kv = round(raw_v_pu * eff_nom_kv, 3)
                else:
                    v_pu = 1.0
                    v_kv = round(eff_nom_kv, 3)

                # Parse power P and Q
                p_val = 0.0
                if p_col != -1 and p_col < len(r):
                    p_val = round(safe_float(r[p_col], default=0.0), 2)

                q_val = 0.0
                if q_col != -1 and q_col < len(r):
                    q_val = round(safe_float(r[q_col], default=0.0), 2)

                t_vals.append(t)
                f_vals.append(f_val)
                v_pu_vals.append(v_pu)
                v_kv_vals.append(v_kv)
                p_vals.append(p_val)
                q_vals.append(q_val)

            if len(t_vals) > 5 and len(f_vals) == len(t_vals) and len(v_pu_vals) == len(t_vals):
                return {
                    "time_sec": t_vals,
                    "frequency_hz": f_vals,
                    "nominal_freq_hz": eff_nom_freq_hz,
                    "voltage_pu": v_pu_vals,
                    "voltage_kv": v_kv_vals,
                    "nominal_voltage_kv": eff_nom_kv,
                    "active_power_mw": p_vals,
                    "reactive_power_mvar": q_vals,
                    "pq_measured_element": pq_measured_element
                }
        except Exception as e:
            logger.warning(f"Error parsing PowerFactory CSV output: {e}")

        return None

    def _extract_via_comres(
        self,
        app,
        res,
        sim_duration_sec: float,
        target_gen_name: Optional[str] = None,
        target_bus_name: Optional[str] = None,
        target_elem_name: Optional[str] = None,
        nominal_freq_hz: float = 50.0,
        nominal_voltage_kv: float = 150.0,
        bus_connected_names: Optional[List[str]] = None
    ) -> Optional[Dict[str, Any]]:
        """Exports ElmRes to temporary CSV via native ComRes command and parses results."""
        if not res:
            return None

        scratch_dir = os.path.join(get_data_dir(), "scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        csv_path = os.path.join(scratch_dir, f"pf_rms_data_{os.getpid()}.csv")
        persistent_copy_path = os.path.join(scratch_dir, "last_pf_rms_export.csv")

        if os.path.exists(csv_path):
            try:
                os.remove(csv_path)
            except Exception:
                pass

        comres = app.GetFromStudyCase("ComRes")
        created_temp_comres = False
        if not comres:
            try:
                sc = app.GetActiveStudyCase()
                if sc:
                    comres = sc.CreateObject("ComRes", "GIAT_Temp_ComRes")
                    created_temp_comres = bool(comres)
                if not comres:
                    comres = app.CreateObject("ComRes", "GIAT_Temp_ComRes")
                    created_temp_comres = bool(comres)
            except Exception:
                pass

        if not comres:
            return None

        try:
            comres.SetAttribute("pResult", res)
            comres.SetAttribute("iopt_exp", 6)   # 6 = CSV
            comres.SetAttribute("f_name", csv_path)
            comres.SetAttribute("iopt_csel", 0)  # All variables
            comres.SetAttribute("iopt_sep", 0)   # Comma separated
            comres.SetAttribute("iopt_locn", 1)  # Header with element name
            err = comres.Execute()

            if os.path.exists(csv_path) and os.path.getsize(csv_path) > 50:
                # Save a persistent copy so user can inspect raw CSV
                try:
                    import shutil
                    shutil.copy2(csv_path, persistent_copy_path)
                except Exception:
                    pass

                parsed = self._parse_pf_exported_csv(
                    csv_path,
                    target_gen_name=target_gen_name,
                    target_bus_name=target_bus_name,
                    target_elem_name=target_elem_name,
                    nominal_freq_hz=nominal_freq_hz,
                    nominal_voltage_kv=nominal_voltage_kv,
                    bus_connected_names=bus_connected_names
                )
                try:
                    os.remove(csv_path)
                except Exception:
                    pass
                if (
                    parsed 
                    and len(parsed.get("time_sec", [])) > 5
                    and len(parsed.get("frequency_hz", [])) > 5
                    and len(parsed.get("voltage_pu", [])) > 5
                ):
                    logger.info(f"Successfully extracted {len(parsed['time_sec'])} live time steps from PowerFactory ElmRes via ComRes!")
                    return parsed
        except Exception as e:
            logger.debug(f"ComRes execution note: {e}")
        finally:
            if created_temp_comres and comres:
                try:
                    comres.Delete()
                except Exception:
                    pass

        return None

    def _extract_via_elmres_direct(
        self,
        res,
        target_gen,
        pcc_bus,
        target_elem,
        nominal_freq_hz: float = 50.0,
        nominal_voltage_kv: float = 150.0,
        bus_connected_elems: Optional[List[Any]] = None,
        prefer_gen_channels: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Extracts data directly in memory from PowerFactory ElmRes object methods (handles both scalar and (err, val) tuple returns)."""
        if not res:
            return None

        def _unpack_pf_num(raw_ret, default_val: float = 0.0) -> float:
            try:
                if isinstance(raw_ret, (tuple, list)):
                    if len(raw_ret) >= 2:
                        if int(raw_ret[0]) != 0:
                            return default_val
                        v = float(raw_ret[1])
                    elif len(raw_ret) == 1:
                        v = float(raw_ret[0])
                    else:
                        return default_val
                else:
                    v = float(raw_ret)
                return v if np.isfinite(v) else default_val
            except Exception:
                return default_val

        try:
            if hasattr(res, "Load"):
                res.Load()
            n_rows = safe_get_attr(res, "GetNumberOfRows")
            if callable(n_rows):
                raw_nr = n_rows()
                n_rows = int(raw_nr[1] if isinstance(raw_nr, (tuple, list)) and len(raw_nr) >= 2 else raw_nr)
            else:
                n_rows = 0

            if not n_rows or n_rows <= 5:
                return None

            t_vals = []
            f_vals = []
            v_pu_vals = []
            v_kv_vals = []
            p_vals = []
            q_vals = []

            eff_nom_freq = float(nominal_freq_hz) if nominal_freq_hz and nominal_freq_hz > 10.0 else 50.0
            eff_nom_kv = float(nominal_voltage_kv) if nominal_voltage_kv and nominal_voltage_kv > 0.0 else 150.0

            # Locate frequency columns (prefer target_gen first when prefer_gen_channels=True, else bus first)
            col_speed = -1
            if prefer_gen_channels and target_gen and hasattr(res, "FindColumn"):
                for var in ["m:fehz", "s:xspeed", "s:fe", "m:fe"]:
                    try:
                        c = res.FindColumn(target_gen, var)
                        if isinstance(c, (tuple, list)):
                            c = c[-1]
                        if int(c) >= 0:
                            col_speed = int(c)
                            break
                    except Exception:
                        pass
            if col_speed < 0 and pcc_bus and hasattr(res, "FindColumn"):
                for var in ["m:fehz", "m:fe"]:
                    try:
                        c = res.FindColumn(pcc_bus, var)
                        if isinstance(c, (tuple, list)):
                            c = c[-1]
                        if int(c) >= 0:
                            col_speed = int(c)
                            break
                    except Exception:
                        pass
            if col_speed < 0 and target_gen and hasattr(res, "FindColumn"):
                for var in ["m:fehz", "s:xspeed", "s:fe", "m:fe"]:
                    try:
                        c = res.FindColumn(target_gen, var)
                        if isinstance(c, (tuple, list)):
                            c = c[-1]
                        if int(c) >= 0:
                            col_speed = int(c)
                            break
                    except Exception:
                        pass

            # Locate voltage columns from the SAME element (never mix m:Ul from one element with m:u from another)
            col_volt_kv = -1
            col_volt_pu = -1
            volt_search_objs = ([target_gen, pcc_bus] if prefer_gen_channels else [pcc_bus, target_gen])
            if hasattr(res, "FindColumn"):
                for idx_vo, v_obj in enumerate(volt_search_objs):
                    if not v_obj:
                        continue
                    cand_kv = -1
                    cand_pu = -1
                    # When prefer_gen_channels falls back to pcc_bus (idx_vo == 1), only take p.u. so HV kV isn't paired with LV nominal_voltage_kv
                    allow_direct_kv = not (prefer_gen_channels and idx_vo > 0)
                    if allow_direct_kv:
                        for var in ["m:Ul", "m:Ul:bus1"]:
                            try:
                                c = res.FindColumn(v_obj, var)
                                if isinstance(c, (tuple, list)):
                                    c = c[-1]
                                if int(c) >= 0:
                                    cand_kv = int(c)
                                    break
                            except Exception:
                                pass
                    for var in ["m:u", "m:u:bus1", "m:u1"]:
                        try:
                            c = res.FindColumn(v_obj, var)
                            if isinstance(c, (tuple, list)):
                                c = c[-1]
                            if int(c) >= 0:
                                cand_pu = int(c)
                                break
                        except Exception:
                            pass
                    if cand_kv >= 0 or cand_pu >= 0:
                        col_volt_kv = cand_kv
                        col_volt_pu = cand_pu
                        break

            # Locate P & Q columns
            col_p = -1
            col_q = -1
            pq_candidate_objs = []
            if prefer_gen_channels and target_gen:
                pq_candidate_objs.append(target_gen)
            else:
                if pcc_bus:
                    pq_candidate_objs.append(pcc_bus)
                if bus_connected_elems:
                    pq_candidate_objs.extend([e for e in bus_connected_elems if e])
                if target_elem:
                    pq_candidate_objs.append(target_elem)
                if target_gen:
                    pq_candidate_objs.append(target_gen)

            pq_measured_element = (
                safe_get_attr(target_gen, "loc_name", "") if (prefer_gen_channels and target_gen)
                else (safe_get_attr(pcc_bus, "loc_name", "") if pcc_bus else "")
            )
            if hasattr(res, "FindColumn"):
                for cand_obj in pq_candidate_objs:
                    p_side_var, q_side_var, b_side_lbl = self._get_bus_side_pq_vars(cand_obj, pcc_bus)
                    p_var_list = ["m:Pflow", "m:Pout", p_side_var, "m:P:bus1", "m:P:bushv", "m:P:bus2", "m:P:buslv", "m:P"]
                    q_var_list = ["m:Qflow", "m:Qout", q_side_var, "m:Q:bus1", "m:Q:bushv", "m:Q:bus2", "m:Q:buslv", "m:Q"]
                    if col_p < 0:
                        for var in p_var_list:
                            try:
                                c = res.FindColumn(cand_obj, var)
                                if isinstance(c, (tuple, list)):
                                    c = c[-1]
                                c = int(c)
                                if c >= 0 and (prefer_gen_channels or abs(_unpack_pf_num(res.GetValue(0, c), 0.0)) > 1e-4):
                                    col_p = c
                                    c_name = safe_get_attr(cand_obj, "loc_name", "")
                                    side_str = f" ({b_side_lbl})" if b_side_lbl in var and b_side_lbl else ""
                                    pq_measured_element = f"{c_name}{side_str}"
                                    break
                            except Exception:
                                pass
                    if col_q < 0:
                        for var in q_var_list:
                            try:
                                c = res.FindColumn(cand_obj, var)
                                if isinstance(c, (tuple, list)):
                                    c = c[-1]
                                c = int(c)
                                if c >= 0 and (prefer_gen_channels or abs(_unpack_pf_num(res.GetValue(0, c), 0.0)) > 1e-4):
                                    col_q = c
                                    break
                            except Exception:
                                pass
                    if col_p >= 0 and col_q >= 0:
                        break

            for r in range(n_rows):
                t = _unpack_pf_num(res.GetTime(r), float(r) * 0.01)
                t_vals.append(t)

                if col_speed >= 0:
                    val = _unpack_pf_num(res.GetValue(r, col_speed), -1.0)
                    if val > 0.0:
                        f_vals.append(round(val * eff_nom_freq, 3) if val < 2.0 else round(val, 3))
                    else:
                        f_vals.append(eff_nom_freq)
                else:
                    f_vals.append(eff_nom_freq)

                v_kv_val = _unpack_pf_num(res.GetValue(r, col_volt_kv), -1.0) if col_volt_kv >= 0 else -1.0
                v_pu_val = _unpack_pf_num(res.GetValue(r, col_volt_pu), -1.0) if col_volt_pu >= 0 else -1.0

                if v_kv_val > 0.0 and v_pu_val > 0.0:
                    v_kv_vals.append(round(v_kv_val, 3))
                    v_pu_vals.append(round(v_pu_val, 4))
                elif v_kv_val > 0.0:
                    v_kv_vals.append(round(v_kv_val, 3))
                    v_pu_vals.append(round(v_kv_val / eff_nom_kv, 4) if eff_nom_kv > 0 else 1.0)
                elif v_pu_val > 0.0:
                    v_pu_vals.append(round(v_pu_val, 4))
                    v_kv_vals.append(round(v_pu_val * eff_nom_kv, 3))
                else:
                    v_pu_vals.append(1.0)
                    v_kv_vals.append(round(eff_nom_kv, 3))

                if col_p >= 0:
                    p_vals.append(round(_unpack_pf_num(res.GetValue(r, col_p), 0.0), 2))
                else:
                    p_vals.append(0.0)

                if col_q >= 0:
                    q_vals.append(round(_unpack_pf_num(res.GetValue(r, col_q), 0.0), 2))
                else:
                    q_vals.append(0.0)

            if len(t_vals) > 5 and len(f_vals) == len(t_vals) and len(v_pu_vals) == len(t_vals):
                logger.info(f"Direct ElmRes extraction succeeded: {len(t_vals)} points.")
                return {
                    "time_sec": t_vals,
                    "frequency_hz": f_vals,
                    "nominal_freq_hz": eff_nom_freq,
                    "voltage_pu": v_pu_vals,
                    "voltage_kv": v_kv_vals,
                    "nominal_voltage_kv": eff_nom_kv,
                    "active_power_mw": p_vals,
                    "reactive_power_mvar": q_vals,
                    "pq_measured_element": pq_measured_element
                }
        except Exception as e:
            logger.debug(f"Direct ElmRes extraction note: {e}")

        return None

    def _generate_physics_model(
        self,
        event_type: str,
        fault_clearing_time_ms: float = 120.0,
        sim_duration_sec: float = 5.0,
        with_smr: bool = True,
        load_factor: float = 1.0,
        target_capacity_mw: float = 150.0,
        target_element_name: Optional[str] = None,
        monitored_bus_name: Optional[str] = None,
        nominal_freq_hz: float = 50.0,
        nominal_voltage_kv: float = 150.0
    ) -> Dict[str, Any]:
        """Generates physics-based dynamic response curves based on grid parameters."""
        t_vec = np.linspace(0, float(sim_duration_sec), 300)
        clearing_sec = fault_clearing_time_ms / 1000.0
        fault_start = 1.0
        fault_end = fault_start + clearing_sec

        freq_vec = np.ones_like(t_vec) * float(nominal_freq_hz)
        volt_vec = np.ones_like(t_vec) * 1.0

        evt_lower = event_type.lower()
        mask_fault = (t_vec >= fault_start) & (t_vec <= fault_end)
        mask_rec = (t_vec > fault_end) & (t_vec <= fault_end + 2.5)

        p_base = float(target_capacity_mw * load_factor)
        p_vec = np.ones_like(t_vec) * p_base
        q_vec = np.ones_like(t_vec) * (p_base * 0.3)

        if "load" in evt_lower:
            # Load Trip: Generation surplus -> Over-frequency surge
            rise_peak = 0.55 if load_factor > 0.8 else 0.40
            freq_vec[mask_fault] = nominal_freq_hz + (rise_peak * 0.4) * (t_vec[mask_fault] - fault_start) / clearing_sec
            freq_vec[mask_rec] = nominal_freq_hz + rise_peak * np.exp(-1.8 * (t_vec[mask_rec] - fault_end))
            freq_vec[t_vec > fault_end + 2.5] = nominal_freq_hz + 0.05
            volt_vec[mask_rec] = 1.01 + 0.01 * (1.0 - np.exp(-2.0 * (t_vec[mask_rec] - fault_end)))
            p_vec[t_vec >= fault_start] = p_base * np.exp(-2.2 * (t_vec[t_vec >= fault_start] - fault_start))
            f_nadir = float(np.max(freq_vec))
            v_min = 0.995
        elif "smr" in evt_lower:
            # SMR Trip: Major loss -> Frequency Drop to Nadir
            dip_depth = 0.85 if with_smr else 0.50
            freq_vec[mask_fault] = nominal_freq_hz - dip_depth * np.sin(np.pi * (t_vec[mask_fault] - fault_start) / clearing_sec)
            freq_vec[mask_rec] = (nominal_freq_hz - dip_depth) + dip_depth * (1.0 - np.exp(-2.2 * (t_vec[mask_rec] - fault_end)))
            freq_vec[t_vec > fault_end + 2.5] = nominal_freq_hz - 0.05
            volt_vec[mask_fault] = 0.15 + 0.03 * np.random.rand(np.sum(mask_fault))
            volt_vec[mask_rec] = 0.85 + 0.14 * (1.0 - np.exp(-3.0 * (t_vec[mask_rec] - fault_end)))
            p_vec[t_vec >= fault_start] = p_base * np.exp(-1.8 * (t_vec[t_vec >= fault_start] - fault_start))
            f_nadir = float(np.min(freq_vec))
            v_min = float(np.min(volt_vec))
        elif "gen" in evt_lower:
            # Non-SMR Gen Trip -> Frequency Drop to Nadir
            dip_depth = 0.65
            freq_vec[mask_fault] = nominal_freq_hz - dip_depth * np.sin(np.pi * (t_vec[mask_fault] - fault_start) / clearing_sec)
            freq_vec[mask_rec] = (nominal_freq_hz - dip_depth) + dip_depth * (1.0 - np.exp(-2.5 * (t_vec[mask_rec] - fault_end)))
            freq_vec[t_vec > fault_end + 2.5] = nominal_freq_hz - 0.02
            volt_vec[mask_fault] = 0.45 + 0.03 * np.random.rand(np.sum(mask_fault))
            volt_vec[mask_rec] = 0.90 + 0.09 * (1.0 - np.exp(-3.0 * (t_vec[mask_rec] - fault_end)))
            p_vec[t_vec >= fault_start] = p_base * np.exp(-2.0 * (t_vec[t_vec >= fault_start] - fault_start))
            f_nadir = float(np.min(freq_vec))
            v_min = float(np.min(volt_vec))
        else:
            # Line Trip (N-1 or N-2): Severe voltage dip during fault, mild/moderate frequency transient
            is_n2_sim = "n-2" in evt_lower or "n2" in evt_lower or (target_element_name and "|" in target_element_name)
            dip_depth = 0.52 if is_n2_sim else 0.40
            freq_vec[mask_fault] = nominal_freq_hz - dip_depth * np.sin(np.pi * (t_vec[mask_fault] - fault_start) / clearing_sec)
            freq_vec[mask_rec] = (nominal_freq_hz - dip_depth) + dip_depth * (1.0 - np.exp(-3.0 * (t_vec[mask_rec] - fault_end)))
            freq_vec[t_vec > fault_end + 2.5] = nominal_freq_hz
            volt_vec[mask_fault] = (0.55 if is_n2_sim else 0.65) + 0.05 * np.random.rand(np.sum(mask_fault))
            volt_vec[mask_rec] = (0.91 if is_n2_sim else 0.93) + 0.06 * (1.0 - np.exp(-3.0 * (t_vec[mask_rec] - fault_end)))
            p_vec[t_vec >= fault_start] = p_base * np.exp(-1.8 * (t_vec[t_vec >= fault_start] - fault_start))
            f_nadir = float(np.min(freq_vec))
            v_min = float(np.min(volt_vec))

        volt_kv_vec = np.round(volt_vec * float(nominal_voltage_kv), 3)
        _, _, f_nadir = find_transient_nadir(
            t_vec,
            freq_vec,
            event_type=event_type,
            fault_clearing_time_ms=fault_clearing_time_ms
        )
        _, _, f_max = find_transient_peak(
            t_vec,
            freq_vec,
            event_type=event_type,
            fault_clearing_time_ms=fault_clearing_time_ms
        )

        out_payload = {
            "event_type": event_type,
            "fault_clearing_time_ms": fault_clearing_time_ms,
            "sim_duration_sec": sim_duration_sec,
            "time_sec": t_vec.tolist(),
            "frequency_hz": freq_vec.tolist(),
            "nominal_freq_hz": float(nominal_freq_hz),
            "voltage_pu": volt_vec.tolist(),
            "voltage_kv": volt_kv_vec.tolist(),
            "nominal_voltage_kv": float(nominal_voltage_kv),
            "active_power_mw": p_vec.tolist(),
            "reactive_power_mvar": q_vec.tolist(),
            "freq_nadir_hz": round(f_nadir, 2),
            "freq_max_hz": round(f_max, 2),
            "min_voltage_pu": round(v_min, 3),
            "min_voltage_kv": round(float(np.min(volt_kv_vec)), 2),
            "target_element": target_element_name or event_type,
            "pq_measured_element": target_element_name or event_type,
            "monitored_bus_name": monitored_bus_name or "PCC Bus",
            "is_live_pf": False
        }

        # Populate synthetic generator_dynamics in offline physics fallback mode
        synth_gens = {}
        default_gen_specs = [
            ("PLTN_SMR_1", 50.0, 15.0, True),
            ("PLTG MPP Air Anyir 1", 45.0, 14.0, False),
            ("PLTU Air Anyir 1", 30.0, 10.0, False),
            ("PLTD Merawang", 25.0, 8.0, False),
        ]
        t_el_str = str(target_element_name or "").lower()
        for idx_g, (g_nm, g_p0, g_q0, is_smr_g) in enumerate(default_gen_specs):
            if is_smr_g and not with_smr:
                continue
            g_f = np.round(freq_vec - 0.01 * idx_g * np.sin(np.pi * np.clip((t_vec - 1.0) / 1.8, 0, 1)), 3)
            g_v_pu = np.round(np.clip(volt_vec * (1.0 - 0.003 * idx_g), 0.1, 1.15), 4)
            g_v_kv = np.round(g_v_pu * float(nominal_voltage_kv), 3)
            is_tripped_g = (g_nm.lower() in t_el_str) or (is_smr_g and "smr" in evt_lower) or (not is_smr_g and idx_g == 1 and "gen" in evt_lower)
            if is_tripped_g:
                g_p = np.where(t_vec < 1.0, g_p0 * load_factor, 0.0)
                g_q = np.where(t_vec < 1.0, g_q0 * load_factor, 0.0)
            else:
                # Governor droop pickup / response on online generators
                delta_f = (float(nominal_freq_hz) - g_f) / max(1.0, float(nominal_freq_hz))
                g_p = np.round(g_p0 * load_factor * (1.0 + 12.0 * delta_f), 2)
                g_q = np.round(g_q0 * load_factor * (1.0 + 2.5 * (1.0 - g_v_pu)), 2)
            synth_gens[g_nm] = {
                "gen_name": g_nm,
                "bus_name": monitored_bus_name or "PCC Bus",
                "nominal_voltage_kv": float(nominal_voltage_kv),
                "outserv": False,
                "frequency_hz": g_f.tolist(),
                "voltage_pu": g_v_pu.tolist(),
                "voltage_kv": g_v_kv.tolist(),
                "active_power_mw": np.round(g_p, 2).tolist(),
                "reactive_power_mvar": np.round(g_q, 2).tolist(),
            }
        out_payload["generator_dynamics"] = synth_gens

        if "load" in evt_lower and target_element_name:
            parts = [p.strip() for p in str(target_element_name).split("|") if p.strip()]
            if parts:
                out_payload["monitored_bus_name"] = parts[0]
                multi_series = []
                for idx_b, b_lbl in enumerate(parts):
                    scale_b = max(0.5, 1.0 - 0.12 * idx_b)
                    f_b = np.round(freq_vec - 0.015 * idx_b * np.sin(np.pi * np.clip((t_vec - 1.0) / 2.0, 0, 1)), 3)
                    v_b_pu = np.round(np.clip(volt_vec * (1.0 - 0.004 * idx_b), 0.85, 1.10), 4)
                    v_b_kv = np.round(v_b_pu * float(nominal_voltage_kv), 3)
                    p_b = np.round(p_vec * scale_b, 2)
                    q_b = np.round(q_vec * scale_b, 2)
                    multi_series.append({
                        "bus_name": b_lbl,
                        "nominal_voltage_kv": float(nominal_voltage_kv),
                        "pq_measured_element": f"{b_lbl} Loads",
                        "frequency_hz": f_b.tolist(),
                        "voltage_pu": v_b_pu.tolist(),
                        "voltage_kv": v_b_kv.tolist(),
                        "active_power_mw": p_b.tolist(),
                        "reactive_power_mvar": q_b.tolist()
                    })
                if len(multi_series) >= 1:
                    out_payload["multi_bus_series"] = multi_series

        if ("n-2" in evt_lower or "n2" in evt_lower) and target_element_name and "|" in target_element_name:
            parts = [p.strip() for p in target_element_name.split("|") if p.strip()]
            if len(parts) >= 2 and parts[0] != parts[1]:
                bus_1_lbl = f"{parts[0]} Bus"
                bus_2_lbl = f"{parts[1]} Bus"
                out_payload["monitored_bus_name"] = bus_1_lbl
                out_payload["pq_measured_element"] = parts[0]
                out_payload["monitored_bus_2_name"] = bus_2_lbl
                out_payload["pq_measured_element_2"] = parts[1]
                out_payload["nominal_voltage_2_kv"] = float(nominal_voltage_kv)
                freq_2_vec = np.clip(freq_vec - 0.04 * np.sin(np.pi * np.clip((t_vec - 1.0) / 1.5, 0, 1)), 47.0, 52.0)
                volt_2_pu = np.clip(volt_vec * 0.985, 0.1, 1.1)
                volt_2_kv = np.round(volt_2_pu * float(nominal_voltage_kv), 3)
                out_payload["frequency_2_hz"] = np.round(freq_2_vec, 3).tolist()
                out_payload["voltage_2_pu"] = np.round(volt_2_pu, 4).tolist()
                out_payload["voltage_2_kv"] = volt_2_kv.tolist()
                out_payload["active_power_2_mw"] = np.round(p_vec * 0.85, 2).tolist()
                out_payload["reactive_power_2_mvar"] = np.round(q_vec * 0.85, 2).tolist()

        return out_payload

    def run_rms_simulation(
        self,
        event_type: str = "SMR Trip",
        fault_clearing_time_ms: float = 120.0,
        sim_duration_sec: float = 5.0,
        target_element_name: Optional[str] = None,
        target_bus_name: Optional[str] = None,
        scenario_name: Optional[str] = None,
        with_smr: bool = True,
        load_factor: float = 1.0,
        smr_name: Optional[str] = None,
        target_element_2_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Executes native PowerFactory ComInc & ComSim time-domain simulation safely:
        1. Activates Peak vs Low load operational scenario and applies generation dispatch.
        2. Injects contingency trip events into IntEvt at t = 1.00s (supports N-1 and N-2).
        3. Configures ElmRes channel recording for rotor speed, frequency (Hz), bus voltage (kV & p.u.), P, Q.
        4. Runs native ComInc (Initial Conditions) and ComSim (Simulation).
        5. Extracts genuine PowerFactory time-series data (including dual-bus data for non-colocated N-2 line trips).
        """
        if self.connector and self.connector.is_connected and self.connector.app:
            evt_folder = None
            try:
                return self._run_live_pf_rms_simulation(
                    event_type=event_type,
                    fault_clearing_time_ms=fault_clearing_time_ms,
                    sim_duration_sec=sim_duration_sec,
                    target_element_name=target_element_name,
                    target_bus_name=target_bus_name,
                    scenario_name=scenario_name,
                    with_smr=with_smr,
                    load_factor=load_factor,
                    smr_name=smr_name,
                    target_element_2_name=target_element_2_name,
                )
            finally:
                evt_folder = getattr(self, "_active_temp_evt_folder", None)
                if evt_folder is not None or getattr(self, "_orig_cmd_events", None):
                    self._restore_user_evt_folder(evt_folder)
                    self._active_temp_evt_folder = None

        # Offline / Fallback ONLY when PowerFactory is disconnected (Grid Simulation Mode)
        target_cap = 150.0
        if target_element_name and "45" in target_element_name:
            target_cap = 45.0
        elif target_element_name and "52" in target_element_name:
            target_cap = 52.0

        fb_bus_name = target_bus_name or "PCC Bus"
        return self._generate_physics_model(
            event_type,
            fault_clearing_time_ms,
            sim_duration_sec,
            with_smr,
            load_factor,
            target_cap,
            target_element_name=target_element_name,
            monitored_bus_name=fb_bus_name
        )

    def _run_live_pf_rms_simulation(
        self,
        event_type: str = "SMR Trip",
        fault_clearing_time_ms: float = 120.0,
        sim_duration_sec: float = 5.0,
        target_element_name: Optional[str] = None,
        target_bus_name: Optional[str] = None,
        scenario_name: Optional[str] = None,
        with_smr: bool = True,
        load_factor: float = 1.0,
        smr_name: Optional[str] = None,
        target_element_2_name: Optional[str] = None
    ) -> Dict[str, Any]:
        if True:
            app = self.connector.app
            logger.info(f"Executing PowerFactory RMS Simulation: '{event_type}' on '{self.connector.active_project_name}'")

            active_case = app.GetActiveStudyCase()
            if not active_case:
                study_folder = app.GetProjectFolder("study")
                if study_folder:
                    cases = study_folder.GetContents("*.SetCase")
                    if cases:
                        cases[0].Activate()

            # 1. Activate corresponding native Operation Scenario in PowerFactory (Peak Load vs Low Load)
            # If no native Operation Scenario is detected, fallback to proportional load scaling from Scenario Mapper
            is_low = is_low_load_scenario(scenario_name or event_type, load_factor)
            has_native_scen = self._activate_scheme(is_low_load=is_low)
            self._apply_scenario_state(
                with_smr=with_smr,
                load_factor=load_factor,
                smr_name=smr_name,
                has_native_scenario=has_native_scen
            )

            # 2. Get IntEvt Folder & Inject Events
            evt_folder = self._get_or_create_evt_folder(app)
            self._active_temp_evt_folder = evt_folder
            target_elem, evt_desc = self._create_contingency_events(
                app,
                evt_folder,
                event_type,
                target_element_name,
                fault_clearing_time_ms,
                target_element_2_name=target_element_2_name
            )
            target_elem_2 = getattr(self, "_last_target_elem_2", None)
            monitored_load_buses = getattr(self, "_last_monitored_load_buses", []) or []
            substation_loads_map = getattr(self, "_last_substation_loads_map", {}) or {}
            tripped_gen_names_set = getattr(self, "_last_tripped_gen_names", set()) or set()

            pcc_bus = self._find_element(app, "ElmTerm", target_bus_name, allow_fallback_first=True)

            if target_elem is None:
                nom_f_err = self._get_nominal_freq_hz(app)
                nom_kv_err = self._get_bus_nominal_kv(pcc_bus)
                pcc_nm_err = safe_get_attr(pcc_bus, "loc_name", target_bus_name or "PCC Bus")
                full_err = f"PowerFactory Contingency Setup Failed: {evt_desc}"
                logger.error(full_err)
                self._restore_user_evt_folder(evt_folder)
                return {
                    "sim_success": False,
                    "sim_error": full_err,
                    "pf_error_code": 1,
                    "event_type": event_type,
                    "fault_clearing_time_ms": fault_clearing_time_ms,
                    "sim_duration_sec": sim_duration_sec,
                    "time_sec": [],
                    "frequency_hz": [],
                    "nominal_freq_hz": nom_f_err,
                    "voltage_pu": [],
                    "voltage_kv": [],
                    "nominal_voltage_kv": nom_kv_err,
                    "active_power_mw": [],
                    "reactive_power_mvar": [],
                    "freq_nadir_hz": 0.0,
                    "freq_max_hz": 0.0,
                    "min_voltage_pu": 0.0,
                    "min_voltage_kv": 0.0,
                    "target_element": target_element_name or event_type,
                    "pq_measured_element": target_element_name or event_type,
                    "monitored_bus_name": pcc_nm_err,
                    "is_live_pf": True,
                }

            # 3. Setup Monitored Elements & ElmRes
            # For N-2 Line Trip: check if target_elem and target_elem_2 share a common terminal bus.
            # If they share a bus, monitor that common bus; if not, monitor both Bus 1 and Bus 2!
            monitored_bus = None
            monitored_bus_2 = None

            if monitored_load_buses:
                monitored_bus = monitored_load_buses[0]
            elif target_elem_2 is not None:
                terms_1 = self._get_line_terminal_buses(target_elem)
                terms_2 = self._get_line_terminal_buses(target_elem_2)
                names_2 = {safe_get_attr(b, "loc_name", ""): b for b in terms_2 if safe_get_attr(b, "loc_name", "")}
                shared_bus = None
                for b1 in terms_1:
                    b1_nm = safe_get_attr(b1, "loc_name", "")
                    if b1_nm and b1_nm in names_2:
                        shared_bus = b1
                        break
                if shared_bus is not None:
                    monitored_bus = shared_bus
                    monitored_bus_2 = None
                    logger.info(f"N-2 Lines share common bus '{safe_get_attr(shared_bus, 'loc_name', '')}'; monitoring shared bus.")
                else:
                    monitored_bus = self._get_connected_bus(target_elem) or pcc_bus
                    monitored_bus_2 = self._get_connected_bus(target_elem_2)
                    if monitored_bus and monitored_bus_2 and safe_get_attr(monitored_bus, "loc_name", "") == safe_get_attr(monitored_bus_2, "loc_name", ""):
                        monitored_bus_2 = None
                    elif monitored_bus_2:
                        logger.info(
                            f"N-2 Lines are on separate buses: monitoring both "
                            f"Bus 1='{safe_get_attr(monitored_bus, 'loc_name', '')}' and "
                            f"Bus 2='{safe_get_attr(monitored_bus_2, 'loc_name', '')}'."
                        )
            else:
                tripped_bus = self._get_connected_bus(target_elem)
                monitored_bus = tripped_bus or pcc_bus

            monitored_bus_name = safe_get_attr(monitored_bus, "loc_name", target_bus_name or "PCC Bus")
            monitored_bus_2_name = safe_get_attr(monitored_bus_2, "loc_name", "") if monitored_bus_2 else None

            # Read nominal network frequency (frnom in Hz) and monitored bus nominal voltage (uknom in kV)
            nominal_freq_hz = self._get_nominal_freq_hz(app)
            nominal_voltage_kv = self._get_bus_nominal_kv(monitored_bus)
            nominal_voltage_2_kv = self._get_bus_nominal_kv(monitored_bus_2) if monitored_bus_2 else nominal_voltage_kv

            # Select an in-service, NON-TRIPPED synchronized generator as fallback frequency reference
            # (Never use a generator tripped open at t = 1.0 s for grid frequency fallback, as its disconnected shaft overspeeds!)
            target_gen = None
            if with_smr:
                for smr_cand_nm in parse_smr_names(smr_name):
                    if smr_cand_nm.strip().lower() not in tripped_gen_names_set:
                        g_smr_cand = self._find_element(app, "ElmSym", smr_cand_nm, allow_fallback_first=False)
                        if g_smr_cand and int(safe_get_attr(g_smr_cand, "outserv", 0) or 0) == 0:
                            target_gen = g_smr_cand
                            break
            if target_gen is None:
                for g_cand in (app.GetCalcRelevantObjects("*.ElmSym") or []):
                    g_cand_nm = (safe_get_attr(g_cand, "loc_name", "") or "").strip().lower()
                    if int(safe_get_attr(g_cand, "outserv", 0) or 0) == 0 and g_cand_nm not in tripped_gen_names_set:
                        if not with_smr and is_smr_generator_name(g_cand_nm, smr_name):
                            continue
                        target_gen = g_cand
                        break
            if target_gen is None and ("smr" in event_type.lower() or "gen" in event_type.lower()):
                target_gen = target_elem

            # Register channels for monitored_bus (m:fehz, m:Ul, m:Pflow, m:Qflow), connected bus branches (exact cubicle side), and target_elem
            bus_connected_elems = self._get_bus_connected_elements(app, monitored_bus, exclude_elem=target_elem, exclude_elem_2=target_elem_2)
            bus_connected_names = [safe_get_attr(e, "loc_name", "") for e in bus_connected_elems if e]
            monitored = [monitored_bus] + bus_connected_elems + [target_elem, target_gen]
            res_obj = self._setup_res_variables(app, monitored, monitored_bus=monitored_bus, reset_existing=True)

            # Register all selected Load Substation Buses and their tripped loads/connected branches into ElmRes
            multi_load_bus_meta = []
            if monitored_load_buses:
                for b_ld_obj in monitored_load_buses:
                    b_ld_nm = safe_get_attr(b_ld_obj, "loc_name", "")
                    if not b_ld_nm:
                        continue
                    b_ld_nom_kv = self._get_bus_nominal_kv(b_ld_obj)
                    ld_objs_at_b = substation_loads_map.get(b_ld_nm, [])
                    conn_elems_b = self._get_bus_connected_elements(app, b_ld_obj)
                    conn_names_b = [safe_get_attr(e, "loc_name", "") for e in conn_elems_b if e]
                    ld_names_b = [safe_get_attr(e, "loc_name", "") for e in ld_objs_b if e] if (ld_objs_b := ld_objs_at_b) else []
                    self._setup_res_variables(app, [b_ld_obj] + ld_objs_at_b + conn_elems_b, monitored_bus=b_ld_obj)
                    multi_load_bus_meta.append({
                        "bus_obj": b_ld_obj,
                        "bus_name": b_ld_nm,
                        "nominal_kv": b_ld_nom_kv,
                        "load_objs": ld_objs_at_b,
                        "load_names": ld_names_b,
                        "conn_elems": conn_elems_b,
                        "conn_names": conn_names_b
                    })

            bus_2_connected_elems = []
            bus_2_connected_names = []
            if monitored_bus_2:
                bus_2_connected_elems = self._get_bus_connected_elements(app, monitored_bus_2, exclude_elem=target_elem, exclude_elem_2=target_elem_2)
                bus_2_connected_names = [safe_get_attr(e, "loc_name", "") for e in bus_2_connected_elems if e]
                monitored_2 = [monitored_bus_2] + bus_2_connected_elems + [target_elem_2]
                self._setup_res_variables(app, monitored_2, monitored_bus=monitored_bus_2)

            # Register ALL in-service generators (ElmSym) and their connected terminal buses into ElmRes so the user can inspect any online generator's f(t), V(t), P(t), Q(t)
            all_gen_meta = []
            seen_gen_names = set()
            for g_obj in (app.GetCalcRelevantObjects("*.ElmSym") or []):
                g_nm = safe_get_attr(g_obj, "loc_name", "")
                if not g_nm or g_nm in seen_gen_names:
                    continue
                g_outserv = int(safe_get_attr(g_obj, "outserv", 0) or 0) != 0
                if g_outserv or (is_smr_generator_name(g_nm, smr_name) and not with_smr):
                    continue
                seen_gen_names.add(g_nm)
                g_bus_obj = self._get_direct_terminal_bus(g_obj) or self._get_connected_bus(g_obj)
                g_hv_bus_obj = self._get_connected_bus(g_obj)
                g_bus_nm = safe_get_attr(g_bus_obj, "loc_name", "") if g_bus_obj else ""
                g_hv_bus_nm = safe_get_attr(g_hv_bus_obj, "loc_name", "") if g_hv_bus_obj else ""
                g_nom_kv = self._get_bus_nominal_kv(g_bus_obj) if g_bus_obj else nominal_voltage_kv
                self._setup_res_variables(app, [g_bus_obj, g_obj] if g_bus_obj else [g_obj], monitored_bus=g_bus_obj)
                all_gen_meta.append({
                    "gen_obj": g_obj,
                    "gen_name": g_nm,
                    "bus_obj": g_bus_obj,
                    "bus_name": g_bus_nm or g_hv_bus_nm or monitored_bus_name,
                    "nominal_kv": float(g_nom_kv),
                    "outserv": bool(g_outserv),
                })

            # Remove any stale exported CSV from previous scenario runs so failed runs never read stale waveforms
            try:
                scratch_dir_clean = os.path.join(get_data_dir(), "scratch")
                stale_csv = os.path.join(scratch_dir_clean, "last_pf_rms_export.csv")
                if os.path.exists(stale_csv):
                    os.remove(stale_csv)
            except Exception:
                pass

            def _make_rms_error_payload(err_msg: str, err_code: int = 1) -> Dict[str, Any]:
                self._restore_user_evt_folder(evt_folder)
                return {
                    "sim_success": False,
                    "sim_error": err_msg,
                    "pf_error_code": int(err_code),
                    "event_type": event_type,
                    "fault_clearing_time_ms": fault_clearing_time_ms,
                    "sim_duration_sec": sim_duration_sec,
                    "time_sec": [],
                    "frequency_hz": [],
                    "nominal_freq_hz": nominal_freq_hz,
                    "voltage_pu": [],
                    "voltage_kv": [],
                    "nominal_voltage_kv": nominal_voltage_kv,
                    "active_power_mw": [],
                    "reactive_power_mvar": [],
                    "freq_nadir_hz": 0.0,
                    "freq_max_hz": 0.0,
                    "min_voltage_pu": 0.0,
                    "min_voltage_kv": 0.0,
                    "target_element": target_element_name or event_type,
                    "pq_measured_element": target_element_name or event_type,
                    "monitored_bus_name": monitored_bus_name,
                    "is_live_pf": True,
                }

            # 3c. Execute Load Flow (ComLdf) to establish steady-state operating point
            # ComInc REQUIRES a converged load flow to calculate valid initial conditions.
            ldf = app.GetFromStudyCase("ComLdf")
            if not ldf:
                ldf = app.CreateObject("ComLdf", "Load Flow")
            err_ldf = 0
            if ldf:
                try:
                    ldf.SetAttribute("iopt_net", 0)  # AC Balanced Load Flow
                    clear_pf_output(app)
                    err_ldf = ldf.Execute()
                    if err_ldf != 0:
                        pf_err = extract_pf_output_errors(app, f"Pre-fault load flow did not converge (ComLdf code {err_ldf}).")
                        full_err = f"PowerFactory Pre-Fault Load Flow Failed (ComLdf code {err_ldf}): {pf_err}"
                        logger.error(full_err)
                        return _make_rms_error_payload(full_err, err_ldf)
                    else:
                        logger.info("ComLdf (Load Flow) converged successfully prior to dynamic initial conditions.")
                except Exception as ex:
                    logger.debug(f"ComLdf execute note: {ex}")

            # 4. ComInc (Initial Conditions) — Strictly preserve model dynamic parameters & controllers
            inc = app.GetFromStudyCase("ComInc")
            if not inc:
                inc = app.CreateObject("ComInc", "Initial Conditions")

            ret_inc = 2
            if inc:
                # In PowerFactory ComInc, iopt_sim is string "rms" and iopt_net is "sym"
                for val in ["rms", 0]:
                    try:
                        inc.SetAttribute("iopt_sim", val)
                        break
                    except Exception:
                        pass

                for val in ["sym", 0]:
                    try:
                        inc.SetAttribute("iopt_net", val)
                        break
                    except Exception:
                        pass

                # Preserve valid ComInc step sizes; initialize or fix unit-mismatched values
                # ("ms" -> ms value, "s" or unknown -> seconds value).
                _configure_cominc_step_size(inc, "dtgrd", default_ms=10.0)
                _configure_cominc_step_size(inc, "dtemt", default_ms=0.1)

                for attr, val in [("tstart", 0.0), ("iopt_show", 0)]:
                    try:
                        inc.SetAttribute(attr, val)
                    except Exception:
                        pass

                if res_obj:
                    for attr_res in ["p_resvar", "p_res", "pResult"]:
                        try:
                            inc.SetAttribute(attr_res, res_obj)
                        except Exception:
                            pass

                # Explicitly link event folder to ComInc so events fire
                if evt_folder:
                    for a_name in ["p_event", "pEvent", "p_events", "events"]:
                        try:
                            inc.SetAttribute(a_name, evt_folder)
                            break
                        except Exception:
                            pass

                try:
                    clear_pf_output(app)
                    ret_inc = inc.Execute()
                except Exception as ex:
                    logger.debug(f"ComInc execute note: {ex}")

                # In PowerFactory: code 0 or 1 = initialized, >=2 = fatal error
                if ret_inc >= 2:
                    pf_err = extract_pf_output_errors(app, f"Initial conditions calculation failed (ComInc code {ret_inc}).")
                    full_err = f"PowerFactory Initial Conditions Failed (ComInc code {ret_inc}): {pf_err}"
                    logger.error(full_err)
                    return _make_rms_error_payload(full_err, ret_inc)
                else:
                    logger.info(f"ComInc.Execute() completed with status code {ret_inc}")

            # 5. ComSim (Run Simulation)
            sim = app.GetFromStudyCase("ComSim")
            if not sim:
                sim = app.CreateObject("ComSim", "Run Simulation")

            ret_sim = 0
            if sim:
                try:
                    sim.SetAttribute("tstop", float(sim_duration_sec))
                except Exception:
                    pass

                try:
                    clear_pf_output(app)
                    ret_sim = sim.Execute()
                    if ret_sim != 0:
                        pf_err = extract_pf_output_errors(app, f"RMS time-domain simulation failed (ComSim code {ret_sim}).")
                        full_err = f"PowerFactory RMS Simulation Failed (ComSim code {ret_sim}): {pf_err}"
                        logger.error(full_err)
                        return _make_rms_error_payload(full_err, ret_sim)
                except Exception as ex:
                    logger.debug(f"ComSim execute note: {ex}")

            # 6. Extract Genuine Time-Series Results
            live_data = None
            live_data_2 = None
            if res_obj:
                t_gen_name = safe_get_attr(target_gen, "loc_name", None) if target_gen else None
                m_bus_name = safe_get_attr(monitored_bus, "loc_name", None) if monitored_bus else None
                t_elem_name = safe_get_attr(target_elem, "loc_name", None) if target_elem else None

                live_data = self._extract_via_comres(
                    app,
                    res_obj,
                    sim_duration_sec,
                    target_gen_name=t_gen_name,
                    target_bus_name=m_bus_name,
                    target_elem_name=t_elem_name,
                    nominal_freq_hz=nominal_freq_hz,
                    nominal_voltage_kv=nominal_voltage_kv,
                    bus_connected_names=bus_connected_names
                )
                if not live_data:
                    live_data = self._extract_via_elmres_direct(
                        res_obj,
                        target_gen,
                        monitored_bus,
                        target_elem,
                        nominal_freq_hz=nominal_freq_hz,
                        nominal_voltage_kv=nominal_voltage_kv,
                        bus_connected_elems=bus_connected_elems
                    )

                if monitored_bus_2 and monitored_bus_2_name:
                    t_elem_2_name = safe_get_attr(target_elem_2, "loc_name", None) if target_elem_2 else None
                    scratch_dir = os.path.join(get_data_dir(), "scratch")
                    persistent_copy_path = os.path.join(scratch_dir, "last_pf_rms_export.csv")
                    if os.path.exists(persistent_copy_path) and os.path.getsize(persistent_copy_path) > 50:
                        live_data_2 = self._parse_pf_exported_csv(
                            persistent_copy_path,
                            target_gen_name=t_gen_name,
                            target_bus_name=monitored_bus_2_name,
                            target_elem_name=t_elem_2_name,
                            nominal_freq_hz=nominal_freq_hz,
                            nominal_voltage_kv=nominal_voltage_2_kv,
                            bus_connected_names=bus_2_connected_names
                        )
                    if not live_data_2:
                        live_data_2 = self._extract_via_elmres_direct(
                            res_obj,
                            target_gen,
                            monitored_bus_2,
                            target_elem_2,
                            nominal_freq_hz=nominal_freq_hz,
                            nominal_voltage_kv=nominal_voltage_2_kv,
                            bus_connected_elems=bus_2_connected_elems
                        )

                multi_bus_series = []
                if multi_load_bus_meta:
                    scratch_dir = os.path.join(get_data_dir(), "scratch")
                    persistent_copy_path = os.path.join(scratch_dir, "last_pf_rms_export.csv")
                    has_csv = os.path.exists(persistent_copy_path) and os.path.getsize(persistent_copy_path) > 50
                    for bm in multi_load_bus_meta:
                        b_obj_i = bm["bus_obj"]
                        b_nm_i = bm["bus_name"]
                        b_kv_i = bm["nominal_kv"]
                        ld_objs_i = bm["load_objs"]
                        ld_names_i = bm["load_names"]
                        conn_elems_i = bm["conn_elems"]
                        conn_names_i = bm["conn_names"]
                        first_ld_obj_i = ld_objs_i[0] if ld_objs_i else target_elem
                        first_ld_nm_i = ld_names_i[0] if ld_names_i else t_elem_name

                        b_data_i = None
                        if has_csv:
                            b_data_i = self._parse_pf_exported_csv(
                                persistent_copy_path,
                                target_gen_name=t_gen_name,
                                target_bus_name=b_nm_i,
                                target_elem_name=first_ld_nm_i,
                                nominal_freq_hz=nominal_freq_hz,
                                nominal_voltage_kv=b_kv_i,
                                bus_connected_names=ld_names_i + conn_names_i
                            )
                        if not b_data_i:
                            b_data_i = self._extract_via_elmres_direct(
                                res_obj,
                                target_gen,
                                b_obj_i,
                                first_ld_obj_i,
                                nominal_freq_hz=nominal_freq_hz,
                                nominal_voltage_kv=b_kv_i,
                                bus_connected_elems=ld_objs_i + conn_elems_i
                            )
                        if b_data_i and len(b_data_i.get("frequency_hz", [])) > 5:
                            multi_bus_series.append({
                                "bus_name": b_nm_i,
                                "nominal_voltage_kv": float(b_data_i.get("nominal_voltage_kv", b_kv_i)),
                                "pq_measured_element": b_data_i.get("pq_measured_element") or first_ld_nm_i or b_nm_i,
                                "frequency_hz": b_data_i["frequency_hz"],
                                "voltage_pu": b_data_i["voltage_pu"],
                                "voltage_kv": b_data_i.get("voltage_kv") or [round(v * b_kv_i, 3) for v in b_data_i["voltage_pu"]],
                                "active_power_mw": b_data_i.get("active_power_mw", []),
                                "reactive_power_mvar": b_data_i.get("reactive_power_mvar", [])
                            })

                # Extract per-generator dynamic series (f(t), V(t), P(t), Q(t)) for all generators in the project
                generator_dynamics_map = {}
                if all_gen_meta:
                    scratch_dir = os.path.join(get_data_dir(), "scratch")
                    persistent_copy_path = os.path.join(scratch_dir, "last_pf_rms_export.csv")
                    has_csv = os.path.exists(persistent_copy_path) and os.path.getsize(persistent_copy_path) > 50
                    for gm in all_gen_meta:
                        g_obj_i = gm["gen_obj"]
                        g_nm_i = gm["gen_name"]
                        g_bus_obj_i = gm["bus_obj"]
                        g_bus_nm_i = gm["bus_name"]
                        g_kv_i = gm["nominal_kv"]
                        g_outserv_i = gm["outserv"]

                        g_data_i = None
                        if has_csv:
                            g_data_i = self._parse_pf_exported_csv(
                                persistent_copy_path,
                                target_gen_name=g_nm_i,
                                target_bus_name=g_bus_nm_i,
                                target_elem_name=g_nm_i,
                                nominal_freq_hz=nominal_freq_hz,
                                nominal_voltage_kv=g_kv_i,
                                bus_connected_names=[g_nm_i],
                                prefer_gen_channels=True
                            )
                        if not g_data_i:
                            g_data_i = self._extract_via_elmres_direct(
                                res_obj,
                                g_obj_i,
                                g_bus_obj_i or monitored_bus,
                                g_obj_i,
                                nominal_freq_hz=nominal_freq_hz,
                                nominal_voltage_kv=g_kv_i,
                                bus_connected_elems=[g_obj_i],
                                prefer_gen_channels=True,
                            )
                        if g_data_i and len(g_data_i.get("frequency_hz", [])) > 5:
                            generator_dynamics_map[g_nm_i] = {
                                "gen_name": g_nm_i,
                                "bus_name": g_bus_nm_i,
                                "nominal_voltage_kv": float(g_data_i.get("nominal_voltage_kv", g_kv_i)),
                                "outserv": bool(g_outserv_i),
                                "frequency_hz": g_data_i["frequency_hz"],
                                "voltage_pu": g_data_i["voltage_pu"],
                                "voltage_kv": g_data_i.get("voltage_kv") or [round(v * g_kv_i, 3) for v in g_data_i["voltage_pu"]],
                                "active_power_mw": g_data_i.get("active_power_mw", []),
                                "reactive_power_mvar": g_data_i.get("reactive_power_mvar", []),
                            }

            # Clean up isolated GIAT_Temp_Events and restore user's original IntEvt on ComInc/ComSim
            self._restore_user_evt_folder(evt_folder)

            if (
                live_data 
                and len(live_data.get("time_sec", [])) > 5
                and len(live_data.get("frequency_hz", [])) > 5
                and len(live_data.get("voltage_pu", [])) > 5
            ):
                t_vec_live = live_data["time_sec"]
                f_vec = live_data["frequency_hz"]
                v_vec = live_data["voltage_pu"]
                v_kv_vec = live_data.get("voltage_kv") or [round(v * nominal_voltage_kv, 3) for v in v_vec]
                eff_nom_freq = float(live_data.get("nominal_freq_hz", nominal_freq_hz))
                eff_nom_kv = float(live_data.get("nominal_voltage_kv", nominal_voltage_kv))
                _, _, f_nadir = find_transient_nadir(
                    t_vec_live,
                    f_vec,
                    event_type=event_type,
                    fault_clearing_time_ms=fault_clearing_time_ms
                )
                _, _, f_max = find_transient_peak(
                    t_vec_live,
                    f_vec,
                    event_type=event_type,
                    fault_clearing_time_ms=fault_clearing_time_ms
                )
                v_min = float(np.min(v_vec))
                v_min_kv = float(np.min(v_kv_vec))

                ret_payload = {
                    "sim_success": True,
                    "sim_error": "",
                    "event_type": event_type,
                    "fault_clearing_time_ms": fault_clearing_time_ms,
                    "sim_duration_sec": sim_duration_sec,
                    "time_sec": t_vec_live,
                    "frequency_hz": f_vec,
                    "nominal_freq_hz": eff_nom_freq,
                    "voltage_pu": v_vec,
                    "voltage_kv": v_kv_vec,
                    "nominal_voltage_kv": eff_nom_kv,
                    "active_power_mw": live_data.get("active_power_mw", []),
                    "reactive_power_mvar": live_data.get("reactive_power_mvar", []),
                    "freq_nadir_hz": round(f_nadir, 2),
                    "freq_max_hz": round(f_max, 2),
                    "min_voltage_pu": round(v_min, 3),
                    "min_voltage_kv": round(v_min_kv, 2),
                    "target_element": target_element_name or event_type,
                    "pq_measured_element": live_data.get("pq_measured_element") or target_element_name or event_type,
                    "monitored_bus_name": monitored_bus_name,
                    "is_live_pf": True
                }

                if generator_dynamics_map:
                    ret_payload["generator_dynamics"] = generator_dynamics_map

                if multi_bus_series:
                    valid_multi = [b for b in multi_bus_series if len(b.get("frequency_hz", [])) == len(f_vec)]
                    if valid_multi:
                        ret_payload["multi_bus_series"] = valid_multi
                        f_nadir_all = min(
                            find_transient_nadir(t_vec_live, b["frequency_hz"], event_type=event_type, fault_clearing_time_ms=fault_clearing_time_ms)[2]
                            for b in valid_multi
                        )
                        f_max_all = max(
                            find_transient_peak(t_vec_live, b["frequency_hz"], event_type=event_type, fault_clearing_time_ms=fault_clearing_time_ms)[2]
                            for b in valid_multi
                        )
                        ret_payload["freq_nadir_hz"] = round(f_nadir_all, 2)
                        ret_payload["freq_max_hz"] = round(f_max_all, 2)
                        v_min_pu_all = min(float(np.min(b["voltage_pu"])) for b in valid_multi)
                        v_min_kv_all = min(float(np.min(b["voltage_kv"])) for b in valid_multi)
                        ret_payload["min_voltage_pu"] = round(v_min_pu_all, 3)
                        ret_payload["min_voltage_kv"] = round(v_min_kv_all, 2)

                if (
                    live_data_2
                    and monitored_bus_2_name
                    and len(live_data_2.get("frequency_hz", [])) == len(f_vec)
                    and len(live_data_2.get("voltage_pu", [])) == len(v_vec)
                ):
                    f2_vec = live_data_2["frequency_hz"]
                    v2_vec = live_data_2["voltage_pu"]
                    eff_nom_kv_2 = float(live_data_2.get("nominal_voltage_kv", nominal_voltage_2_kv))
                    v2_kv_vec = live_data_2.get("voltage_kv") or [round(v * eff_nom_kv_2, 3) for v in v2_vec]
                    ret_payload["monitored_bus_2_name"] = monitored_bus_2_name
                    ret_payload["nominal_voltage_2_kv"] = eff_nom_kv_2
                    ret_payload["frequency_2_hz"] = f2_vec
                    ret_payload["voltage_2_pu"] = v2_vec
                    ret_payload["voltage_2_kv"] = v2_kv_vec
                    ret_payload["active_power_2_mw"] = live_data_2.get("active_power_mw", [])
                    ret_payload["reactive_power_2_mvar"] = live_data_2.get("reactive_power_mvar", [])
                    ret_payload["pq_measured_element_2"] = live_data_2.get("pq_measured_element") or monitored_bus_2_name
                    # Evaluate compliance against worst-case downward nadir and upward peak across both buses
                    _, _, f2_nadir = find_transient_nadir(
                        t_vec_live,
                        f2_vec,
                        event_type=event_type,
                        fault_clearing_time_ms=fault_clearing_time_ms
                    )
                    _, _, f2_max = find_transient_peak(
                        t_vec_live,
                        f2_vec,
                        event_type=event_type,
                        fault_clearing_time_ms=fault_clearing_time_ms
                    )
                    v2_min = float(np.min(v2_vec))
                    v2_min_kv = float(np.min(v2_kv_vec))
                    ret_payload["freq_nadir_hz"] = round(min(f_nadir, f2_nadir), 2)
                    ret_payload["freq_max_hz"] = round(max(f_max, f2_max), 2)
                    ret_payload["min_voltage_pu"] = round(min(v_min, v2_min), 3)
                    ret_payload["min_voltage_kv"] = round(min(v_min_kv, v2_min_kv), 2)

                logger.info(
                    f"Returning genuine PowerFactory simulation data ({len(f_vec)} points, "
                    f"f_nom={eff_nom_freq} Hz, V_nom={eff_nom_kv} kV) for '{event_type}'"
                )
                return ret_payload

            # If connected to live PowerFactory and no valid time-series data was produced, report simulation error honestly
            return _make_rms_error_payload(
                "PowerFactory RMS simulation finished without producing valid ElmRes time-series channels.",
                1,
            )
