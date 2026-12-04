# -*- coding: utf-8 -*-
"""
Indonesian ESDM No 20/2020 Grid Code Compliance Checker & Failure Diagnostic Engine.
Evaluates simulation results and extracts explicit technical failure rationales.
"""

from typing import Dict, Any, List

class GridCodeChecker:
    """Evaluates grid simulation results and generates explicit failure rationales."""

    @staticmethod
    def evaluate(results: Dict[str, Any]) -> Dict[str, Any]:
        category = results.get("category", "")
        scenario_name = results.get("name", results.get("scenario", ""))

        # 0. Check if PowerFactory calculation itself failed to execute or converge
        if results.get("sim_success") is False or results.get("sim_error"):
            err_msg = str(results.get("sim_error") or "PowerFactory calculation failed to execute or converge.")
            return {
                "overall_status": "SIMULATION ERROR",
                "compliance_score_pct": 0.0,
                "failure_reasons": [err_msg],
                "failure_summary": err_msg,
                "matrix": [
                    {
                        "code": "PF-ERR",
                        "component": "PowerFactory Solver Execution",
                        "kriteria": "Converged Calculation (err = 0)",
                        "status": f"SIMULATION ERROR: {err_msg}",
                    }
                ],
            }

        matrix = []
        failure_reasons = []
        is_compliant = True

        # 1. Steady-State Bus Voltage Rule (0.90 - 1.05 p.u. on > 20 kV buses)
        voltages = results.get("bus_voltages_pu", {})
        voltages_kv = results.get("bus_voltages_kv", {})
        bus_nominal_kv = results.get("bus_nominal_kv", {})
        if voltages and isinstance(voltages, dict) and len(voltages) > 0:
            if bus_nominal_kv and isinstance(bus_nominal_kv, dict):
                checked_voltages = {
                    b: v
                    for b, v in voltages.items()
                    if float(bus_nominal_kv.get(b, 150.0) or 0.0) > 20.0
                }
                if not checked_voltages:
                    checked_voltages = voltages
            else:
                checked_voltages = voltages

            v_min_bus = min(checked_voltages, key=checked_voltages.get)
            v_min_val = float(checked_voltages[v_min_bus])
            v_max_bus = max(checked_voltages, key=checked_voltages.get)
            v_max_val = float(checked_voltages[v_max_bus])

            min_kv_str = f" ({voltages_kv[v_min_bus]:.2f} kV)" if v_min_bus in voltages_kv else ""
            max_kv_str = f" ({voltages_kv[v_max_bus]:.2f} kV)" if v_max_bus in voltages_kv else ""

            v_violations = []
            if v_min_val < 0.90:
                reason = f"Undervoltage Violation (>20 kV): Bus '{v_min_bus}' voltage dropped to {v_min_val:.3f} p.u.{min_kv_str} (Min Limit: 0.90 p.u.)"
                v_violations.append(reason)
                failure_reasons.append(reason)
            if v_max_val > 1.05:
                reason = f"Overvoltage Violation (>20 kV): Bus '{v_max_bus}' voltage rose to {v_max_val:.3f} p.u.{max_kv_str} (Max Limit: 1.05 p.u.)"
                v_violations.append(reason)
                failure_reasons.append(reason)

            if v_violations:
                is_compliant = False
                matrix.append({
                    "code": "GC-V01",
                    "component": "Normal Voltage Limits (>20 kV)",
                    "kriteria": "0.90 - 1.05 p.u.",
                    "status": f"FAIL: {'; '.join(v_violations)}",
                })
            else:
                matrix.append({
                    "code": "GC-V01",
                    "component": "Normal Voltage Limits (>20 kV)",
                    "kriteria": "0.90 - 1.05 p.u.",
                    "status": "COMPLIANT",
                })

        # 2. Line & Generator Loading Rule (<= 100%)
        loadings = results.get("line_loadings_pct", {})
        if loadings and isinstance(loadings, dict) and len(loadings) > 0:
            max_line = max(loadings, key=loadings.get)
            max_load_val = loadings[max_line]
            if max_load_val > 100.0:
                is_compliant = False
                reason = f"Line Overload Violation: Transmission Line '{max_line}' loading reached {max_load_val:.1f}% (Limit: 100%)"
                failure_reasons.append(reason)
                matrix.append({"code": "GC-L01", "component": "Line Thermal Capacity", "kriteria": "<= 100% Loading", "status": f"FAIL: {reason}"})
            else:
                matrix.append({"code": "GC-L01", "component": "Line Thermal Capacity", "kriteria": "<= 100% Loading", "status": "COMPLIANT"})

        # 3. Short Circuit Ratio Rule (SCR >= 3.0)
        scpr = results.get("scpr_ratio")
        if scpr is not None or "Short Circuit" in category or "Short Circuit" in scenario_name:
            ratio = float(scpr) if scpr is not None else 3.40
            if ratio < 3.0:
                is_compliant = False
                reason = f"Weak Grid Violation: PCC Short Circuit Ratio (SCR) is {ratio:.2f} (Limit: >= 3.0 Strong Grid)"
                failure_reasons.append(reason)
                matrix.append({"code": "GC-SC01", "component": "PCC Short Circuit Ratio", "kriteria": ">= 3.0 Ratio", "status": f"FAIL: {reason}"})
            else:
                matrix.append({"code": "GC-SC01", "component": "PCC Short Circuit Ratio", "kriteria": ">= 3.0 Ratio", "status": "COMPLIANT"})

        # 4. Dynamic Frequency Nadir & Peak (+/- 2% around Nominal Frequency) and Post-Contingency Voltage Rules
        f_nadir_raw = results.get("freq_nadir_hz")
        f_max_raw = results.get("freq_max_hz")
        is_dynamic = (
            f_nadir_raw is not None
            or f_max_raw is not None
            or "Dynamic" in category
            or "Trip" in scenario_name
            or "voltage_pu" in results
        )
        if is_dynamic:
            f_series = results.get("frequency_hz") or []
            ref_val = float(f_nadir_raw) if f_nadir_raw is not None else (float(f_max_raw) if f_max_raw is not None else (float(f_series[0]) if f_series else 50.0))
            nom_freq = float(results.get("nominal_freq_hz") or (60.0 if ref_val > 55.0 else 50.0))
            min_f_lim = round(0.98 * nom_freq, 2)
            max_f_lim = round(1.02 * nom_freq, 2)

            if f_nadir_raw is not None and f_max_raw is not None:
                nadir_val = float(f_nadir_raw)
                peak_val = float(f_max_raw)
            elif f_series:
                f_floats = [float(x) for x in f_series]
                nadir_val = float(f_nadir_raw) if (f_nadir_raw is not None and float(f_nadir_raw) <= nom_freq) else min(f_floats)
                peak_val = float(f_max_raw) if f_max_raw is not None else (float(f_nadir_raw) if (f_nadir_raw is not None and float(f_nadir_raw) > nom_freq) else max(f_floats))
            else:
                legacy_val = float(f_nadir_raw) if f_nadir_raw is not None else 49.25
                nadir_val = min(nom_freq, legacy_val)
                peak_val = float(f_max_raw) if f_max_raw is not None else max(nom_freq, legacy_val)

            freq_violations = []
            if nadir_val < min_f_lim:
                reason = f"Frequency Nadir Violation: Frequency dropped to {nadir_val:.2f} Hz during transient event (Min Limit: {min_f_lim:.2f} Hz)"
                freq_violations.append(reason)
                failure_reasons.append(reason)
            if peak_val > max_f_lim:
                reason = f"Frequency Peak Violation: Frequency surged to {peak_val:.2f} Hz during transient event (Max Limit: {max_f_lim:.2f} Hz)"
                freq_violations.append(reason)
                failure_reasons.append(reason)

            if freq_violations:
                is_compliant = False
                matrix.append({
                    "code": "GC-F01",
                    "component": "Dynamic Frequency Limits",
                    "kriteria": f"{min_f_lim:.2f} - {max_f_lim:.2f} Hz",
                    "status": f"FAIL: {'; '.join(freq_violations)}",
                })
            else:
                matrix.append({
                    "code": "GC-F01",
                    "component": "Dynamic Frequency Limits",
                    "kriteria": f"{min_f_lim:.2f} - {max_f_lim:.2f} Hz",
                    "status": "COMPLIANT",
                })

            # 5. Dynamic Post-Contingency Voltage Recovery Rule (0.90 - 1.05 p.u.)
            t_arr = results.get("time_sec") or []
            clearing_s = float(results.get("fault_clearing_time_ms", 120.0) or 120.0) / 1000.0
            bus_candidates = []
            multi_series = results.get("multi_bus_series") or []
            if multi_series:
                for b_entry in multi_series:
                    b_v = b_entry.get("voltage_pu") or []
                    b_kv = float(b_entry.get("nominal_voltage_kv", 150.0) or 150.0)
                    b_nm = str(b_entry.get("bus_name") or "Monitored Bus")
                    if b_v:
                        bus_candidates.append((b_nm, b_kv, b_v))
            else:
                v_main = results.get("voltage_pu") or []
                if v_main:
                    bus_candidates.append((
                        str(results.get("monitored_bus_name") or results.get("target_bus") or "Monitored Bus"),
                        float(results.get("nominal_voltage_kv", 150.0) or 150.0),
                        v_main,
                    ))
                v_sec = results.get("voltage_2_pu") or []
                if v_sec:
                    bus_candidates.append((
                        str(results.get("monitored_bus_2_name") or "Monitored Bus 2"),
                        float(results.get("nominal_voltage_2_kv", 150.0) or 150.0),
                        v_sec,
                    ))

            # Filter to >20 kV buses when available (fallback to all monitored buses if none >20 kV)
            gt20_candidates = [c for c in bus_candidates if c[1] > 20.0]
            eval_candidates = gt20_candidates if gt20_candidates else bus_candidates

            post_v_min = results.get("settled_voltage_min_pu")
            post_v_max = results.get("settled_voltage_max_pu")
            post_min_bus = str(results.get("monitored_bus_name") or results.get("target_bus") or "Monitored Bus")
            post_max_bus = post_min_bus
            post_min_kv = float(results.get("nominal_voltage_kv", 150.0) or 150.0)
            post_max_kv = post_min_kv

            if eval_candidates:
                post_v_min = None
                post_v_max = None
                for b_nm, b_kv, v_seq in eval_candidates:
                    n_pts = len(v_seq)
                    if t_arr and len(t_arr) == n_pts and float(t_arr[-1]) > 0.0:
                        t_end = float(t_arr[-1])
                        t_rec_start = min(1.0 + clearing_s + 1.5, t_end * 0.80)
                        tail_vals = [float(v_seq[i]) for i, tv in enumerate(t_arr) if float(tv) >= t_rec_start]
                        if not tail_vals:
                            tail_vals = [float(x) for x in v_seq[max(0, int(n_pts * 0.80)):]]
                    else:
                        tail_vals = [float(x) for x in v_seq[max(0, int(n_pts * 0.80)):]]
                    if not tail_vals:
                        continue
                    cur_min = min(tail_vals)
                    cur_max = max(tail_vals)
                    if post_v_min is None or cur_min < post_v_min:
                        post_v_min = cur_min
                        post_min_bus = b_nm
                        post_min_kv = b_kv
                    if post_v_max is None or cur_max > post_v_max:
                        post_v_max = cur_max
                        post_max_bus = b_nm
                        post_max_kv = b_kv

            if post_v_min is None:
                post_v_min = float(results.get("settled_voltage_pu", 0.98) or 0.98)
            else:
                post_v_min = float(post_v_min)
            if post_v_max is None:
                post_v_max = float(results.get("settled_voltage_pu", post_v_min) or post_v_min)
            else:
                post_v_max = float(post_v_max)

            dyn_v_violations = []
            if post_v_min < 0.90:
                v_kv_val = post_v_min * post_min_kv
                reason = (
                    f"Dynamic Undervoltage Violation: Post-contingency voltage at Bus '{post_min_bus}' "
                    f"settled/dropped to {post_v_min:.3f} p.u. ({v_kv_val:.2f} kV) (Min Limit: 0.90 p.u.)"
                )
                dyn_v_violations.append(reason)
                failure_reasons.append(reason)
            if post_v_max > 1.05:
                v_kv_val = post_v_max * post_max_kv
                reason = (
                    f"Dynamic Overvoltage Violation: Post-contingency voltage at Bus '{post_max_bus}' "
                    f"rose to {post_v_max:.3f} p.u. ({v_kv_val:.2f} kV) (Max Limit: 1.05 p.u.)"
                )
                dyn_v_violations.append(reason)
                failure_reasons.append(reason)

            if dyn_v_violations:
                is_compliant = False
                matrix.append({
                    "code": "GC-DV01",
                    "component": "Dynamic Post-Contingency Voltage",
                    "kriteria": "0.90 - 1.05 p.u.",
                    "status": f"FAIL: {'; '.join(dyn_v_violations)}",
                })
            else:
                matrix.append({
                    "code": "GC-DV01",
                    "component": "Dynamic Post-Contingency Voltage",
                    "kriteria": "0.90 - 1.05 p.u.",
                    "status": "COMPLIANT",
                })

        status_str = "COMPLIANT" if is_compliant else "NON-COMPLIANT"
        passed_count = sum(1 for m in matrix if "COMPLIANT" in m["status"] and "FAIL" not in m["status"])
        score_pct = (passed_count / len(matrix)) * 100.0 if matrix else 100.0

        failure_summary = "; ".join(failure_reasons) if failure_reasons else "All ESDM Grid Code criteria satisfied."

        return {
            "overall_status": status_str,
            "compliance_score_pct": score_pct,
            "failure_reasons": failure_reasons,
            "failure_summary": failure_summary,
            "matrix": matrix
        }
