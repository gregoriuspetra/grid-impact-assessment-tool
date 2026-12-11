# -*- coding: utf-8 -*-
import os
import sys
import logging
from typing import Dict, Any, List, Optional
from core.app_paths import get_bundle_dir

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("PFConnector")

class PowerFactoryConnector:
    """Manages connection to DIgSILENT PowerFactory with 5-point detection status tracking."""

    DEFAULT_API_PATH = r"C:\Program Files\DIgSILENT\PowerFactory 2024 SP1\Python\3.12"
    SMR_TEMPLATE_DZ_PATH = os.path.join(get_bundle_dir(), "SMR_v5.dz")
    SMR_INJECT_TAG = "GIAT_SMR_TEMPLATE"

    def __init__(self, pf_path: Optional[str] = None):
        self.pf_path = pf_path or self.DEFAULT_API_PATH
        self.app = None
        self.is_connected = False
        self.active_project_name = None
        self.custom_api_path = None
        self.last_error_message = ""
        self.peak_scen_obj = None
        self.low_scen_obj = None
        self.scenario_objs_map: Dict[str, Any] = {}
        self.user_selected_peak_scen: Optional[str] = None
        self.user_selected_low_scen: Optional[str] = None
        self.offline_injected_units: List[Dict[str, Any]] = []
        self.init_connection()

    def init_connection(self) -> bool:
        default_paths = [
            self.DEFAULT_API_PATH,
            r"C:\Program Files\DIgSILENT\PowerFactory 2024\Python\3.11",
            r"C:\Program Files\DIgSILENT\PowerFactory 2023 SP3\Python\3.11",
            r"C:\Program Files\DIgSILENT\PowerFactory 2023\Python\3.10",
            r"C:\Program Files\DIgSILENT\PowerFactory 2022\Python\3.9"
        ]
        if self.pf_path and self.pf_path not in default_paths:
            default_paths.insert(0, self.pf_path)

        for p in default_paths:
            if os.path.exists(p) and self.try_connect_at_path(p):
                return True

        self.is_connected = False
        return False

    def try_connect_at_path(self, api_folder_path: str) -> bool:
        if not api_folder_path or not os.path.exists(api_folder_path):
            self.last_error_message = f"Folder path does not exist: {api_folder_path}"
            return False

        if api_folder_path not in sys.path:
            sys.path.insert(0, api_folder_path)

        pf_root = os.path.dirname(os.path.dirname(api_folder_path))
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(api_folder_path)
                if os.path.exists(pf_root):
                    os.add_dll_directory(pf_root)
            except Exception as e:
                logger.debug(f"add_dll_directory note: {e}")

        os.environ["PATH"] = api_folder_path + ";" + pf_root + ";" + os.environ.get("PATH", "")

        try:
            import powerfactory as pf # type: ignore
            self.app = pf.GetApplication()
            if self.app is not None:
                self.is_connected = True
                self.custom_api_path = api_folder_path
                self.last_error_message = ""
                proj = self.app.GetActiveProject()
                if proj:
                    self.active_project_name = proj.GetAttribute("loc_name")
                logger.info(f"Successfully connected to PowerFactory at: {api_folder_path}")
                return True
            else:
                self.last_error_message = "pf.GetApplication() returned None. Ensure PowerFactory is open or license is active."
        except Exception as e:
            if "powerfactory" in sys.modules:
                sys.modules.pop("powerfactory", None)
            self.last_error_message = f"Connection Error: {e}"
            logger.warning(f"Error connecting at {api_folder_path}: {e}")

        return False

    def set_custom_api_path(self, folder_path: str) -> bool:
        return self.try_connect_at_path(folder_path)

    def get_installed_projects(self) -> List[str]:
        if not self.is_connected or not self.app:
            return []
        try:
            user = self.app.GetCurrentUser()
            if user:
                projects = user.GetContents("*.IntPrj", 1)
                return [p.GetAttribute("loc_name") for p in projects if p.GetAttribute("loc_name")]
        except Exception as e:
            logger.error(f"Error fetching PowerFactory projects: {e}")
        return []

    def _activate_study_case(self):
        try:
            active_case = self.app.GetActiveStudyCase()
            if not active_case:
                study_folder = self.app.GetProjectFolder("study")
                if study_folder:
                    study_cases = study_folder.GetContents("*.SetCase")
                    if study_cases:
                        study_cases[0].Activate()
        except Exception as e:
            logger.debug(f"Study case activation note: {e}")

    def activate_project_by_name(self, proj_name: str) -> bool:
        if not self.is_connected or not self.app:
            return False
        try:
            current = self.app.GetActiveProject()
            if current:
                current.Deactivate()

            err = self.app.ActivateProject(proj_name)
            if err == 0:
                self.active_project_name = proj_name
                self._activate_study_case()
                return True
        except Exception as e:
            logger.error(f"Error activating project {proj_name}: {e}")
        return False

    def load_custom_pfd(self, pfd_filepath: str) -> bool:
        if not self.is_connected or not self.app:
            return False
        try:
            norm_path = os.path.normpath(os.path.abspath(pfd_filepath))
            proj_name_from_file = os.path.splitext(os.path.basename(norm_path))[0]
            logger.info(f"Importing custom PFD archive into PowerFactory: {norm_path}")

            # 1. Deactivate any currently active project so PowerFactory allows database import
            current_active = self.app.GetActiveProject()
            prev_active_name = current_active.GetAttribute("loc_name") if current_active else None
            if current_active:
                try:
                    current_active.Deactivate()
                except Exception:
                    pass

            user = self.app.GetCurrentUser()
            if not user:
                logger.error("Could not retrieve current PowerFactory user folder (GetCurrentUser() returned None).")
                return False

            # Snapshot existing projects in the user folder before import (by full database path, NOT Python id())
            before_projects = user.GetContents("*.IntPrj") or []
            before_fullnames = {p.GetFullName() for p in before_projects if hasattr(p, "GetFullName")}

            # 2. Execute native PowerFactory ComPfdimport (.pfd archive import command)
            pfd_import = None
            err_imp = -1
            imported_objs = []
            try:
                pfd_import = user.CreateObject("ComPfdimport", "Import_PFD_Archive")
                if pfd_import:
                    # Set target folder (g_target = user)
                    try:
                        pfd_import.SetAttribute("g_target", user)
                    except Exception:
                        pfd_import.g_target = user

                    # Set .pfd archive file path (g_file)
                    try:
                        pfd_import.SetAttribute("g_file", norm_path)
                    except Exception:
                        pfd_import.g_file = norm_path

                    # Enable PowerFactory's built-in "Activate imported project" option (activatePrj = 1)
                    try:
                        pfd_import.SetAttribute("activatePrj", 1)
                    except Exception:
                        try:
                            pfd_import.activatePrj = 1
                        except Exception:
                            pass

                    err_imp = pfd_import.Execute()
                    logger.info(f"ComPfdimport.Execute() finished with status code: {err_imp}")

                    if hasattr(pfd_import, "GetImportedObjects"):
                        try:
                            imported_objs = pfd_import.GetImportedObjects() or []
                        except Exception:
                            imported_objs = []
                else:
                    logger.error("Failed to create ComPfdimport object in PowerFactory user folder.")
            except Exception as ex:
                logger.warning(f"ComPfdimport execution warning: {ex}")
            finally:
                if pfd_import:
                    try:
                        pfd_import.Delete()
                    except Exception:
                        pass

            # 3. Check if PowerFactory automatically activated the imported .pfd project (via activatePrj = 1)
            active_after = self.app.GetActiveProject()
            if active_after:
                self.active_project_name = active_after.GetAttribute("loc_name") or proj_name_from_file
                self._activate_study_case()
                logger.info(f"PowerFactory auto-activated imported PFD project: '{self.active_project_name}'")
                return True

            # 4. Next, check objects returned directly by ComPfdimport.GetImportedObjects()
            newly_imported_proj = None
            for obj in imported_objs:
                try:
                    if obj.GetClassName() == "IntPrj":
                        newly_imported_proj = obj
                        break
                except Exception:
                    pass

            # 5. Fallback: Check for any newly created IntPrj in user folder by full database path (GetFullName)
            if not newly_imported_proj and err_imp == 0:
                after_projects = user.GetContents("*.IntPrj") or []
                for p in after_projects:
                    if hasattr(p, "GetFullName") and p.GetFullName() not in before_fullnames:
                        newly_imported_proj = p
                        break

            # Activate the newly imported project directly
            if newly_imported_proj:
                actual_proj_name = newly_imported_proj.GetAttribute("loc_name") or proj_name_from_file
                err_act = newly_imported_proj.Activate()
                if err_act == 0:
                    self.active_project_name = actual_proj_name
                    self._activate_study_case()
                    logger.info(f"Successfully activated imported PFD project: '{actual_proj_name}'")
                    return True
                elif self.activate_project_by_name(actual_proj_name):
                    return True

            logger.error(f"PFD import failed (ComPfdimport status={err_imp}) for file: {norm_path}")
            # Restore previously active project if import failed so PowerFactory isn't left with no project active
            if prev_active_name:
                self.activate_project_by_name(prev_active_name)
        except Exception as e:
            logger.error(f"Error loading custom .pfd: {e}")
        return False

    def auto_detect_5_targets(self) -> Dict[str, Any]:
        """
        Executes explicit 5-point auto-detection and returns detection status flags:
        1. SMR Generator (name contains 'smr' or 'pltn')
        2. Largest non-SMR generator (max MW pgini/sgn)
        3. Biggest load substation (max MW plini)
        4. Critical transmission line interconnecting SMR
        5. Peak and Low Load operation scenarios ('Peak Load'/'WBP' vs 'Low Load'/'LWBP')
        """
        if not self.is_connected or not self.app:
            return {
                "smr_gen": "SMR Thorcon Unit 1",
                "smr_detected": True,
                "smr_msg": "Detected 'SMR Thorcon Unit 1' (Keyword 'SMR' Match)",
                
                "pcc_bus": "Air Anyir",
                "pcc_detected": True,
                "pcc_msg": "Detected 'Air Anyir' (150kV SMR Interconnection Substation Busbar)",

                "largest_non_smr_gen": "PLTG MPP Air Anyir 1",
                "non_smr_detected": True,
                "non_smr_msg": "Detected 'PLTG MPP Air Anyir 1' (Max MW: 45.0 MW)",

                "biggest_load": "Pangkalpinang",
                "load_detected": True,
                "load_msg": "Detected Load-Only Substation 'Pangkalpinang' (Total Load: 52.1 MW | 2 Feeders)",

                "critical_line": "Pangkalpinang-Air Anyir",
                "line_detected": True,
                "line_msg": "Detected 'Pangkalpinang-Air Anyir' (SMR Terminal Line)",

                "peak_scenario": "Peak Load (WBP)",
                "low_scenario": "Low Load (LWBP)",
                "scenarios_detected": True,
                "scen_msg": "Detected Native Operation Scenarios: 'Peak Load (WBP)' & 'Low Load (LWBP)'"
            }

        self._activate_study_case()

        all_gens = self.app.GetCalcRelevantObjects("*.ElmSym") or []
        all_loads = self.app.GetCalcRelevantObjects("*.ElmLod") or []
        all_lines = self.app.GetCalcRelevantObjects("*.ElmLne") or []

        # 1. Detect ALL SMR Generators ('smr', 'pltn', 'reaktor', 'thorcon', or GIAT template tag)
        smr_objs = []
        smr_names = []
        smr_total_mw = 0.0
        for g in all_gens:
            name = g.GetAttribute("loc_name") or ""
            name_lower = name.lower()
            is_tagged = False
            try:
                desc_val = g.GetAttribute("desc") if g.HasAttribute("desc") else []
                if isinstance(desc_val, (list, tuple)):
                    is_tagged = any(self.SMR_INJECT_TAG in str(x) for x in desc_val)
                elif desc_val:
                    is_tagged = self.SMR_INJECT_TAG in str(desc_val)
            except Exception:
                pass
            if is_tagged or any(kw in name_lower for kw in ("smr", "pltn", "reaktor", "thorcon")):
                if name and name not in smr_names:
                    smr_names.append(name)
                    smr_objs.append(g)
                    smr_total_mw += self._get_gen_mw(g, 45.0)

        smr_found = len(smr_names) > 0
        smr_name = " | ".join(smr_names) if smr_names else ""
        smr_obj = smr_objs[0] if smr_objs else None
        if not smr_name and all_gens:
            smr_name = all_gens[-1].GetAttribute("loc_name") or ""
            smr_names = [smr_name] if smr_name else []
            smr_obj = all_gens[-1]
            smr_objs = [smr_obj]

        smr_name_set = {n.strip().lower() for n in smr_names if n}

        # 2. Detect Largest Non-SMR Generator (excluding ALL detected SMR units)
        largest_non_smr = ""
        non_smr_found = False
        max_gen_mw = -1.0
        for g in all_gens:
            name = g.GetAttribute("loc_name") or ""
            if name.strip().lower() in smr_name_set:
                continue
            mw = self._get_gen_mw(g, 0.0)
            if mw > max_gen_mw:
                max_gen_mw = mw
                largest_non_smr = name
                non_smr_found = True

        # 3. Detect Biggest Load-Only Substation (Aggregating all loads per Substation HV Bus)
        biggest_load = ""
        load_found = False
        max_load_mw = -1.0
        load_count_best = 1
        is_load_only_best = True
        load_subs = self.get_load_substations()
        if load_subs:
            best_sub = load_subs[0]
            biggest_load = best_sub["bus_name"]
            max_load_mw = float(best_sub["total_mw"])
            load_count_best = int(best_sub["load_count"])
            is_load_only_best = bool(best_sub["is_load_only"])
            load_found = True
        else:
            for ld in all_loads:
                name = ld.GetAttribute("loc_name") or ""
                try:
                    mw = float(ld.GetAttribute("plini") or 0.0)
                except Exception:
                    mw = 0.0
                if mw > max_load_mw:
                    max_load_mw = mw
                    biggest_load = name
                    load_found = True

        all_buses_objs = self.app.GetCalcRelevantObjects("*.ElmTerm") or []
        hv_bus_objs = [
            b for b in all_buses_objs
            if float(b.GetAttribute("uknom") or 0.0) > 100.0 and b.GetAttribute("loc_name")
        ]
        has_hv_grid_buses = len(hv_bus_objs) > 0

        def _is_valid_pcc_term(t_obj) -> bool:
            if not t_obj:
                return False
            if not has_hv_grid_buses:
                return True
            try:
                return float(t_obj.GetAttribute("uknom") or 0.0) > 100.0
            except Exception:
                return False

        # 4. Detect Critical Transmission Line & PCC Substation Busbar connected to SMR(s)
        critical_line = ""
        line_found = False
        pcc_bus = ""
        pcc_found = False
        if smr_objs:
            try:
                smr_terms = set()
                for s_obj in smr_objs:
                    b1 = s_obj.GetAttribute("bus1")
                    if b1:
                        ct = b1.GetAttribute("cterm") if hasattr(b1, "GetAttribute") and b1.HasAttribute("cterm") and b1.GetAttribute("cterm") else b1
                        if ct:
                            smr_terms.add(ct)
                    try:
                        for i in (0, 1):
                            t = s_obj.GetTerminal(i)
                            if t:
                                smr_terms.add(t)
                    except Exception:
                        pass

                # Traverse Step-Up Transformers (ElmTr2) to find the High-Voltage (>100 kV) Substation Busbar
                hv_terms = set(smr_terms)
                all_trafos = self.app.GetCalcRelevantObjects("*.ElmTr2") or []
                for tr in all_trafos:
                    tr_terms = []
                    for attr_t in ("bushv", "buslv", "bus1", "bus2"):
                        try:
                            tb = tr.GetAttribute(attr_t) if tr.HasAttribute(attr_t) else None
                            if tb:
                                ct = tb.GetAttribute("cterm") if hasattr(tb, "GetAttribute") and tb.HasAttribute("cterm") and tb.GetAttribute("cterm") else tb
                                if ct and ct not in tr_terms:
                                    tr_terms.append(ct)
                        except Exception:
                            pass
                    if any(t in smr_terms for t in tr_terms):
                        for t in tr_terms:
                            hv_terms.add(t)
                            if t not in smr_terms and not pcc_bus and _is_valid_pcc_term(t):
                                pcc_bus = t.GetAttribute("loc_name") or ""
                                if pcc_bus:
                                    pcc_found = True

                # Direct fallback to SMR generator terminal if valid PCC (>100 kV when HV buses exist)
                if not pcc_bus and smr_terms:
                    for t in smr_terms:
                        if t and _is_valid_pcc_term(t):
                            pcc_bus = t.GetAttribute("loc_name") or ""
                            if pcc_bus:
                                pcc_found = True
                                break

                # 1. Topological Match: Find line connected to SMR LV terminal or HV substation busbar
                for l in all_lines:
                    l_b1 = l.GetAttribute("bus1")
                    l_b2 = l.GetAttribute("bus2")
                    l_ct1 = l_b1.GetAttribute("cterm") if l_b1 and hasattr(l_b1, "GetAttribute") else l_b1
                    l_ct2 = l_b2.GetAttribute("cterm") if l_b2 and hasattr(l_b2, "GetAttribute") else l_b2
                    if l_ct1 in hv_terms or l_ct2 in hv_terms:
                        critical_line = l.GetAttribute("loc_name") or ""
                        line_found = True
                        if not pcc_bus:
                            target_term = l_ct1 if l_ct1 in hv_terms else l_ct2
                            if target_term and _is_valid_pcc_term(target_term):
                                pcc_bus = target_term.GetAttribute("loc_name") or ""
                                pcc_found = True
                        break

                # 2. Keyword Match: If topology is isolated, match by SMR / Substation location name
                if not line_found and smr_names:
                    first_smr_nm = smr_names[0]
                    smr_words = [w for w in first_smr_nm.replace("-", " ").split() if len(w) > 2 and w.lower() not in ("smr", "unit", "gen", "generator", "pltn", "reaktor", "1", "2", "3")]
                    if not smr_words:
                        for t in hv_terms:
                            t_name = t.GetAttribute("loc_name") or ""
                            smr_words.extend([w for w in t_name.replace("-", " ").split() if len(w) > 2 and w.lower() not in ("bus", "terminal", "150kv", "20kv", "kv", "1", "2")])

                    for l in all_lines:
                        l_name = l.GetAttribute("loc_name") or ""
                        l_lower = l_name.lower()
                        for w in smr_words:
                            if w.lower() in l_lower:
                                critical_line = l_name
                                line_found = True
                                break
                        if line_found:
                            break
            except Exception as e:
                logger.warning(f"Error detecting SMR interconnection line: {e}")

        if not critical_line and all_lines:
            critical_line = all_lines[0].GetAttribute("loc_name") or ""

        if not pcc_bus:
            all_buses = self.app.GetCalcRelevantObjects("*.ElmTerm") or []
            hv_buses = [
                b for b in all_buses
                if float(b.GetAttribute("uknom") or 0.0) > 100.0 and b.GetAttribute("loc_name")
            ]
            if hv_buses:
                pcc_bus = hv_buses[0].GetAttribute("loc_name") or ""
            elif all_buses:
                pcc_bus = all_buses[0].GetAttribute("loc_name") or ""

        # 5. Detect Operation Scenarios ('Peak Load'/'WBP' vs 'Low Load'/'LWBP')
        self.peak_scen_obj = None
        self.low_scen_obj = None
        peak_scen = ""
        low_scen = ""
        peak_found = False
        low_found = False
        try:
            candidates = self._collect_operation_scenarios()

            for s in candidates:
                try:
                    s_name = s.GetAttribute("loc_name") or str(getattr(s, "loc_name", "")) or ""
                except Exception:
                    s_name = ""

                if not s_name:
                    continue

                s_lower = s_name.lower()
                s_clean = s_lower.replace("flow", "")
                s_words = set(s_clean.replace("-", " ").replace("_", " ").replace("(", " ").replace(")", " ").split())

                # Clean keyword classification
                is_low_kw = "lwbp" in s_clean or "low" in s_words or "luar beban" in s_clean or "off-peak" in s_clean or "minimum" in s_words or "min" in s_words
                is_peak_kw = ("wbp" in s_clean and "lwbp" not in s_clean) or "peak" in s_words or "puncak" in s_words or "max" in s_words or "maximum" in s_words

                if is_low_kw and not is_peak_kw:
                    if not low_found or "lwbp" in s_lower:
                        low_scen = s_name
                        self.low_scen_obj = s
                        low_found = True
                elif is_peak_kw and not is_low_kw:
                    if not peak_found or ("wbp" in s_lower and "lwbp" not in s_lower):
                        peak_scen = s_name
                        self.peak_scen_obj = s
                        peak_found = True
                elif is_low_kw and is_peak_kw:
                    if "lwbp" in s_lower or "off-peak" in s_lower:
                        if not low_found:
                            low_scen = s_name
                            self.low_scen_obj = s
                            low_found = True
                    elif "wbp" in s_lower or "beban puncak" in s_lower:
                        if not peak_found:
                            peak_scen = s_name
                            self.peak_scen_obj = s
                            peak_found = True
        except Exception as e:
            logger.warning(f"Failed to auto-detect operation scenarios: {e}")

        scen_found = peak_found or low_found
        if not peak_scen:
            peak_scen = "Peak Load (WBP)"
        if not low_scen:
            low_scen = "Low Load (LWBP)"

        # Re-apply any explicit user manual overrides if already set
        if self.user_selected_peak_scen is not None or self.user_selected_low_scen is not None:
            self.set_selected_scenarios(self.user_selected_peak_scen, self.user_selected_low_scen)

        if len(smr_names) > 1 and smr_found:
            smr_msg_text = f"Detected {len(smr_names)} SMR Units: {', '.join(smr_names)} ({smr_total_mw:.1f} MW Total)"
        elif smr_found:
            smr_msg_text = f"Detected SMR Unit '{smr_names[0]}' ({smr_total_mw:.1f} MW)"
        else:
            smr_msg_text = "Not Detected (Selected default/manual fallback)"

        return {
            "smr_gen": smr_name or "SMR Generator",
            "smr_gens": smr_names if smr_found else ([smr_name] if smr_name else []),
            "smr_detected": smr_found,
            "smr_msg": smr_msg_text,

            "pcc_bus": pcc_bus or "Air Anyir",
            "pcc_detected": pcc_found,
            "pcc_msg": f"Detected PCC Substation Busbar '{pcc_bus}' (SMR Interconnection)" if pcc_found else "Not Detected (Selected default/manual fallback)",

            "largest_non_smr_gen": largest_non_smr or "Largest Generator",
            "non_smr_detected": non_smr_found,
            "non_smr_msg": f"Detected Max Gen '{largest_non_smr}' ({max_gen_mw:.1f} MW)" if non_smr_found else "Not Detected",

            "biggest_load": biggest_load or "Biggest Load",
            "load_detected": load_found,
            "load_msg": (
                f"Detected Max {'Load-Only Substation' if is_load_only_best else 'Substation (Loads Only)'} "
                f"'{biggest_load}' ({max_load_mw:.1f} MW | {load_count_best} Load{'s' if load_count_best > 1 else ''})"
                if load_found else "Not Detected"
            ),

            "critical_line": critical_line or "Critical Line",
            "line_detected": line_found,
            "line_msg": f"Detected SMR Interconnection Line '{critical_line}'" if line_found else "Not Detected",

            "peak_scenario": peak_scen,
            "low_scenario": low_scen,
            "scenarios_detected": scen_found,
            "scen_msg": f"Detected Scenarios: '{peak_scen}' & '{low_scen}'" if scen_found else "Not Detected (Using Percentage Scaling Fallback 100% Peak / 60% Low)"
        }

    def get_load_substations(self) -> List[Dict[str, Any]]:
        """
        Groups all in-service ElmLod elements by their Substation HV Busbar (ElmTerm),
        traversing any step-down transformers (ElmTr2/ElmTr3) from LV/MV load buses to HV buses.
        Flags whether each substation is a Pure Load-Only Substation (no generators connected)
        or a Mixed Substation (has generators, where only loads will be tripped).
        Returns list sorted with Load-Only Substations first by descending Total MW.
        """
        if not self.is_connected or not self.app:
            return [
                {
                    "bus_name": "Pangkalpinang",
                    "uknom_kv": 150.0,
                    "total_mw": 52.1,
                    "load_count": 2,
                    "load_names": ["Pangkalpinang Load 1", "Pangkalpinang Load 2"],
                    "is_load_only": True,
                    "label": "Pangkalpinang (52.1 MW | 2 Loads) [Load-Only]"
                },
                {
                    "bus_name": "Sungailiat",
                    "uknom_kv": 150.0,
                    "total_mw": 38.4,
                    "load_count": 1,
                    "load_names": ["Sungailiat Load"],
                    "is_load_only": True,
                    "label": "Sungailiat (38.4 MW | 1 Load) [Load-Only]"
                },
                {
                    "bus_name": "Koba",
                    "uknom_kv": 150.0,
                    "total_mw": 29.5,
                    "load_count": 1,
                    "load_names": ["Koba Load"],
                    "is_load_only": True,
                    "label": "Koba (29.5 MW | 1 Load) [Load-Only]"
                },
                {
                    "bus_name": "Muntok",
                    "uknom_kv": 150.0,
                    "total_mw": 24.0,
                    "load_count": 1,
                    "load_names": ["Muntok Load"],
                    "is_load_only": True,
                    "label": "Muntok (24.0 MW | 1 Load) [Load-Only]"
                },
                {
                    "bus_name": "Air Anyir",
                    "uknom_kv": 150.0,
                    "total_mw": 18.5,
                    "load_count": 1,
                    "load_names": ["Air Anyir Aux Load"],
                    "is_load_only": False,
                    "label": "Air Anyir (18.5 MW | 1 Load) [Mixed: Has Gen]"
                },
            ]

        try:
            all_loads = self.app.GetCalcRelevantObjects("*.ElmLod") or []
            all_gens = (self.app.GetCalcRelevantObjects("*.ElmSym") or []) + (self.app.GetCalcRelevantObjects("*.ElmGenstat") or [])
            all_trafos = (self.app.GetCalcRelevantObjects("*.ElmTr2") or []) + (self.app.GetCalcRelevantObjects("*.ElmTr3") or [])

            def _get_direct_bus(elem):
                if not elem:
                    return None
                for attr in ("bus1", "bushv", "buslv"):
                    try:
                        b = elem.GetAttribute(attr)
                        if b:
                            ct = b.GetAttribute("cterm") if hasattr(b, "GetAttribute") and b.HasAttribute("cterm") else getattr(b, "cterm", None)
                            if ct:
                                return ct
                            if hasattr(b, "GetClassName") and "ElmTerm" in b.GetClassName():
                                return b
                    except Exception:
                        pass
                try:
                    t = elem.GetTerminal(0)
                    if t:
                        return t
                except Exception:
                    pass
                return None

            def _get_trafo_buses(tr):
                buses_tr = []
                for attr in ("bushv", "buslv", "bus1", "bus2", "bus3"):
                    try:
                        b = tr.GetAttribute(attr) if hasattr(tr, "HasAttribute") and tr.HasAttribute(attr) else getattr(tr, attr, None)
                        if b:
                            ct = b.GetAttribute("cterm") if hasattr(b, "HasAttribute") and b.HasAttribute("cterm") else getattr(b, "cterm", b)
                            if ct and hasattr(ct, "GetClassName") and "ElmTerm" in ct.GetClassName():
                                if ct not in buses_tr:
                                    buses_tr.append(ct)
                    except Exception:
                        pass
                return buses_tr

            # Pre-map each terminal bus to any higher-voltage bus connected via a transformer
            trafo_adj = {}
            for tr in all_trafos:
                try:
                    if int(tr.GetAttribute("outserv") or 0) == 1:
                        continue
                except Exception:
                    pass
                tb_list = _get_trafo_buses(tr)
                if len(tb_list) >= 2:
                    for b_a in tb_list:
                        nm_a = b_a.GetAttribute("loc_name") or ""
                        if not nm_a:
                            continue
                        trafo_adj.setdefault(nm_a, []).extend([b_b for b_b in tb_list if b_b != b_a])

            def _resolve_hv_substation_bus(elem):
                local_bus = _get_direct_bus(elem)
                if not local_bus:
                    return None, None
                local_name = local_bus.GetAttribute("loc_name") or ""
                try:
                    v_local = float(local_bus.GetAttribute("uknom") or 0.0)
                except Exception:
                    v_local = 0.0

                # If local_bus is an LV/MV bus (< 70 kV) or connects to a higher-voltage bus through a transformer, step up
                best_bus = local_bus
                best_v = v_local
                for nb in trafo_adj.get(local_name, []):
                    try:
                        v_nb = float(nb.GetAttribute("uknom") or 0.0)
                    except Exception:
                        v_nb = 0.0
                    if v_nb > best_v and (v_local < 70.0 or best_v < 70.0):
                        best_bus = nb
                        best_v = v_nb
                return best_bus, local_bus

            sub_map: Dict[str, Dict[str, Any]] = {}

            for ld in all_loads:
                try:
                    if int(ld.GetAttribute("outserv") or 0) == 1:
                        continue
                except Exception:
                    pass
                ld_name = ld.GetAttribute("loc_name") or ""
                if not ld_name:
                    continue
                hv_bus, _ = _resolve_hv_substation_bus(ld)
                if not hv_bus:
                    continue
                b_name = hv_bus.GetAttribute("loc_name") or ""
                if not b_name:
                    continue
                try:
                    uknom = float(hv_bus.GetAttribute("uknom") or 0.0)
                except Exception:
                    uknom = 0.0
                try:
                    mw = float(ld.GetAttribute("m:P:bus1") or ld.GetAttribute("plini") or 0.0)
                except Exception:
                    try:
                        mw = float(ld.GetAttribute("plini") or 0.0)
                    except Exception:
                        mw = 0.0

                entry = sub_map.setdefault(b_name, {
                    "bus_name": b_name,
                    "uknom_kv": uknom,
                    "total_mw": 0.0,
                    "load_names": [],
                    "gen_names": [],
                })
                entry["total_mw"] += abs(mw)
                entry["load_names"].append(ld_name)

            # Check which substations also have generators connected (directly or via GSU transformer)
            for g in all_gens:
                try:
                    if int(g.GetAttribute("outserv") or 0) == 1:
                        continue
                except Exception:
                    pass
                g_name = g.GetAttribute("loc_name") or ""
                hv_bus, local_bus = _resolve_hv_substation_bus(g)
                for b_cand in (hv_bus, local_bus):
                    if b_cand:
                        b_nm = b_cand.GetAttribute("loc_name") or ""
                        if b_nm in sub_map and g_name not in sub_map[b_nm]["gen_names"]:
                            sub_map[b_nm]["gen_names"].append(g_name)
                        # Also check if local_bus of generator connects via GSU trafo to a load bus in sub_map
                        for nb in trafo_adj.get(b_nm, []):
                            nb_nm = nb.GetAttribute("loc_name") or ""
                            if nb_nm in sub_map and g_name not in sub_map[nb_nm]["gen_names"]:
                                sub_map[nb_nm]["gen_names"].append(g_name)

            result_list = []
            for b_name, info in sub_map.items():
                l_count = len(info["load_names"])
                if l_count == 0:
                    continue
                tot_mw = round(float(info["total_mw"]), 2)
                is_load_only = len(info["gen_names"]) == 0
                tag = "[Load-Only]" if is_load_only else "[Mixed: Has Gen]"
                lbl = f"{b_name} ({tot_mw:.1f} MW | {l_count} Load{'s' if l_count > 1 else ''}) {tag}"
                result_list.append({
                    "bus_name": b_name,
                    "uknom_kv": info["uknom_kv"],
                    "total_mw": tot_mw,
                    "load_count": l_count,
                    "load_names": info["load_names"],
                    "is_load_only": is_load_only,
                    "label": lbl
                })

            # Sort: Load-Only substations first (True > False), then by Total MW descending
            result_list.sort(key=lambda x: (1 if x["is_load_only"] else 0, x["total_mw"]), reverse=True)
            return result_list
        except Exception as e:
            logger.warning(f"Error building load substations list: {e}")
            return []

    def _collect_operation_scenarios(self) -> List[Any]:
        """Collects all Operation Scenarios / Schemes from the active PowerFactory project."""
        candidates = []
        self.scenario_objs_map = {}
        if not self.is_connected or not self.app:
            return candidates

        try:
            seen_ptrs = set()
            proj = self.app.GetActiveProject()

            scen_folder = self.app.GetProjectFolder("scen")
            if scen_folder:
                objs = scen_folder.GetContents("*.IntScenario", 1)
                if objs:
                    for o in objs:
                        ptr = getattr(o, "_ptr", id(o))
                        if ptr not in seen_ptrs:
                            seen_ptrs.add(ptr)
                            candidates.append(o)

            if proj and not candidates:
                objs = proj.GetContents("*.IntScenario", 1)
                if objs:
                    for o in objs:
                        ptr = getattr(o, "_ptr", id(o))
                        if ptr not in seen_ptrs:
                            seen_ptrs.add(ptr)
                            candidates.append(o)

            for s in candidates:
                try:
                    s_name = s.GetAttribute("loc_name") or str(getattr(s, "loc_name", "")) or ""
                except Exception:
                    s_name = ""
                if s_name and s_name not in self.scenario_objs_map:
                    self.scenario_objs_map[s_name] = s
        except Exception as e:
            logger.warning(f"Error collecting operation scenarios: {e}")

        return candidates

    def set_selected_scenarios(self, peak_name: Optional[str], low_name: Optional[str]):
        """Manually sets the Peak Load and Low Load Operation Scenario objects from user dropdown selection."""
        self.user_selected_peak_scen = peak_name
        self.user_selected_low_scen = low_name
        if not self.scenario_objs_map and self.is_connected and self.app:
            self._collect_operation_scenarios()

        def _resolve_scen_obj(name: Optional[str]):
            if not name or name.startswith("[None"):
                return None
            if name in self.scenario_objs_map:
                return self.scenario_objs_map[name]
            name_lower = name.strip().lower()
            for k, obj in self.scenario_objs_map.items():
                if k.strip().lower() == name_lower:
                    return obj
            return None

        if peak_name is not None:
            self.peak_scen_obj = _resolve_scen_obj(peak_name)
        if low_name is not None:
            self.low_scen_obj = _resolve_scen_obj(low_name)

    def get_grid_elements(self) -> Dict[str, Any]:
        """Returns ALL grid elements for Scenario Setup dropdown mapping."""
        if not self.is_connected or not self.app:
            offline_buses = ["Pangkalpinang", "Sungailiat", "Air Anyir", "Kelapa", "Muntok", "Koba", "Toboali"]
            return {
                "project_name": "Bangka_150kV_SMR_Integration.pfd (Default Template)",
                "buses": offline_buses,
                "hv_buses": offline_buses,
                "all_buses": offline_buses,
                "lines": ["Muntok-Kelapa", "Kelapa-Pangkalpinang", "Pangkalpinang-Air Anyir", "Air Anyir-Sungailiat", "Pangkalpinang-Koba", "Koba-Toboali"],
                "generators": ["PLTD Merawang", "PLTD Air Anyir 1", "PLTD Air Anyir 2", "PLTG MPP Air Anyir 1", "SMR Thorcon Unit 1"],
                "loads_list": ["Pangkalpinang Load", "Sungailiat Load", "Koba Load"],
                "load_substations": self.get_load_substations(),
                "scenarios": ["Peak Load (WBP)", "Low Load (LWBP)"],
                "total_load_mw": 225.05,
                "is_custom_pfd": False
            }

        try:
            proj = self.app.GetActiveProject()
            if proj:
                self.active_project_name = proj.GetAttribute("loc_name")
        except Exception:
            proj = None

        self._activate_study_case()

        all_buses = self.app.GetCalcRelevantObjects("*.ElmTerm") or []
        all_lines = self.app.GetCalcRelevantObjects("*.ElmLne") or []
        all_gens = self.app.GetCalcRelevantObjects("*.ElmSym") or []
        all_loads = self.app.GetCalcRelevantObjects("*.ElmLod") or []
        self._collect_operation_scenarios()

        all_bus_names = [b.GetAttribute("loc_name") for b in all_buses if b.GetAttribute("loc_name")]
        hv_buses = [
            b.GetAttribute("loc_name")
            for b in all_buses
            if b.GetAttribute("loc_name") and float(b.GetAttribute("uknom") or 0.0) > 100.0
        ]
        buses = hv_buses if hv_buses else all_bus_names
        lines = [l.GetAttribute("loc_name") for l in all_lines if l.GetAttribute("loc_name")]
        generators = [g.GetAttribute("loc_name") for g in all_gens if g.GetAttribute("loc_name")]
        loads = [ld.GetAttribute("loc_name") for ld in all_loads if ld.GetAttribute("loc_name")]
        load_substations = self.get_load_substations()
        scenarios = list(self.scenario_objs_map.keys())

        total_mw = 0.0
        for ld in all_loads:
            try:
                if int(ld.GetAttribute("outserv") or 0) == 1:
                    continue
                p_calc = ld.GetAttribute("m:P:bus1") if ld.HasAttribute("m:P:bus1") else None
                mw = float(p_calc) if p_calc is not None and float(p_calc) != 0.0 else float(ld.GetAttribute("plini") or 0.0)
                total_mw += abs(mw)
            except Exception:
                pass

        return {
            "project_name": self.active_project_name or "Active PowerFactory Project",
            "buses": buses,
            "hv_buses": hv_buses,
            "all_buses": all_bus_names,
            "lines": lines,
            "generators": generators,
            "loads_list": loads,
            "load_substations": load_substations,
            "scenarios": scenarios,
            "total_load_mw": round(total_mw, 2) if total_mw > 0 else 0.0,
            "is_custom_pfd": True
        }

    def get_hv_grid_elements(self, min_voltage_kv: float = 0.0) -> Dict[str, Any]:
        """Returns ALL Transmission Grid elements from the active PowerFactory project without truncation."""
        all_elements = self.get_grid_elements()
        if not self.is_connected or not self.app:
            return all_elements

        all_buses = self.app.GetCalcRelevantObjects("*.ElmTerm") or []
        hv_buses = []
        for b in all_buses:
            name = b.GetAttribute("loc_name")
            if not name:
                continue
            try:
                uknom = float(b.GetAttribute("uknom") or 0.0)
                if uknom >= min_voltage_kv or uknom == 0.0:
                    hv_buses.append(f"{name} ({uknom:.0f}kV)" if uknom > 0 else name)
            except Exception:
                hv_buses.append(name)

        if not hv_buses:
            hv_buses = all_elements.get("buses", [])

        return {
            "project_name": all_elements.get("project_name", ""),
            "buses": hv_buses,
            "lines": all_elements.get("lines", []),
            "generators": all_elements.get("generators", []),
            "loads_list": all_elements.get("loads_list", []),
            "total_load_mw": all_elements.get("total_load_mw", 0.0)
        }

    def get_summary(self) -> Dict[str, Any]:
        grid_info = self.get_grid_elements()
        if self.is_connected:
            grid_info["status"] = f"Connected to PowerFactory ({grid_info['project_name']})"
        else:
            grid_info["status"] = "PowerFactory Disconnected"
        return grid_info

    # ------------------------------------------------------------------
    # Built-in SMR Template (.dz) Multi-Unit Injection & Management
    # ------------------------------------------------------------------

    @staticmethod
    def _get_gen_mw(g: Any, default_mw: float = 0.0) -> float:
        ngnum = 1
        try:
            if hasattr(g, "HasAttribute") and g.HasAttribute("ngnum"):
                ngnum = max(1, int(g.GetAttribute("ngnum") or 1))
        except Exception:
            ngnum = 1
        try:
            if hasattr(g, "HasAttribute") and g.HasAttribute("pgini"):
                val = float(g.GetAttribute("pgini") or 0.0)
                if val > 0.0:
                    return val * ngnum
        except Exception:
            pass
        try:
            t = g.GetAttribute("typ_id") if hasattr(g, "HasAttribute") and g.HasAttribute("typ_id") else None
            if t and hasattr(t, "HasAttribute") and t.HasAttribute("sgn"):
                sgn = float(t.GetAttribute("sgn") or 0.0)
                cosn = float(t.GetAttribute("cosn") or 0.85) if t.HasAttribute("cosn") else 0.85
                if sgn > 0.0:
                    return sgn * cosn * ngnum
        except Exception:
            pass
        return PowerFactoryConnector._get_gen_sgn(g, default_mw)

    @staticmethod
    def _get_gen_sgn(g: Any, default_mva: float = 52.94) -> float:
        ngnum = 1
        try:
            if hasattr(g, "HasAttribute") and g.HasAttribute("ngnum"):
                ngnum = max(1, int(g.GetAttribute("ngnum") or 1))
        except Exception:
            ngnum = 1
        try:
            if hasattr(g, "HasAttribute") and g.HasAttribute("sgn"):
                val = float(g.GetAttribute("sgn") or 0.0)
                if val > 0.0:
                    return val * ngnum
        except Exception:
            pass
        try:
            t = g.GetAttribute("typ_id") if hasattr(g, "HasAttribute") and g.HasAttribute("typ_id") else None
            if t and hasattr(t, "HasAttribute") and t.HasAttribute("sgn"):
                val = float(t.GetAttribute("sgn") or 0.0)
                if val > 0.0:
                    return val * ngnum
        except Exception:
            pass
        return default_mva

    @staticmethod
    def _has_giat_tag(obj: Any, tag: str) -> bool:
        try:
            if not obj or not hasattr(obj, "HasAttribute") or not obj.HasAttribute("desc"):
                return False
            d = obj.GetAttribute("desc")
            if isinstance(d, (list, tuple)):
                return any(tag in str(x) for x in d)
            if d:
                return tag in str(d)
        except Exception:
            pass
        return False

    @staticmethod
    def _tag_giat_object(obj: Any, tag_lines: List[str]):
        try:
            if obj and hasattr(obj, "SetAttribute"):
                obj.SetAttribute("desc", list(tag_lines))
        except Exception:
            pass

    def get_hv_busbars(self, min_kv: float = 0.0) -> List[Dict[str, Any]]:
        """
        Returns available substation HV busbars (ElmTerm) for POI connection,
        excluding GIAT-injected internal SMR LV terminals and IntTemplate objects.
        Sorted with 150 kV HV busbars first, then descending nominal voltage.
        """
        if not self.is_connected or not self.app:
            return [
                {"name": "Air Anyir", "uknom_kv": 150.0, "label": "Air Anyir (150 kV)"},
                {"name": "Pangkalpinang", "uknom_kv": 150.0, "label": "Pangkalpinang (150 kV)"},
                {"name": "Sungailiat", "uknom_kv": 150.0, "label": "Sungailiat (150 kV)"},
                {"name": "Kelapa", "uknom_kv": 150.0, "label": "Kelapa (150 kV)"},
                {"name": "Muntok", "uknom_kv": 150.0, "label": "Muntok (150 kV)"},
                {"name": "Koba", "uknom_kv": 150.0, "label": "Koba (150 kV)"},
                {"name": "Toboali", "uknom_kv": 150.0, "label": "Toboali (150 kV)"},
            ]

        self._activate_study_case()
        terms = self.app.GetCalcRelevantObjects("*.ElmTerm") or []
        buses_out: List[Dict[str, Any]] = []
        seen = set()
        for t in terms:
            try:
                name = t.GetAttribute("loc_name") or ""
                if not name or name in seen:
                    continue
                if self._has_giat_tag(t, self.SMR_INJECT_TAG) or name.startswith("SMR_LV_Bus_"):
                    continue
                uknom = float(t.GetAttribute("uknom") or 0.0)
                if min_kv > 0.0 and 0.0 < uknom < min_kv:
                    continue
                seen.add(name)
                kv_str = f"{uknom:g} kV" if uknom > 0 else "? kV"
                buses_out.append({
                    "name": name,
                    "uknom_kv": uknom,
                    "label": f"{name} ({kv_str})",
                })
            except Exception:
                pass

        # Fallback if min_kv filtered out every bus in a purely MV/LV model
        if not buses_out and min_kv > 0.0:
            return self.get_hv_busbars(min_kv=0.0)

        buses_out.sort(
            key=lambda b: (
                0 if abs(b["uknom_kv"] - 150.0) < 1.0 else (1 if b["uknom_kv"] >= 70.0 else 2),
                -b["uknom_kv"],
                b["name"].lower(),
            )
        )
        return buses_out

    def get_injected_smr_units(self) -> List[Dict[str, Any]]:
        """Lists all SMR units currently injected from the built-in .dz template in the active project."""
        if not self.is_connected or not self.app:
            return list(self.offline_injected_units)

        proj = self.app.GetActiveProject()
        if not proj:
            return []

        self._activate_study_case()
        gens = list(self.app.GetCalcRelevantObjects("*.ElmSym") or [])
        seen_full = {g.GetFullName() for g in gens if hasattr(g, "GetFullName")}
        for g_extra in (proj.GetContents("*.ElmSym", 1) or []):
            try:
                fn = g_extra.GetFullName()
                if "IntTemplate" not in fn and fn not in seen_full:
                    seen_full.add(fn)
                    gens.append(g_extra)
            except Exception:
                pass

        trafos = list(self.app.GetCalcRelevantObjects("*.ElmTr2") or [])
        seen_tr = {t.GetFullName() for t in trafos if hasattr(t, "GetFullName")}
        for t_extra in (proj.GetContents("*.ElmTr2", 1) or []):
            try:
                fn = t_extra.GetFullName()
                if "IntTemplate" not in fn and fn not in seen_tr:
                    seen_tr.add(fn)
                    trafos.append(t_extra)
            except Exception:
                pass

        trafo_by_lv_bus = {}
        for tr in trafos:
            try:
                blv = tr.GetAttribute("buslv") if tr.HasAttribute("buslv") else None
                lv_term = blv.GetAttribute("cterm") if blv and blv.HasAttribute("cterm") else None
                bhv = tr.GetAttribute("bushv") if tr.HasAttribute("bushv") else None
                hv_term = bhv.GetAttribute("cterm") if bhv and bhv.HasAttribute("cterm") else None
                if lv_term:
                    trafo_by_lv_bus[lv_term.GetFullName()] = (tr, hv_term)
            except Exception:
                pass

        units: List[Dict[str, Any]] = []
        for g in gens:
            try:
                if "IntTemplate" in g.GetFullName():
                    continue
                g_name = g.GetAttribute("loc_name") or ""
                if not self._has_giat_tag(g, self.SMR_INJECT_TAG):
                    continue
                pgini = self._get_gen_mw(g, 45.0)
                sgn = self._get_gen_sgn(g, 52.94)

                poi_name = "--"
                poi_kv = 150.0
                tr_name = "--"
                lv_name = "--"

                b1 = g.GetAttribute("bus1") if g.HasAttribute("bus1") else None
                lv_term = b1.GetAttribute("cterm") if b1 and b1.HasAttribute("cterm") else None
                if lv_term:
                    lv_name = lv_term.GetAttribute("loc_name") or "--"
                    tinfo = trafo_by_lv_bus.get(lv_term.GetFullName())
                    if tinfo:
                        tr_obj, hv_term = tinfo
                        tr_name = tr_obj.GetAttribute("loc_name") or "--"
                        if hv_term:
                            poi_name = hv_term.GetAttribute("loc_name") or "--"
                            poi_kv = float(hv_term.GetAttribute("uknom") or 150.0)

                if poi_name == "--" and g.HasAttribute("desc"):
                    d = g.GetAttribute("desc") or []
                    for item in (d if isinstance(d, (list, tuple)) else [d]):
                        s_item = str(item)
                        if s_item.startswith("POI:"):
                            poi_name = s_item[4:].strip()

                units.append({
                    "gen_name": g_name,
                    "poi_bus": poi_name,
                    "poi_kv": poi_kv,
                    "trafo_name": tr_name,
                    "lv_bus": lv_name,
                    "pgini_mw": round(pgini, 2),
                    "sgn_mva": round(sgn, 2),
                    "label": f"{g_name} @ {poi_name} ({poi_kv:g} kV) — {pgini:g} MW",
                })
            except Exception as ex:
                logger.warning(f"Error inspecting injected SMR unit: {ex}")

        units.sort(key=lambda u: u["gen_name"])
        return units

    def _ensure_smr_template(self, proj) -> Any:
        """Finds or imports SMR_v5.IntTemplate inside the active PowerFactory project."""
        tpl_stem = os.path.splitext(os.path.basename(self.SMR_TEMPLATE_DZ_PATH))[0].lower()
        for t in (proj.GetContents("*.IntTemplate", 1) or []):
            t_name = (t.GetAttribute("loc_name") or "").strip().lower()
            if tpl_stem in t_name:
                return t
        if not os.path.exists(self.SMR_TEMPLATE_DZ_PATH):
            raise FileNotFoundError(f"Built-in SMR template not found: {self.SMR_TEMPLATE_DZ_PATH}")
        res = self.app.ImportDz(proj, self.SMR_TEMPLATE_DZ_PATH)
        if isinstance(res, list) and len(res) >= 2 and res[0] == 0 and isinstance(res[1], list) and res[1]:
            return res[1][0]
        for t in (proj.GetContents("*.IntTemplate", 1) or []):
            t_name = (t.GetAttribute("loc_name") or "").strip().lower()
            if tpl_stem in t_name or "smr" in t_name or "pltn" in t_name:
                return t
        raise RuntimeError(f"app.ImportDz failed for {self.SMR_TEMPLATE_DZ_PATH}: {res!r}")

    def _draw_smr_on_single_line_diagram(self, proj, tpl, poi_bus, lv_c, tr_c, gen_c, slot_idx: int = 0) -> bool:
        """
        Copies the 3 template IntGrf symbols (LV Terminal, Step-Up Trafo, SMR Generator)
        onto the active project's Single-Line Diagram (IntGrfnet) right next to poi_bus
        so the user immediately sees the injected SMR when opening PowerFactory GUI.
        """
        try:
            # 1. Locate template IntGrfnet and its 3 symbols (matched by data object class)
            t_gns = tpl.GetContents("*.IntGrfnet") or tpl.GetContents("*.IntGrfnet", 1) or []
            t_gn = next((g for g in t_gns if "BlkDef" not in g.GetFullName()), None)
            if not t_gn:
                return False

            tpl_grf_lv = None
            tpl_grf_tr = None
            tpl_grf_gen = None
            for grf in (t_gn.GetContents("*.IntGrf") or []):
                p = grf.GetAttribute("pDataObj") if grf.HasAttribute("pDataObj") else None
                if not p:
                    continue
                p_cls = p.GetClassName() if hasattr(p, "GetClassName") else ""
                if p_cls == "ElmTerm":
                    tpl_grf_lv = grf
                elif p_cls == "ElmTr2":
                    tpl_grf_tr = grf
                elif p_cls == "ElmSym":
                    tpl_grf_gen = grf

            if not (tpl_grf_lv and tpl_grf_tr and tpl_grf_gen):
                return False

            # 2. Find project IntGrfnet diagram containing poi_bus
            target_gn = None
            poi_grf = None
            for gn in (proj.GetContents("*.IntGrfnet", 1) or []):
                fn = gn.GetFullName()
                if "IntTemplate" in fn or "BlkDef" in fn or "IntStyle" in fn:
                    continue
                for grf in (gn.GetContents("*.IntGrf") or []):
                    p = grf.GetAttribute("pDataObj") if grf.HasAttribute("pDataObj") else None
                    if p == poi_bus:
                        target_gn = gn
                        poi_grf = grf
                        break
                if target_gn:
                    break

            if not (target_gn and poi_grf):
                return False

            # Avoid duplicating IntGrf if already drawn on target_gn
            for grf in (target_gn.GetContents("*.IntGrf") or []):
                p = grf.GetAttribute("pDataObj") if grf.HasAttribute("pDataObj") else None
                if p == gen_c:
                    return True

            bus_x = float(poi_grf.GetAttribute("rCenterX"))
            bus_y = float(poi_grf.GetAttribute("rCenterY"))

            # Template anchor point where Trafo HV GCO_2 terminates: (468.125, 284.375)
            ref_x = 468.125
            ref_y = 284.375
            target_x = bus_x + float(slot_idx) * 18.0
            dx = target_x - ref_x
            dy = bus_y - ref_y

            before_grfs = {g.GetFullName() for g in (target_gn.GetContents("*.IntGrf") or [])}
            target_gn.AddCopy([tpl_grf_lv, tpl_grf_tr, tpl_grf_gen])
            new_grfs = [g for g in (target_gn.GetContents("*.IntGrf") or []) if g.GetFullName() not in before_grfs]

            for ng in new_grfs:
                p_old = ng.GetAttribute("pDataObj") if ng.HasAttribute("pDataObj") else None
                old_cls = p_old.GetClassName() if p_old else ""
                if old_cls == "ElmTerm":
                    ng.SetAttribute("pDataObj", lv_c)
                elif old_cls == "ElmTr2":
                    ng.SetAttribute("pDataObj", tr_c)
                elif old_cls == "ElmSym":
                    ng.SetAttribute("pDataObj", gen_c)

                old_cx = float(ng.GetAttribute("rCenterX"))
                old_cy = float(ng.GetAttribute("rCenterY"))
                ng.SetAttribute("rCenterX", old_cx + dx)
                ng.SetAttribute("rCenterY", old_cy + dy)

                for gco in (ng.GetContents("*.IntGrfcon") or []):
                    rx = list(gco.GetAttribute("rX") or [])
                    ry = list(gco.GetAttribute("rY") or [])
                    new_rx = [(val + dx if val > -0.5 else val) for val in rx]
                    new_ry = [(val + dy if val > -0.5 else val) for val in ry]
                    # For GCO_2 on ElmTr2 (HV side connection to POI busbar), route cleanly to (bus_x, bus_y)
                    if old_cls == "ElmTr2" and gco.GetAttribute("loc_name") == "GCO_2" and abs(target_x - bus_x) > 0.1:
                        new_rx[0] = target_x
                        new_ry[0] = (old_cy + dy) + 4.375
                        new_rx[1] = target_x
                        new_ry[1] = bus_y
                        new_rx[2] = bus_x
                        new_ry[2] = bus_y
                    gco.SetAttribute("rX", new_rx)
                    gco.SetAttribute("rY", new_ry)

            return True
        except Exception as ex:
            logger.warning(f"Could not draw SMR IntGrf on Single-Line Diagram: {ex}")
            return False

    @staticmethod
    def _find_owning_grid(obj, app):
        cur = obj
        while cur is not None:
            try:
                if cur.GetClassName() == "ElmNet":
                    return cur
                cur = cur.GetParent()
            except Exception:
                break
        nets = app.GetCalcRelevantObjects("*.ElmNet") or []
        return nets[0] if nets else app.GetProjectFolder("netdat")

    def inject_smr_units(self, poi_bus_name: str, count: int = 1) -> Dict[str, Any]:
        """
        Instantiates 1..N SMR units from the built-in SMR_v5.dz template onto poi_bus_name
        without modifying any template ratings or controller parameters.
        """
        count = max(1, int(count))
        if not self.is_connected or not self.app:
            existing_offline_names = {u.get("gen_name") for u in self.offline_injected_units}
            added = []
            idx = 1
            for _ in range(count):
                while f"PLTN_SMR_{idx}" in existing_offline_names:
                    idx += 1
                u = {
                    "gen_name": f"PLTN_SMR_{idx}",
                    "poi_bus": poi_bus_name or "Air Anyir",
                    "poi_kv": 150.0,
                    "trafo_name": f"Trafo_PLTN_SMR_{idx}",
                    "lv_bus": f"SMR_LV_Bus_{idx}",
                    "pgini_mw": 45.0,
                    "sgn_mva": 52.94,
                    "label": f"PLTN_SMR_{idx} @ {poi_bus_name or 'Air Anyir'} (150 kV) — 45 MW [Offline]",
                }
                self.offline_injected_units.append(u)
                existing_offline_names.add(u["gen_name"])
                added.append(u["gen_name"])
                idx += 1
            return {"success": True, "added": added, "message": f"Added {len(added)} SMR unit(s) (Offline Preview)."}

        proj = self.app.GetActiveProject()
        if not proj:
            return {"success": False, "added": [], "message": "No active PowerFactory project."}

        self._activate_study_case()
        all_terms = self.app.GetCalcRelevantObjects("*.ElmTerm") or []
        poi_bus = None
        target_low = (poi_bus_name or "").strip().lower()
        for t in all_terms:
            nm = (t.GetAttribute("loc_name") or "").strip()
            if nm.lower() == target_low:
                poi_bus = t
                break
        if not poi_bus:
            return {"success": False, "added": [], "message": f"Target POI busbar '{poi_bus_name}' not found in active project."}

        grid = self._find_owning_grid(poi_bus, self.app)
        if not grid:
            return {"success": False, "added": [], "message": "Could not locate owning ElmNet grid for selected busbar."}

        try:
            tpl = self._ensure_smr_template(proj)
            tpl_terms = [t for t in (tpl.GetContents("*.ElmTerm") or []) if len(t.GetContents("*.StaCubic") or []) > 0]
            if not tpl_terms:
                tpl_terms = tpl.GetContents("*.ElmTerm") or []
            t_lv = tpl_terms[0]
            t_tr = (tpl.GetContents("*.ElmTr2") or [])[0]
            t_gen = (tpl.GetContents("*.ElmSym") or [])[0]
            t_comp = (tpl.GetContents("*.ElmComp") or [])[0]
        except Exception as e:
            return {"success": False, "added": [], "message": f"Failed loading SMR_v5.dz template: {e}"}

        existing_names = set()
        for pat in ("*.ElmSym", "*.ElmTr2", "*.ElmTerm", "*.ElmComp"):
            for o in (self.app.GetCalcRelevantObjects(pat) or []):
                nm = o.GetAttribute("loc_name")
                if nm:
                    existing_names.add(nm)
        for o in (grid.GetContents() or []):
            nm = o.GetAttribute("loc_name")
            if nm:
                existing_names.add(nm)

        poi_actual_name = poi_bus.GetAttribute("loc_name") or poi_bus_name
        poi_kv = float(poi_bus.GetAttribute("uknom") or 150.0)
        tag_lines = [self.SMR_INJECT_TAG, f"POI:{poi_actual_name}"]

        # Count how many SMR units are already attached to poi_bus for Single-Line Diagram horizontal spacing
        existing_at_poi = sum(1 for u in self.get_injected_smr_units() if u.get("poi_bus") == poi_actual_name)

        added_names = []
        idx = 1
        for unit_offset in range(count):
            while (
                f"PLTN_SMR_{idx}" in existing_names
                or f"Trafo_PLTN_SMR_{idx}" in existing_names
                or f"SMR_LV_Bus_{idx}" in existing_names
                or f"Plant_PLTN_SMR_{idx}" in existing_names
            ):
                idx += 1

            before_full = {o.GetFullName() for o in (grid.GetContents() or [])}
            grid.AddCopy([t_lv, t_tr, t_gen, t_comp])
            new_objs = [o for o in (grid.GetContents() or []) if o.GetFullName() not in before_full]

            lv_c = next((o for o in new_objs if o.GetClassName() == "ElmTerm"), None)
            tr_c = next((o for o in new_objs if o.GetClassName() == "ElmTr2"), None)
            gen_c = next((o for o in new_objs if o.GetClassName() == "ElmSym"), None)
            comp_c = next((o for o in new_objs if o.GetClassName() == "ElmComp"), None)

            if not (lv_c and tr_c and gen_c and comp_c):
                return {"success": False, "added": added_names, "message": "Unexpected AddCopy result from PowerFactory template."}

            gen_name = f"PLTN_SMR_{idx}"
            tr_name = f"Trafo_PLTN_SMR_{idx}"
            lv_name = f"SMR_LV_Bus_{idx}"
            comp_name = f"Plant_PLTN_SMR_{idx}"
            cub_name = f"Cub_SMR_{idx}"

            lv_c.SetAttribute("loc_name", lv_name)
            tr_c.SetAttribute("loc_name", tr_name)
            gen_c.SetAttribute("loc_name", gen_name)
            comp_c.SetAttribute("loc_name", comp_name)

            for obj_t in (lv_c, tr_c, gen_c, comp_c):
                self._tag_giat_object(obj_t, tag_lines)

            cub_hv = poi_bus.CreateObject("StaCubic", cub_name)
            if cub_hv:
                cub_hv.SetAttribute("obj_id", tr_c)
                tr_c.SetAttribute("bushv", cub_hv)
                self._tag_giat_object(cub_hv, tag_lines)

            # Draw the injected SMR unit onto the Single-Line Diagram (IntGrfnet) next to poi_bus
            self._draw_smr_on_single_line_diagram(
                proj, tpl, poi_bus, lv_c, tr_c, gen_c, slot_idx=(existing_at_poi + unit_offset)
            )

            existing_names.update({gen_name, tr_name, lv_name, comp_name})
            added_names.append(gen_name)
            idx += 1

        try:
            if hasattr(proj, "WriteChangesToDb"):
                proj.WriteChangesToDb()
        except Exception:
            pass

        return {
            "success": True,
            "added": added_names,
            "message": f"Injected {len(added_names)} SMR unit(s) ({', '.join(added_names)}) onto HV Bus '{poi_actual_name}' ({poi_kv:g} kV)."
        }

    def remove_injected_smr_unit(self, gen_name: Optional[str] = None, remove_all: bool = False) -> Dict[str, Any]:
        """Removes one or all GIAT-injected SMR units cleanly from the active PowerFactory project."""
        if not self.is_connected or not self.app:
            if remove_all:
                cnt = len(self.offline_injected_units)
                self.offline_injected_units.clear()
                return {"success": True, "removed": cnt, "message": f"Removed {cnt} injected SMR unit(s)."}
            before = len(self.offline_injected_units)
            self.offline_injected_units = [u for u in self.offline_injected_units if u.get("gen_name") != gen_name]
            removed = before - len(self.offline_injected_units)
            return {"success": removed > 0, "removed": removed, "message": f"Removed {removed} SMR unit."}

        proj = self.app.GetActiveProject()
        if not proj:
            return {"success": False, "removed": 0, "message": "No active PowerFactory project."}

        self._activate_study_case()
        gens = list(self.app.GetCalcRelevantObjects("*.ElmSym") or [])
        seen_g = {g.GetFullName() for g in gens if hasattr(g, "GetFullName")}
        for g_ex in (proj.GetContents("*.ElmSym", 1) or []):
            try:
                fn = g_ex.GetFullName()
                if "IntTemplate" not in fn and fn not in seen_g:
                    seen_g.add(fn)
                    gens.append(g_ex)
            except Exception:
                pass

        trafos = list(self.app.GetCalcRelevantObjects("*.ElmTr2") or [])
        seen_tr = {t.GetFullName() for t in trafos if hasattr(t, "GetFullName")}
        for t_ex in (proj.GetContents("*.ElmTr2", 1) or []):
            try:
                fn = t_ex.GetFullName()
                if "IntTemplate" not in fn and fn not in seen_tr:
                    seen_tr.add(fn)
                    trafos.append(t_ex)
            except Exception:
                pass

        comps = list(self.app.GetCalcRelevantObjects("*.ElmComp") or [])
        seen_cp = {c.GetFullName() for c in comps if hasattr(c, "GetFullName")}
        for c_ex in (proj.GetContents("*.ElmComp", 1) or []):
            try:
                fn = c_ex.GetFullName()
                if "IntTemplate" not in fn and fn not in seen_cp:
                    seen_cp.add(fn)
                    comps.append(c_ex)
            except Exception:
                pass

        targets = []
        for g in gens:
            nm = g.GetAttribute("loc_name") or ""
            if not self._has_giat_tag(g, self.SMR_INJECT_TAG):
                continue
            if remove_all or (gen_name and nm == gen_name):
                targets.append(g)

        removed_names = []
        for g in targets:
            nm = g.GetAttribute("loc_name") or ""
            b1 = g.GetAttribute("bus1") if g.HasAttribute("bus1") else None
            lv_term = b1.GetAttribute("cterm") if b1 and b1.HasAttribute("cterm") else None

            # Find matching ElmComp holding this generator in pelm
            for comp in comps:
                try:
                    pelm = comp.GetAttribute("pelm") if comp.HasAttribute("pelm") else []
                    if any(p == g for p in (pelm or [])):
                        comp.Delete()
                except Exception:
                    pass

            # Find matching GSU ElmTr2 attached to lv_term
            tr_obj = None
            hv_cub = None
            if lv_term:
                for tr in trafos:
                    try:
                        blv = tr.GetAttribute("buslv") if tr.HasAttribute("buslv") else None
                        tr_lv = blv.GetAttribute("cterm") if blv and blv.HasAttribute("cterm") else None
                        if tr_lv == lv_term:
                            tr_obj = tr
                            bhv = tr.GetAttribute("bushv") if tr.HasAttribute("bushv") else None
                            if bhv and bhv.GetClassName() == "StaCubic":
                                hv_cub = bhv
                            break
                    except Exception:
                        pass

            # Also remove Single-Line Diagram IntGrf objects pointing to g, tr_obj, or lv_term
            del_targets = {o for o in (g, tr_obj, lv_term) if o is not None}
            for gn in (proj.GetContents("*.IntGrfnet", 1) or []):
                if "IntTemplate" in gn.GetFullName():
                    continue
                for grf in (gn.GetContents("*.IntGrf") or []):
                    try:
                        p = grf.GetAttribute("pDataObj") if grf.HasAttribute("pDataObj") else None
                        if p in del_targets:
                            grf.Delete()
                    except Exception:
                        pass

            for obj_del in (g, tr_obj, hv_cub, lv_term):
                if obj_del is not None:
                    try:
                        obj_del.Delete()
                    except Exception:
                        pass
            removed_names.append(nm)

        try:
            if hasattr(proj, "WriteChangesToDb"):
                proj.WriteChangesToDb()
        except Exception:
            pass

        return {
            "success": len(removed_names) > 0,
            "removed": len(removed_names),
            "message": f"Removed {len(removed_names)} injected SMR unit(s): {', '.join(removed_names)}" if removed_names else "No matching injected SMR units found."
        }

    def capture_project_state(self) -> Optional[Dict[str, Any]]:
        """Snapshots active scenario, outserv flags, load scaling, and ComInc/ComSim pointers before a batch run."""
        if not self.is_connected or not self.app:
            return None
        app = self.app
        snap: Dict[str, Any] = {
            "active_scenario": None,
            "outserv": [],
            "load_scales": [],
            "cmd_attrs": {},
        }
        try:
            if hasattr(app, "GetActiveScenario"):
                snap["active_scenario"] = app.GetActiveScenario()
        except Exception:
            pass

        proj = None
        try:
            proj = app.GetActiveProject()
        except Exception:
            pass

        def _collect_all(cls_pat: str):
            objs = list(app.GetCalcRelevantObjects(cls_pat) or [])
            if proj:
                seen = {o.GetFullName() for o in objs if hasattr(o, "GetFullName")}
                for extra in (proj.GetContents(cls_pat, 1) or []):
                    try:
                        fn = extra.GetFullName()
                        if "IntTemplate" not in fn and fn not in seen:
                            seen.add(fn)
                            objs.append(extra)
                    except Exception:
                        pass
            return objs

        for cls in ("*.ElmSym", "*.ElmTr2", "*.ElmComp", "*.ElmDsl"):
            try:
                for obj in _collect_all(cls):
                    if obj and hasattr(obj, "HasAttribute") and obj.HasAttribute("outserv"):
                        snap["outserv"].append((obj, obj.GetAttribute("outserv")))
            except Exception:
                pass

        try:
            for ld in _collect_all("*.ElmLod"):
                if ld and hasattr(ld, "HasAttribute") and ld.HasAttribute("scale_factor"):
                    snap["load_scales"].append((ld, ld.GetAttribute("scale_factor")))
        except Exception:
            pass

        study_case = None
        try:
            study_case = app.GetActiveStudyCase()
        except Exception:
            pass

        # Find user's original non-GIAT IntEvt folder and ElmRes object as safe fallbacks
        orig_evt_fallback = None
        orig_res_fallback = None
        if study_case:
            try:
                for ef in (study_case.GetContents("*.IntEvt") or []):
                    if (ef.GetAttribute("loc_name") or "") != "GIAT_Temp_Events":
                        orig_evt_fallback = ef
                        break
            except Exception:
                pass
            try:
                for rf in (study_case.GetContents("*.ElmRes") or []):
                    if (rf.GetAttribute("loc_name") or "") != "GIAT_Dynamic_Results":
                        orig_res_fallback = rf
                        break
            except Exception:
                pass

        for cmd_name, attr_list in (
            ("ComInc", ("p_event", "p_resvar", "iopt_sim", "iopt_net", "iopt_show", "tstart", "dtgrd", "dtemt")),
            ("ComSim", ("p_event", "p_resvar", "tstop")),
            ("ComLdf", ("iopt_net",)),
            ("ComShc", ("shcobj", "iopt_allbus", "iopt_shc", "iopt_mde", "iopt_asc")),
        ):
            try:
                cmd = app.GetFromStudyCase(cmd_name)
                if not cmd:
                    continue
                saved = {}
                for attr in attr_list:
                    if cmd.HasAttribute(attr):
                        val = cmd.GetAttribute(attr)
                        if attr == "p_event" and val is not None:
                            try:
                                if (val.GetAttribute("loc_name") or "") == "GIAT_Temp_Events":
                                    val = orig_evt_fallback
                            except Exception:
                                pass
                        elif attr == "p_resvar" and val is not None:
                            try:
                                if (val.GetAttribute("loc_name") or "") == "GIAT_Dynamic_Results":
                                    val = orig_res_fallback
                            except Exception:
                                pass
                        saved[attr] = val
                snap["cmd_attrs"][cmd_name] = (cmd, saved)
            except Exception:
                pass

        return snap

    def restore_project_state(self, snapshot: Optional[Dict[str, Any]]) -> None:
        """Restores the user's PowerFactory project state after a GIAT batch run."""
        if not snapshot or not self.is_connected or not self.app:
            return
        app = self.app

        # 1. Restore active operation scenario
        try:
            cur_scen = app.GetActiveScenario() if hasattr(app, "GetActiveScenario") else None
            orig_scen = snapshot.get("active_scenario")
            if cur_scen and cur_scen != orig_scen:
                try:
                    cur_scen.Deactivate()
                except Exception:
                    pass
            if orig_scen:
                try:
                    orig_scen.Activate()
                except Exception:
                    pass
        except Exception:
            pass

        # 2. Restore outserv flags on generators, transformers, and composite/DSL models
        for obj, orig_val in snapshot.get("outserv", []):
            try:
                obj.SetAttribute("outserv", orig_val)
            except Exception:
                pass

        # 3. Restore load scale_factor
        for ld, orig_scale in snapshot.get("load_scales", []):
            try:
                ld.SetAttribute("scale_factor", orig_scale)
            except Exception:
                pass

        # 4. Restore ComInc / ComSim pointers (p_event, p_resvar, tstop, etc.) and clean GIAT_Temp_Events
        for _, (cmd, saved_attrs) in snapshot.get("cmd_attrs", {}).items():
            for attr, orig_val in saved_attrs.items():
                try:
                    cmd.SetAttribute(attr, orig_val)
                except Exception:
                    pass

        try:
            sc = app.GetActiveStudyCase()
            if sc:
                for ef in (sc.GetContents("GIAT_Temp_Events.IntEvt") or []):
                    try:
                        ef.Delete()
                    except Exception:
                        pass
                for rf in (sc.GetContents("GIAT_Dynamic_Results.ElmRes") or []):
                    try:
                        rf.Delete()
                    except Exception:
                        pass
        except Exception:
            pass

        try:
            proj = app.GetActiveProject()
            if proj and hasattr(proj, "WriteChangesToDb"):
                proj.WriteChangesToDb()
        except Exception:
            pass
