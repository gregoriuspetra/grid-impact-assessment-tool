# -*- coding: utf-8 -*-
import html
import os
import re
import textwrap
import traceback
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QFrame, 
                             QTableWidget, QTableWidgetItem, QHeaderView, QTabWidget, QScrollArea, QPushButton, QDialog, QComboBox, QMessageBox, QFileDialog, QSizePolicy)
from PySide6.QtCore import Qt, QEvent, Signal
from PySide6.QtGui import QFont, QColor, QStandardItemModel, QStandardItem
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
import matplotlib.pyplot as plt
import numpy as np

from core.steady_state import SteadyStateEngine, is_smr_generator_name, find_best_named_object
from core.dynamic_sim import DynamicSimEngine, find_transient_nadir, find_transient_peak
from core.grid_code_rules import GridCodeChecker
from core.batch_runner import GridImpactBatchRunner

def clear_layout(layout):
    if layout is not None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
            elif item.layout() is not None:
                clear_layout(item.layout())


class DynamicHeightTabWidget(QTabWidget):
    """QTabWidget that dynamically resizes its height to match ONLY the currently active tab."""
    def sizeHint(self):
        sh = super().sizeHint()
        cw = self.currentWidget()
        if cw is not None:
            bar_h = self.tabBar().sizeHint().height() if self.tabBar() else 42
            sh.setHeight(max(cw.sizeHint().height(), cw.minimumSizeHint().height()) + bar_h + 12)
        return sh

    def minimumSizeHint(self):
        return self.sizeHint()


class MultiSelectDynElementCombo(QComboBox):
    """
    Checkable Multi-Select QComboBox for Section 2 of the Dynamic RMS Dashboard.
    Allows choosing [Default] (existing scenario monitored logic) and/or any combination
    of individual generators in the active project to display across f(t), V(t), P(t), and Q(t).
    """
    selectionChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.lineEdit().setReadOnly(True)
        self.lineEdit().setCursor(Qt.PointingHandCursor)
        self._model = QStandardItemModel(self)
        self.setModel(self._model)
        self._suppress_signal = False
        self.view().viewport().installEventFilter(self)
        self.lineEdit().installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj == self.lineEdit() and event.type() == QEvent.MouseButtonRelease:
            self.showPopup()
            return True
        if obj == self.view().viewport() and event.type() == QEvent.MouseButtonRelease:
            idx = self.view().indexAt(event.pos())
            if idx.isValid():
                item = self._model.itemFromIndex(idx)
                if item and (item.flags() & Qt.ItemIsUserCheckable):
                    new_state = Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked
                    item.setCheckState(new_state)
                    # Guarantee at least one item stays checked (fallback to Default at row 0)
                    if not self.get_selected_keys() and self._model.rowCount() > 0:
                        self._model.item(0).setCheckState(Qt.Checked)
                    self._update_display_text()
                    if not self._suppress_signal:
                        self.selectionChanged.emit()
                    return True
        return super().eventFilter(obj, event)

    def populate_options(self, default_label: str, generator_entries: list, preserve_keys: list = None):
        """
        generator_entries: list of dicts [{"key": gen_name, "label": display_str}, ...]
        """
        self._suppress_signal = True
        self._model.clear()

        keep_set = set(preserve_keys or ["__DEFAULT__"])

        # Row 0: Default option
        it_def = QStandardItem(f"[Default] {default_label}")
        it_def.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
        it_def.setData("__DEFAULT__", Qt.UserRole)
        it_def.setData(Qt.Checked if "__DEFAULT__" in keep_set else Qt.Unchecked, Qt.CheckStateRole)
        self._model.appendRow(it_def)

        any_checked = ("__DEFAULT__" in keep_set)
        for g_ent in (generator_entries or []):
            g_key = str(g_ent.get("key", ""))
            g_lbl = str(g_ent.get("label", g_key))
            if not g_key:
                continue
            it_g = QStandardItem(g_lbl)
            it_g.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            it_g.setData(g_key, Qt.UserRole)
            is_chk = g_key in keep_set
            if is_chk:
                any_checked = True
            it_g.setData(Qt.Checked if is_chk else Qt.Unchecked, Qt.CheckStateRole)
            self._model.appendRow(it_g)

        if not any_checked and self._model.rowCount() > 0:
            self._model.item(0).setData(Qt.Checked, Qt.CheckStateRole)

        self._update_display_text()
        self._suppress_signal = False

    def get_selected_keys(self) -> list:
        keys = []
        for i in range(self._model.rowCount()):
            it = self._model.item(i)
            if it and it.checkState() == Qt.Checked:
                keys.append(str(it.data(Qt.UserRole)))
        return keys

    def _update_display_text(self):
        checked_labels = []
        for i in range(self._model.rowCount()):
            it = self._model.item(i)
            if it and it.checkState() == Qt.Checked:
                key = str(it.data(Qt.UserRole))
                if key == "__DEFAULT__":
                    checked_labels.append("Default")
                else:
                    checked_labels.append(key)
        if not checked_labels:
            self.lineEdit().setText("☑ Default")
        elif len(checked_labels) <= 3:
            self.lineEdit().setText(f"☑ {', '.join(checked_labels)}")
        else:
            self.lineEdit().setText(f"☑ {', '.join(checked_labels[:2])} (+{len(checked_labels) - 2} more)")

class ScenarioDetailDialog(QDialog):
    """Authentic DIgSILENT PowerFactory Grid Summary Inspector Modal."""
    def __init__(self, scenario_data: dict, is_dark: bool, parent=None):
        super().__init__(parent)
        self.sc = scenario_data
        self.is_dark = is_dark
        self.setWindowTitle(f"PowerFactory Grid Inspector — [{self.sc.get('code', '')}]")
        self.resize(720, 580)
        self.setFixedWidth(720)
        self.setup_ui()

    def setup_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(14)

        t_code = self.sc.get("code", "SCENARIO")
        t_name = self.sc.get("name", "Scenario Simulation")
        t_status = self.sc.get("status", "COMPLIANT")
        t_cat = self.sc.get("category", "Analysis")
        load_factor_val = float(self.sc.get("load_factor", 1.0) or 1.0)
        is_peak = abs(load_factor_val - 1.0) < 1e-3
        low_pct_lbl = round(load_factor_val * 100.0, 1)
        load_desc_str = "Peak Load (100%)" if is_peak else f"Low Load ({low_pct_lbl:g}%)"
        with_smr = bool(self.sc.get("with_smr", True))

        lbl_header = QLabel(f"[{t_code}] {t_name}")
        lbl_header.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lbl_header.setWordWrap(True)
        lbl_header.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
        main_layout.addWidget(lbl_header)

        box_badges = QHBoxLayout()
        lbl_cat = QLabel(f"Category: <b>{t_cat}</b>")
        lbl_cat.setFont(QFont("Segoe UI", 10))
        lbl_cat.setStyleSheet("color: #F8FAFC;" if self.is_dark else "color: #0F172A;")

        lbl_status = QLabel(f"Status: <b>{t_status}</b>")
        lbl_status.setFont(QFont("Segoe UI", 10, QFont.Bold))
        if t_status == "COMPLIANT":
            lbl_status.setStyleSheet("color: #4ADE80;" if self.is_dark else "color: #15803D;")
        else:
            lbl_status.setStyleSheet("color: #F87171;" if self.is_dark else "color: #DC2626;")

        box_badges.addWidget(lbl_cat)
        box_badges.addStretch()
        box_badges.addWidget(lbl_status)
        main_layout.addLayout(box_badges)

        card_pf = QFrame()
        layout_pf = QVBoxLayout(card_pf)
        layout_pf.setContentsMargins(16, 16, 16, 16)

        is_sim_failed = (self.sc.get("sim_success") is False) or (t_status == "SIMULATION ERROR")

        # CATEGORY SPECIFIC REPORT GENERATION
        if is_sim_failed:
            t_pf_title = QLabel("❌ DIgSILENT PowerFactory Solver Calculation Error Report")
            t_pf_title.setFont(QFont("Consolas", 10, QFont.Bold))
            t_pf_title.setStyleSheet("color: #F87171;" if self.is_dark else "color: #DC2626;")
            layout_pf.addWidget(t_pf_title)

            err_detail = str(self.sc.get("sim_error") or self.sc.get("failure_reason") or "PowerFactory solver failed to execute or converge.")
            wrapped_err_lines = []
            for raw_line in err_detail.replace(" | ", "\n").splitlines():
                raw_line = raw_line.strip()
                if raw_line:
                    wrapped_err_lines.append(textwrap.fill(raw_line, width=68))
            wrapped_err = "\n".join(wrapped_err_lines) if wrapped_err_lines else err_detail
            load_desc = load_desc_str
            smr_desc = "With SMR Support" if with_smr else "Without SMR Support"
            pf_grid_text = (
                f"Scenario Code / Name  = [{t_code}] {t_name}\n"
                f"Analysis Category     = {t_cat}\n"
                f"Operating Context     = {smr_desc}, {load_desc}\n"
                f"Execution Status      = FAILED TO EXECUTE / CONVERGE IN POWERFACTORY\n"
                f"----------------------------------------------------------------------\n"
                f"PowerFactory Output Window Error:\n"
                f"{wrapped_err}\n"
                f"----------------------------------------------------------------------\n"
                f"Note: No genuine simulation data or graphs were generated for this\n"
                f"scenario because the PowerFactory calculation terminated with an error."
            )
        elif t_cat == "Short Circuit":
            t_pf_title = QLabel("Grid: Short Circuit Calculation Report (IEC 60909 / DIgSILENT ComShc)")
            t_pf_title.setFont(QFont("Consolas", 10, QFont.Bold))
            t_pf_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
            layout_pf.addWidget(t_pf_title)

            is_live_sc = bool(self.sc.get("is_live_pf", False))
            raw_sk = self.sc.get("short_circuit_power_mva")
            raw_ik = self.sc.get("short_circuit_current_ka")
            raw_scr = self.sc.get("scpr_ratio")

            sk = float(raw_sk) if raw_sk is not None else (0.0 if is_live_sc else (1150.4 if with_smr else 850.5))
            ik = float(raw_ik) if raw_ik is not None else (0.0 if is_live_sc else (4.43 if with_smr else 3.27))
            scr = float(raw_scr) if raw_scr is not None else (0.0 if is_live_sc else (4.60 if with_smr else 3.40))

            ip = float(self.sc.get("peak_current_ka", 0.0) or 0.0)
            ib = float(self.sc.get("breaking_current_ka", 0.0) or 0.0)
            ith = float(self.sc.get("thermal_current_ka", 0.0) or 0.0)
            rx = float(self.sc.get("rx_ratio", 0.0) or 0.0)

            # Only compute analytical IEC 60909 values in offline simulation mode; live PowerFactory values come strictly from ComShc
            if not is_live_sc and ik > 0.0:
                eff_rx = rx if rx > 0.0 else 0.10
                kappa = 1.02 + 0.98 * np.exp(-3.0 * eff_rx)
                if ip <= 0.0:
                    ip = float(kappa * np.sqrt(2.0) * ik)
                if ib <= 0.0:
                    ib = ik
                if ith <= 0.0:
                    sc_nom_f = float(self.sc.get("nominal_freq_hz", 50.0) or 50.0)
                    term = 2.0 * sc_nom_f * 1.0 * np.log(max(1.0001, kappa) - 1.0)
                    m_factor = max(0.0, float((np.exp(2.0 * term) - 1.0) / term)) if term != 0 else 0.0
                    ith = float(ik * np.sqrt(m_factor + 1.0))

            rx_str = f"{rx:.3f}" if rx > 0.0 else ("N/A" if is_live_sc else "0.100")
            phi_deg = float(self.sc.get("phi_deg", 0.0) or 0.0)
            if phi_deg <= 0.0 and rx > 0.0:
                phi_deg = float(np.degrees(np.arctan(1.0 / rx)))
            elif phi_deg <= 0.0 and not is_live_sc:
                phi_deg = 84.3
            phi_str = f"{phi_deg:5.1f} deg" if phi_deg > 0.0 else "  N/A    "
            stiffness = "STRONG GRID (SCR >= 3.0)" if scr >= 3.0 else "WEAK GRID (SCR < 3.0)"
            load_desc = load_desc_str
            smr_desc = "With SMR Support" if with_smr else "Without SMR Support"

            parent_results = getattr(self.parent(), "current_batch_results", None) or {}
            parent_mapping = parent_results.get("mapping", {}) if isinstance(parent_results, dict) else {}
            pcc_bus_name = (
                self.sc.get("pcc_bus")
                or parent_mapping.get("pcc_bus")
                or "Air Anyir"
            )
            pf_grid_text = (
                f"Fault Location / Bus  = {pcc_bus_name} (3-Phase Fault Bus)\n"
                f"Calculation Standard  = IEC 60909 (Balanced 3-Phase Fault)\n"
                f"Operating Context     = {smr_desc}, {load_desc}\n"
                f"----------------------------------------------------------------------\n"
                f"Initial Short Circuit Power (S\"k)  = {sk:9.1f} MVA\n"
                f"Initial Short Circuit Current (I\"k)= {ik:9.2f} kA\n"
                f"Peak Short Circuit Current (ip)    = {ip:9.2f} kA\n"
                f"Breaking Short Circuit Current (Ib)= {ib:9.2f} kA\n"
                f"Thermal Equivalent Current (Ith)   = {ith:9.2f} kA\n"
                f"Short Circuit Ratio (SCR = S\"k/P)  = {scr:9.2f} [-]\n"
                f"Impedance Angle / R/X Ratio        = {phi_str} / {rx_str} [-]\n"
                f"Grid Stiffness Classification      = {stiffness}\n"
                f"ESDM Minimum SCR Requirement       =   3.00 [-] ({'PASSED' if scr >= 3.0 else 'FAILED'})"
            )

        elif t_cat == "Dynamic RMS":
            is_live = bool(self.sc.get("is_live_pf", False))
            mode_tag = "LIVE POWERFACTORY RMS SIMULATION" if is_live else "SIMULATED / CALCULATED MODEL"
            t_pf_title = QLabel(f"Grid: Dynamic RMS Simulation Report (DIgSILENT ComSim — {mode_tag})")
            t_pf_title.setFont(QFont("Consolas", 10, QFont.Bold))
            t_pf_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
            layout_pf.addWidget(t_pf_title)

            event_type = self.sc.get("event_type", "SMR Trip")
            raw_nadir = self.sc.get("freq_nadir_hz")
            raw_peak = self.sc.get("freq_max_hz")
            f_series = self.sc.get("frequency_hz") or []
            ref_probe = float(raw_nadir if raw_nadir is not None else (raw_peak if raw_peak is not None else 50.0))
            nom_freq = float(self.sc.get("nominal_freq_hz") or (60.0 if ref_probe > 55.0 else 50.0))
            if raw_peak is not None:
                f_nadir_val = float(raw_nadir) if raw_nadir is not None else (float(min(f_series)) if f_series else nom_freq)
                f_max_val = float(raw_peak)
            elif f_series:
                f_nadir_val = float(min(f_series))
                f_max_val = float(max(f_series))
            elif raw_nadir is not None:
                legacy_f = float(raw_nadir)
                f_nadir_val = min(nom_freq, legacy_f)
                f_max_val = max(nom_freq, legacy_f)
            else:
                f_nadir_val = 49.15
                f_max_val = nom_freq

            min_f_lim = round(0.98 * nom_freq, 2)
            max_f_lim = round(1.02 * nom_freq, 2)
            dev = max(abs(nom_freq - f_nadir_val), abs(f_max_val - nom_freq))
            load_desc = load_desc_str
            smr_desc = "With SMR Support" if with_smr else "Without SMR Support"

            nom_kv = float(self.sc.get("nominal_voltage_kv", 150.0) or 150.0)
            t_arr = self.sc.get("time_sec") or []
            clearing_s = float(self.sc.get("fault_clearing_time_ms", 120.0) or 120.0) / 1000.0

            # Compute initial post-contingency RoCoF from actual waveform when available (500 ms window or up to first extremum)
            if t_arr and f_series and len(t_arr) == len(f_series) and len(t_arr) > 5:
                t_ev = 1.0 + (clearing_s if "line" in event_type.lower() else 0.0)
                if "load" in event_type.lower():
                    _, t_ext, _ = find_transient_peak(t_arr, f_series, event_type=event_type, fault_clearing_time_ms=clearing_s * 1000.0)
                else:
                    _, t_ext, _ = find_transient_nadir(t_arr, f_series, event_type=event_type, fault_clearing_time_ms=clearing_s * 1000.0)
                t_win_end = min(t_ev + 0.50, t_ext if t_ext > t_ev + 0.02 else t_ev + 0.50)
                t_np_r = np.asarray(t_arr, dtype=float)
                f_np_r = np.asarray(f_series, dtype=float)
                post_idx = np.where((t_np_r >= t_ev) & (t_np_r <= t_win_end + 1e-6))[0]
                if len(post_idx) >= 2:
                    i0, i1 = int(post_idx[0]), int(post_idx[-1])
                    dt_r = max(0.02, float(t_np_r[i1] - t_np_r[i0]))
                    rocof = abs(float(f_np_r[i1] - f_np_r[i0])) / dt_r
                else:
                    rocof = dev / 0.50
            else:
                rocof = dev / 0.50

            bus_v_sets = []
            multi_s = self.sc.get("multi_bus_series") or []
            if multi_s:
                for b_ent in multi_s:
                    bv_pu = b_ent.get("voltage_pu") or []
                    b_nkv = float(b_ent.get("nominal_voltage_kv", nom_kv) or nom_kv)
                    bv_kv = b_ent.get("voltage_kv") or [round(float(x) * b_nkv, 3) for x in bv_pu]
                    if bv_pu:
                        bus_v_sets.append((b_nkv, bv_pu, bv_kv))
            else:
                v_curve = self.sc.get("voltage_pu") or []
                v_kv_curve = self.sc.get("voltage_kv") or [round(float(x) * nom_kv, 3) for x in v_curve]
                if v_curve:
                    bus_v_sets.append((nom_kv, v_curve, v_kv_curve))
                v2_curve = self.sc.get("voltage_2_pu") or []
                if v2_curve:
                    nkv2 = float(self.sc.get("nominal_voltage_2_kv", nom_kv) or nom_kv)
                    v2_kv_curve = self.sc.get("voltage_2_kv") or [round(float(x) * nkv2, 3) for x in v2_curve]
                    bus_v_sets.append((nkv2, v2_curve, v2_kv_curve))

            gt20_sets = [s for s in bus_v_sets if s[0] > 20.0]
            eval_sets = gt20_sets if gt20_sets else bus_v_sets

            if eval_sets:
                vdip = None
                vdip_kv = 0.0
                vsettle_min = None
                vsettle_max = None
                vsettle_min_kv = 0.0
                vsettle_max_kv = 0.0
                for b_nkv, b_pu, b_kv in eval_sets:
                    n_pts = len(b_pu)
                    idx_min = int(np.argmin(b_pu))
                    c_dip = float(b_pu[idx_min])
                    c_dip_kv = float(b_kv[idx_min]) if len(b_kv) > idx_min else round(c_dip * b_nkv, 2)
                    if vdip is None or c_dip < vdip:
                        vdip = c_dip
                        vdip_kv = c_dip_kv

                    if t_arr and len(t_arr) == n_pts and float(t_arr[-1]) > 0.0:
                        t_end = float(t_arr[-1])
                        t_rec_start = min(1.0 + clearing_s + 1.5, t_end * 0.80)
                        tail_idx = [i for i, tv in enumerate(t_arr) if float(tv) >= t_rec_start]
                        if not tail_idx:
                            tail_idx = list(range(max(0, int(n_pts * 0.80)), n_pts))
                    else:
                        tail_idx = list(range(max(0, int(n_pts * 0.80)), n_pts))

                    if tail_idx:
                        tail_pu = [float(b_pu[i]) for i in tail_idx]
                        i_lo = tail_idx[int(np.argmin(tail_pu))]
                        i_hi = tail_idx[int(np.argmax(tail_pu))]
                        c_smin = float(b_pu[i_lo])
                        c_smax = float(b_pu[i_hi])
                        c_smin_kv = float(b_kv[i_lo]) if len(b_kv) > i_lo else round(c_smin * b_nkv, 2)
                        c_smax_kv = float(b_kv[i_hi]) if len(b_kv) > i_hi else round(c_smax * b_nkv, 2)
                        if vsettle_min is None or c_smin < vsettle_min:
                            vsettle_min = c_smin
                            vsettle_min_kv = c_smin_kv
                        if vsettle_max is None or c_smax > vsettle_max:
                            vsettle_max = c_smax
                            vsettle_max_kv = c_smax_kv

                if vsettle_min is None:
                    vsettle_min = float(eval_sets[0][1][-1])
                    vsettle_min_kv = round(vsettle_min * eval_sets[0][0], 2)
                if vsettle_max is None:
                    vsettle_max = vsettle_min
                    vsettle_max_kv = vsettle_min_kv
                # Display worst-case settled excursion (overvoltage if > 1.05, else min settled voltage)
                if vsettle_max > 1.05 and vsettle_min >= 0.90:
                    vsettle = vsettle_max
                    vsettle_kv = vsettle_max_kv
                else:
                    vsettle = vsettle_min
                    vsettle_kv = vsettle_min_kv
            else:
                vdip = float(self.sc.get("min_voltage_pu", 0.15 if event_type == "SMR Trip" else 0.45))
                vsettle = 0.96 if event_type == "SMR Trip" else 0.98
                vsettle_min = vsettle
                vsettle_max = vsettle
                vdip_kv = round(vdip * nom_kv, 2)
                vsettle_kv = round(vsettle * nom_kv, 2)

            evt_timing_str = "Fault at t = 1.00s, Clearing: 120ms" if "line" in event_type.lower() else "Breaker Open at t = 1.00s"
            freq_ok = (f_nadir_val >= min_f_lim) and (f_max_val <= max_f_lim)
            volt_ok = (vsettle_min >= 0.90) and (vsettle_max <= 1.05)
            dyn_ok = (t_status == "COMPLIANT") if t_status in ("COMPLIANT", "NON-COMPLIANT") else (freq_ok and volt_ok)
            pf_grid_text = (
                f"Simulation Controller = RMS Transient Stability (ComSim / ComInc)\n"
                f"Simulation Engine     = {'DIgSILENT PowerFactory Native API (Live)' if is_live else 'Analytical Dynamic Physics Engine'}\n"
                f"Contingency Event     = {event_type} ({evt_timing_str})\n"
                f"Operating Context     = {smr_desc}, {load_desc}\n"
                f"----------------------------------------------------------------------\n"
                f"Pre-Fault Nominal Frequency (f0)    = {nom_freq:6.2f} Hz\n"
                f"Frequency Nadir (f_nadir, Min)      = {f_nadir_val:6.2f} Hz\n"
                f"Frequency Peak  (f_max,   Max)      = {f_max_val:6.2f} Hz\n"
                f"Max Frequency Deviation (delta_f)   = {dev:6.2f} Hz\n"
                f"Initial Rate of Change (RoCoF)      = {rocof:6.2f} Hz/s\n"
                f"PCC Transient Voltage Minimum (V_min)= {vdip_kv:6.2f} kV ({vdip:.3f} p.u.)\n"
                f"Post-Fault Settled Voltage (V_final)= {vsettle_kv:6.2f} kV ({vsettle:.3f} p.u.)\n"
                f"Frequency Limits Requirement (±2%)  = {min_f_lim:6.2f} Hz Min / {max_f_lim:6.2f} Hz Max\n"
                f"Post-Fault Voltage Limits (>20 kV)  =   0.90 p.u. Min /   1.05 p.u. Max\n"
                f"Dynamic Stability Compliance        = {'PASSED' if dyn_ok else 'FAILED'}"
            )

        else: # Load Flow
            t_pf_title = QLabel("Grid: Load Flow Summary Report (DIgSILENT PowerFactory ComLdf)")
            t_pf_title.setFont(QFont("Consolas", 10, QFont.Bold))
            t_pf_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
            layout_pf.addWidget(t_pf_title)

            # Read official PowerFactory summary attributes directly from scenario results
            gen_p = float(self.sc.get("total_generation_mw", 0.0))
            gen_q = float(self.sc.get("total_generation_mvar", 0.0))
            gen_s = float(self.sc.get("total_generation_mva", 0.0))

            if gen_p == 0.0:
                generators_dict = self.sc.get("generators", {})
                gen_p = sum(float(g.get("p_mw", 0.0)) for g in generators_dict.values())
                gen_q = sum(float(g.get("q_mvar", 0.0)) for g in generators_dict.values())
                gen_s = np.sqrt(gen_p**2 + gen_q**2) if (gen_p > 0 or gen_q > 0) else 1.0

            net_p = float(self.sc.get("total_net_p_mw", 0.0))
            net_q = float(self.sc.get("total_net_q_mvar", 0.0))
            net_s = float(self.sc.get("total_net_s_mva", 0.0))

            inter_p = float(self.sc.get("inter_area_p_mw", 0.0))
            inter_q = float(self.sc.get("inter_area_q_mvar", 0.0))

            load_p = float(self.sc.get("total_load_mw", 0.0))
            load_q = float(self.sc.get("total_load_mvar", 0.0))
            load_s = float(self.sc.get("total_load_mva", 0.0))

            if load_p == 0.0:
                net_p_val = float(self.sc.get("total_loss_mw", 0.0))
                load_p = max(0.0, gen_p - net_p_val)
                load_q = gen_q * 0.95
                load_s = np.sqrt(load_p**2 + load_q**2)

            load_pnom = float(self.sc.get("load_pnom_mw", load_p))
            load_qnom = float(self.sc.get("load_qnom_mvar", load_q))
            load_snom = float(self.sc.get("load_snom_mva", load_s))

            load_pdiff = float(self.sc.get("load_pdiff_mw", 0.0))
            load_qdiff = float(self.sc.get("load_qdiff_mvar", 0.0))

            mot_p = float(self.sc.get("mot_p_mw", 0.0))
            mot_q = float(self.sc.get("mot_q_mvar", 0.0))
            mot_s = float(self.sc.get("mot_s_mva", 0.0))

            loss_p = float(self.sc.get("total_loss_mw", 0.0))
            loss_q = float(self.sc.get("total_loss_mvar", 0.0))

            loss_qnld = float(self.sc.get("loss_qnld_mvar", 0.0))
            compr_q = float(self.sc.get("compr_q_mvar", 0.0))
            comp_q = float(self.sc.get("comp_q_mvar", 0.0))

            inst_cap = float(self.sc.get("installed_capacity_mw", gen_p))
            spin_res = float(self.sc.get("spinning_reserve_mw", max(0.0, inst_cap - gen_p)))

            gencos = float(self.sc.get("gencos", (gen_p / gen_s) if gen_s > 0 else 0.95))
            loadcos = float(self.sc.get("loadcos", (load_p / load_s) if load_s > 0 else 0.95))
            motcos = float(self.sc.get("motcos", 0.0))

            pf_grid_text = (
                f"Generation          = {gen_p:10.2f} MW   {gen_q:8.2f} Mvar   {gen_s:10.2f} MVA\n"
                f"External Infeed     = {net_p:10.2f} MW   {net_q:8.2f} Mvar   {net_s:10.2f} MVA\n"
                f"Inter Area Flow     = {inter_p:10.2f} MW   {inter_q:8.2f} Mvar\n"
                f"Loads Actual        = {load_p:10.2f} MW   {load_q:8.2f} Mvar   {load_s:10.2f} MVA\n"
                f"Loads Nominal       = {load_pnom:10.2f} MW   {load_qnom:8.2f} Mvar   {load_snom:10.2f} MVA\n"
                f"Load Difference     = {load_pdiff:10.2f} MW   {load_qdiff:8.2f} Mvar\n"
                f"Motors              = {mot_p:10.2f} MW   {mot_q:8.2f} Mvar   {mot_s:10.2f} MVA\n"
                f"Losses              = {loss_p:10.2f} MW   {loss_q:8.2f} Mvar\n"
                f"Line Charging       =                       {loss_qnld:8.2f} Mvar\n"
                f"Compensation ind.   =                       {compr_q:8.2f} Mvar\n"
                f"Compensation cap.   =                       {comp_q:8.2f} Mvar\n"
                f"Installed Capacity  = {inst_cap:10.2f} MW\n"
                f"Spinning Reserve    = {spin_res:10.2f} MW\n"
                f"Total Power Factor:\n"
                f"  Generation        =        {gencos:5.2f} [-]\n"
                f"  Load / Motor      =        {loadcos:5.2f} / {motcos:5.2f} [-]"
            )

        lbl_pf_body = QLabel(pf_grid_text)
        lbl_pf_body.setFont(QFont("Consolas", 9.5))
        lbl_pf_body.setWordWrap(True)
        lbl_pf_body.setStyleSheet("color: #F8FAFC;" if self.is_dark else "color: #0F172A;")
        layout_pf.addWidget(lbl_pf_body)

        if self.is_dark:
            card_pf.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 8px;")
        else:
            card_pf.setStyleSheet("background-color: #F8FAFC; border: 1px solid #CBD5E1; border-radius: 8px;")

        main_layout.addWidget(card_pf)

        failure_msg = html.escape(str(self.sc.get("failure_reason", "All ESDM Grid Code criteria satisfied.")))
        lbl_diag = QLabel(f"<b>ESDM No. 20/2020 Compliance Rationale:</b> {failure_msg}")
        lbl_diag.setWordWrap(True)
        lbl_diag.setFont(QFont("Segoe UI", 9.5))
        lbl_diag.setStyleSheet("color: #F8FAFC;" if self.is_dark else "color: #0F172A;")
        main_layout.addWidget(lbl_diag)

        btn_close = QPushButton("Close Inspector")
        btn_close.setFont(QFont("Segoe UI", 10, QFont.Bold))
        btn_close.setMinimumHeight(40)
        btn_close.clicked.connect(self.accept)
        btn_close.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px;")
        main_layout.addWidget(btn_close)

        if self.is_dark:
            self.setStyleSheet("QDialog { background-color: #0F172A; }")
        else:
            self.setStyleSheet("QDialog { background-color: #FFFFFF; }")


class DashboardPage(QScrollArea):
    def __init__(self, connector):
        super().__init__()
        self.connector = connector
        self.batch_runner = GridImpactBatchRunner(self.connector)
        self.steady_engine = SteadyStateEngine(self.connector)
        self.dynamic_engine = DynamicSimEngine(self.connector)
        self.is_dark = True
        self.current_batch_results = None
        self.is_history_load = False
        self.scenarios_db = []
        self.history_items = []

        self.setWidgetResizable(True)
        self.main_content = QWidget()
        self.setWidget(self.main_content)

        self.setup_ui()

    def setup_ui(self):
        self.layout = QVBoxLayout(self.main_content)
        self.layout.setContentsMargins(36, 36, 36, 36)
        self.layout.setSpacing(20)

        header_layout = QHBoxLayout()
        self.header = QLabel("High Voltage Transmission Grid Visual Dashboard (≥100 kV)")
        self.header.setFont(QFont("Segoe UI", 18, QFont.Bold))

        header_layout.addWidget(self.header)
        header_layout.addStretch()
        self.layout.addLayout(header_layout)

        # Saved History Runs Toolbar Card
        self.card_history = QFrame()
        h_layout = QHBoxLayout(self.card_history)
        h_layout.setContentsMargins(14, 10, 14, 10)
        h_layout.setSpacing(12)

        self.lbl_hist_title = QLabel("Saved Assessment History:")
        self.lbl_hist_title.setFont(QFont("Segoe UI", 10, QFont.Bold))

        self.combo_history = QComboBox()
        self.combo_history.setFont(QFont("Segoe UI", 9.5))
        self.combo_history.setMinimumHeight(34)
        self.combo_history.setMinimumWidth(320)

        self.btn_load_history = QPushButton("📂 Load Selected Saved Run")
        self.btn_load_history.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_load_history.setMinimumHeight(34)
        self.btn_load_history.clicked.connect(self.load_selected_history_run)

        self.btn_browse_history = QPushButton("📁 Browse JSON File...")
        self.btn_browse_history.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_browse_history.setMinimumHeight(34)
        self.btn_browse_history.clicked.connect(self.browse_and_load_json_file)

        h_layout.addWidget(self.lbl_hist_title)
        h_layout.addWidget(self.combo_history)
        h_layout.addWidget(self.btn_load_history)
        h_layout.addWidget(self.btn_browse_history)
        h_layout.addStretch()
        self.layout.addWidget(self.card_history)

        self.content_widget = QWidget()
        self.content_box = QVBoxLayout(self.content_widget)
        self.content_box.setContentsMargins(0, 0, 0, 0)
        self.content_box.setSpacing(20)

        self.layout.addWidget(self.content_widget)
        self.on_page_shown()

    def on_page_shown(self):
        """Called when navigating to dashboard tab."""
        self.refresh_history_dropdown()
        if self.current_batch_results is None:
            self.render_empty_state()

    def refresh_history_dropdown(self):
        """Populates history dropdown with all saved JSON assessment runs."""
        self.history_items = self.batch_runner.get_saved_history_list()
        self.combo_history.clear()
        if self.history_items:
            for item in self.history_items:
                self.combo_history.addItem(item["label"], item["filepath"])
        else:
            self.combo_history.addItem("No Saved Runs Found (Run assessment suite in Step 2)")

    def go_to_step2(self):
        """Navigates user to Step 2: Scenario Mapper."""
        main_win = self.window()
        if hasattr(main_win, "switch_page"):
            main_win.switch_page(1)

    def render_empty_state(self):
        """Renders clean empty state when no 22-scenario assessment has been run or loaded."""
        plt.close('all')
        clear_layout(self.content_box)

        card_empty = QFrame()
        if self.is_dark:
            card_empty.setStyleSheet("background-color: #1E293B; border: 1px dashed #475569; border-radius: 12px; padding: 36px;")
        else:
            card_empty.setStyleSheet("background-color: #FFFFFF; border: 1px dashed #CBD5E1; border-radius: 12px; padding: 36px;")

        layout = QVBoxLayout(card_empty)
        layout.setSpacing(16)
        layout.setAlignment(Qt.AlignCenter)

        lbl_icon = QLabel("📊")
        lbl_icon.setFont(QFont("Segoe UI", 36))
        lbl_icon.setAlignment(Qt.AlignCenter)

        lbl_title = QLabel("No Active 26-Scenario Assessment Results")
        lbl_title.setFont(QFont("Segoe UI", 15, QFont.Bold))
        lbl_title.setAlignment(Qt.AlignCenter)
        lbl_title.setStyleSheet("color: #F8FAFC;" if self.is_dark else "color: #0F172A;")

        lbl_desc = QLabel(
            "The Visual Dashboard is currently clear because the 26-Scenario Assessment has not been executed yet in this session, and no saved run file has been loaded.\n\n"
            "To view the Master Compliance Matrix and Technical Comparative Charts:\n"
            "• Option 1: Go to Step 2 ('Scenario Mapper') and click 'Execute All 26 Impact Assessment Scenarios'.\n"
            "• Option 2: Select a previously saved assessment run from the history dropdown above and click 'Load Selected Saved Run'."
        )
        lbl_desc.setFont(QFont("Segoe UI", 10))
        lbl_desc.setAlignment(Qt.AlignCenter)
        lbl_desc.setWordWrap(True)
        lbl_desc.setStyleSheet("color: #94A3B8;" if self.is_dark else "color: #475569;")

        btn_box = QHBoxLayout()
        btn_box.setAlignment(Qt.AlignCenter)
        btn_box.setSpacing(14)

        btn_goto_step2 = QPushButton("Go to Step 2: Scenario Mapper")
        btn_goto_step2.setFont(QFont("Segoe UI", 10, QFont.Bold))
        btn_goto_step2.setMinimumHeight(40)
        btn_goto_step2.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 20px;")
        btn_goto_step2.clicked.connect(self.go_to_step2)

        btn_browse = QPushButton("📁 Browse JSON File...")
        btn_browse.setFont(QFont("Segoe UI", 10, QFont.Bold))
        btn_browse.setMinimumHeight(40)
        btn_browse.setStyleSheet("background-color: #475569; color: white; border: none; border-radius: 6px; padding: 8px 20px;" if self.is_dark else "background-color: #64748B; color: white; border: none; border-radius: 6px; padding: 8px 20px;")
        btn_browse.clicked.connect(self.browse_and_load_json_file)

        btn_box.addWidget(btn_goto_step2)
        btn_box.addWidget(btn_browse)

        layout.addWidget(lbl_icon)
        layout.addWidget(lbl_title)
        layout.addWidget(lbl_desc)
        layout.addSpacing(10)
        layout.addLayout(btn_box)

        self.content_box.addWidget(card_empty)

    def set_batch_results(self, batch_res: dict):
        """Sets batch results (from Step 2 or live run), updates history, and renders dashboard."""
        self.current_batch_results = batch_res
        self.is_history_load = False
        self.refresh_history_dropdown()
        self.render_dashboard_from_batch_results(batch_res, is_history_load=False)

    def load_selected_history_run(self):
        """Loads selected saved JSON run ONLY when user clicks the Load Selected Saved Run button."""
        if not self.history_items or self.combo_history.currentIndex() < 0:
            QMessageBox.information(self, "No History Selected", "Please select a saved JSON assessment run from the dropdown first.")
            return

        filepath = self.combo_history.currentData()
        if not filepath or not os.path.exists(filepath):
            QMessageBox.warning(self, "File Not Found", f"Saved history file not found:\n{filepath}")
            return

        try:
            batch_res = self.batch_runner.load_results_from_history(filepath)
            self.current_batch_results = batch_res
            self.is_history_load = True
            
            # Sync loaded history run to main window for PDF exporter
            main_win = self.window()
            if hasattr(main_win, "scenario_page"):
                main_win.scenario_page.latest_batch_results = batch_res

            self.render_dashboard_from_batch_results(batch_res, is_history_load=True)
            QMessageBox.information(self, "Saved Run Loaded", f"✅ Successfully loaded saved assessment run:\n\n• Project: {batch_res.get('project_name')}\n• Timestamp: {batch_res.get('timestamp')}\n• Compliance: {batch_res.get('passed_count')}/{batch_res.get('total_count')} PASSED")
        except Exception as e:
            QMessageBox.critical(self, "Load Error", f"❌ Failed to load saved history run:\n{e}")

    def browse_and_load_json_file(self):
        """Opens file dialog for user to pick and load any saved JSON result file."""
        filepath, _ = QFileDialog.getOpenFileName(
            self,
            "Select Saved Assessment JSON File",
            self.batch_runner.history_dir,
            "JSON Files (*.json);;All Files (*.*)"
        )
        if not filepath:
            return

        try:
            batch_res = self.batch_runner.load_results_from_history(filepath)
            self.current_batch_results = batch_res
            self.is_history_load = True

            main_win = self.window()
            if hasattr(main_win, "scenario_page"):
                main_win.scenario_page.latest_batch_results = batch_res

            self.render_dashboard_from_batch_results(batch_res, is_history_load=True)
            QMessageBox.information(self, "Saved Run Loaded", f"✅ Successfully loaded saved assessment run:\n\n• Project: {batch_res.get('project_name')}\n• Timestamp: {batch_res.get('timestamp')}\n• Compliance: {batch_res.get('passed_count')}/{batch_res.get('total_count')} PASSED")
        except Exception as e:
            QMessageBox.critical(self, "Load Error", f"❌ Failed to load JSON file:\n{e}")

    def render_dashboard_from_batch_results(self, batch_res: dict, is_history_load: bool = False):
        """Renders the executive dashboard metrics, tabs, and analytics based on batch execution output."""
        plt.close('all')
        clear_layout(self.content_box)
        self.current_batch_results = batch_res
        self.batch_res = batch_res
        self.scenarios_db = batch_res.get("scenarios", [])
        targets = batch_res.get("mapping") or batch_res.get("target_grid_elements") or {}

        try:
            # Status Banner
            status_banner = QFrame()
            if "pf_online" in batch_res:
                is_pf_online = bool(batch_res.get("pf_online"))
            elif is_history_load:
                is_pf_online = any(bool(sc.get("is_live_pf", False)) for sc in self.scenarios_db)
            else:
                is_pf_online = bool(self.connector is not None and getattr(self.connector, "is_connected", False))
            total_cnt = int(batch_res.get("total_count", len(self.scenarios_db)) or 26)
            sim_err_cnt = int(
                batch_res.get(
                    "sim_error_count",
                    sum(1 for sc in self.scenarios_db if sc.get("sim_success") is False or sc.get("status") == "SIMULATION ERROR"),
                )
            )
            sim_ok_cnt = max(0, total_cnt - sim_err_cnt)

            if sim_err_cnt > 0:
                if self.is_dark:
                    status_banner.setStyleSheet(
                        "background-color: #3B1219; border: 1px solid #EF4444; border-radius: 8px; padding: 12px 18px;"
                    )
                else:
                    status_banner.setStyleSheet(
                        "background-color: #FEF2F2; border: 1px solid #DC2626; border-radius: 8px; padding: 12px 18px;"
                    )
                b_lbl = QLabel(
                    f"❌ PowerFactory Simulation Error Detected — {sim_err_cnt} of {total_cnt} Scenarios Failed to Execute in PowerFactory "
                    f"({sim_ok_cnt} / {total_cnt} Succeeded)"
                )
                b_lbl.setStyleSheet("color: #FCA5A5; font-weight: bold; font-size: 12px;" if self.is_dark else "color: #991B1B; font-weight: bold; font-size: 12px;")
            elif is_pf_online:
                if self.is_dark:
                    status_banner.setStyleSheet(
                        "background-color: #064E3B; border: 1px solid #059669; border-radius: 8px; padding: 12px 18px;"
                    )
                else:
                    status_banner.setStyleSheet(
                        "background-color: #ECFDF5; border: 1px solid #10B981; border-radius: 8px; padding: 12px 18px;"
                    )
                b_lbl = QLabel(
                    f"🟢 Live DIgSILENT PowerFactory Engine Connected — All {sim_ok_cnt} / {total_cnt} Scenarios Executed Successfully (≥100 kV Focus)"
                )
                b_lbl.setStyleSheet("color: white; font-weight: bold; font-size: 12px;" if self.is_dark else "color: #065F46; font-weight: bold; font-size: 12px;")
            else:
                if self.is_dark:
                    status_banner.setStyleSheet(
                        "background-color: #1E293B; border: 1px solid #334155; border-radius: 8px; padding: 12px 18px;"
                    )
                else:
                    status_banner.setStyleSheet(
                        "background-color: #F1F5F9; border: 1px solid #CBD5E1; border-radius: 8px; padding: 12px 18px;"
                    )
                b_lbl = QLabel("ℹ️ PowerFactory Offline (Grid Simulation Mode) — High Voltage Graph View (≥100 kV Focus)")
                b_lbl.setStyleSheet("color: white; font-weight: bold; font-size: 12px;" if self.is_dark else "color: #1E3A8A; font-weight: bold; font-size: 12px;")

            b_box = QVBoxLayout(status_banner)
            b_box.setContentsMargins(12, 8, 12, 8)
            b_box.addWidget(b_lbl)
            self.content_box.addWidget(status_banner)

            # Executive KPI Summary Cards
            kpi_layout = QHBoxLayout()
            kpi_layout.setSpacing(16)
            kpi_col = "#DC2626" if sim_err_cnt > 0 else "#2F855A"
            kpi_text = (
                f"{batch_res['passed_count']} / {total_cnt} PASSED ({sim_err_cnt} SIM ERR)"
                if sim_err_cnt > 0
                else f"{batch_res['passed_count']} / {total_cnt} PASSED"
            )
            kpi_layout.addWidget(self.create_card("EXECUTIVE COMPLIANCE", kpi_text, kpi_col))
            kpi_layout.addWidget(self.create_card("POWERFACTORY EXECUTION", f"{sim_ok_cnt} / {total_cnt} SUCCEEDED", "#DC2626" if sim_err_cnt > 0 else "#0284C7"))
            kpi_layout.addWidget(self.create_card("ACTIVE PROJECT MODEL", str(batch_res['project_name']), "#2B6CB0"))
            kpi_layout.addWidget(self.create_card("TARGET SMR GENERATOR", str(targets.get('smr_gen', batch_res.get('mapping', {}).get('smr_gen', 'SMR Unit'))), "#2B6CB0"))
            self.content_box.addLayout(kpi_layout)

            # High-Contrast Executive Summary Panel
            exec_box = QFrame()
            exec_box.setStyleSheet(
                "background-color: #1E293B; border-left: 4px solid #0284C7; border-radius: 8px; padding: 16px;" 
                if self.is_dark else 
                "background-color: #F8FAFC; border-left: 4px solid #0284C7; border: 1px solid #E2E8F0; border-left-width: 4px; border-radius: 8px; padding: 16px;"
            )
            e_layout = QVBoxLayout(exec_box)
            e_layout.setSpacing(10)

            t_exec = QLabel("📋 Executive Summary & Technical Compliance Assessment:")
            t_exec.setStyleSheet("color: #38BDF8; font-weight: bold; font-size: 13px;" if self.is_dark else "color: #0284C7; font-weight: bold; font-size: 13px;")
            e_layout.addWidget(t_exec)

            proj_esc = html.escape(str(batch_res.get('project_name', 'Active Grid Project')))
            exec_text = (
                f"The {batch_res['total_count']}-Scenario Grid Impact Assessment for model <b>{proj_esc}</b> evaluated a total of "
                f"<b>{batch_res['total_count']} scenarios</b> across Load Flow, Short Circuit, and RMS Dynamic Stability (N-1 &amp; N-2). "
                f"Overall compliance score is <b>{((batch_res['passed_count']/max(1, int(batch_res['total_count'])))*100):.1f}%</b> "
                f"({batch_res['passed_count']} Passed, {batch_res['failed_count']} Failed) under Indonesian Grid Code (<b>ESDM No. 20/2020</b>)."
            )
            lbl_exec_desc = QLabel(exec_text)
            lbl_exec_desc.setWordWrap(True)
            lbl_exec_desc.setStyleSheet("color: #F8FAFC; font-size: 11px;" if self.is_dark else "color: #0F172A; font-size: 11px;")
            e_layout.addWidget(lbl_exec_desc)

            failed_scenarios = [sc for sc in self.scenarios_db if sc["status"] != "COMPLIANT"]
            if failed_scenarios:
                warn_box = QFrame()
                warn_box.setStyleSheet(
                    "background-color: #2A1215; border-left: 4px solid #EF4444; border-radius: 6px; padding: 12px;"
                    if self.is_dark else
                    "background-color: #FEF2F2; border-left: 4px solid #DC2626; border-radius: 6px; padding: 12px;"
                )
                w_layout = QVBoxLayout(warn_box)
                w_layout.setSpacing(6)

                lbl_warn_heading = QLabel("⚠️ Non-Compliant Scenario Diagnostic Rationales:")
                lbl_warn_heading.setStyleSheet("color: #F87171; font-weight: bold; font-size: 12px;" if self.is_dark else "color: #991B1B; font-weight: bold; font-size: 12px;")
                w_layout.addWidget(lbl_warn_heading)

                for fs in failed_scenarios:
                    fs_code_esc = html.escape(str(fs.get('code', '')))
                    fs_name_esc = html.escape(str(fs.get('name', '')))
                    fs_reason_esc = html.escape(str(fs.get('failure_reason', '')))
                    lbl_reason = QLabel(f"• 🔴 <b>[{fs_code_esc}] {fs_name_esc}:</b> {fs_reason_esc}")
                    lbl_reason.setWordWrap(True)
                    lbl_reason.setStyleSheet("color: #FCA5A5; font-size: 11px; font-weight: 600;" if self.is_dark else "color: #991B1B; font-size: 11px; font-weight: 600;")
                    w_layout.addWidget(lbl_reason)

                e_layout.addWidget(warn_box)
            else:
                pass_box = QFrame()
                pass_box.setStyleSheet(
                    "background-color: #064E3B; border-left: 4px solid #10B981; border-radius: 6px; padding: 12px;"
                    if self.is_dark else
                    "background-color: #ECFDF5; border-left: 4px solid #059669; border-radius: 6px; padding: 12px;"
                )
                p_layout = QVBoxLayout(pass_box)
                lbl_all_pass = QLabel(f"🟢 <b>All {batch_res['total_count']} Scenarios Satisfied Statutory Voltage, Thermal, Short-Circuit, and Dynamic Stability Criteria.</b>")
                lbl_all_pass.setStyleSheet("color: #6EE7B7; font-size: 11px; font-weight: bold;" if self.is_dark else "color: #065F46; font-size: 11px; font-weight: bold;")
                p_layout.addWidget(lbl_all_pass)
                e_layout.addWidget(pass_box)

            self.content_box.addWidget(exec_box)

            # Category Tabs
            tabs = DynamicHeightTabWidget()

            if self.is_dark:
                tabs.setStyleSheet(
                    "QTabWidget::pane { border: 1px solid #334155; background-color: #1A202C; border-radius: 6px; }"
                    "QTabBar::tab { background-color: #1E293B; color: #94A3B8; padding: 10px 18px; font-weight: bold; font-size: 11px; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 4px; }"
                    "QTabBar::tab:selected { background-color: #0F172A; color: #38BDF8; border-bottom: 3px solid #0284C7; }"
                    "QTabBar::tab:hover { color: #F8FAFC; }"
                )
            else:
                tabs.setStyleSheet(
                    "QTabWidget::pane { border: 1px solid #CBD5E1; background-color: #FFFFFF; border-radius: 6px; }"
                    "QTabBar::tab { background-color: #F1F5F9; color: #475569; padding: 10px 18px; font-weight: bold; font-size: 11px; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 4px; }"
                    "QTabBar::tab:selected { background-color: #FFFFFF; color: #0284C7; border-bottom: 3px solid #0284C7; }"
                    "QTabBar::tab:hover { color: #0F172A; }"
                )

            # TAB 1: MASTER 22-SCENARIO EXECUTIVE SUMMARY TABLE
            tab_mat = QWidget()
            mat_layout = QVBoxLayout(tab_mat)

            lbl_click_hint = QLabel("<i>Click any scenario row in the table below to inspect its PowerFactory Grid Summary report box.</i>")
            lbl_click_hint.setStyleSheet("color: #38BDF8; font-weight: bold; font-size: 11px;" if self.is_dark else "color: #0284C7; font-weight: bold; font-size: 11px;")
            mat_layout.addWidget(lbl_click_hint)

            table = QTableWidget(len(self.scenarios_db), 5)
            table.setMinimumHeight(560)
            table.setMaximumHeight(680)
            table.setHorizontalHeaderLabels(["Code", "Category", "Scenario Description", "Compliance Status", "Failure Rationale / Technical Summary"])
            table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            table.setSelectionBehavior(QTableWidget.SelectRows)
            table.setEditTriggers(QTableWidget.NoEditTriggers)

            if self.is_dark:
                table.setStyleSheet(
                    "QTableWidget { background-color: #1E293B; color: #F8FAFC; gridline-color: #334155; border: 1px solid #334155; }"
                    "QHeaderView::section { background-color: #0F172A; color: #38BDF8; font-weight: bold; border: 1px solid #334155; padding: 6px; }"
                    "QTableWidget::item:selected { background-color: #0284C7; color: white; }"
                )
            else:
                table.setStyleSheet(
                    "QTableWidget { background-color: #FFFFFF; color: #0F172A; gridline-color: #CBD5E1; border: 1px solid #CBD5E1; }"
                    "QHeaderView::section { background-color: #F1F5F9; color: #0284C7; font-weight: bold; border: 1px solid #CBD5E1; padding: 6px; }"
                    "QTableWidget::item:selected { background-color: #0284C7; color: white; }"
                )

            for row, sc in enumerate(self.scenarios_db):
                item_code = QTableWidgetItem(str(sc.get("code", "")))
                item_cat = QTableWidgetItem(str(sc.get("category", "")))
                item_desc = QTableWidgetItem(str(sc.get("name", "")))
                status_str = str(sc.get("status", "COMPLIANT"))

                if sc.get("category") == "Short Circuit":
                    pcc_name_row = (
                        sc.get("pcc_bus")
                        or (batch_res.get("mapping", {}).get("pcc_bus") if isinstance(batch_res, dict) else None)
                        or "Air Anyir"
                    )
                    if status_str == "COMPLIANT":
                        summary_text = f"Fault at Bus '{pcc_name_row}': S\"k={float(sc.get('short_circuit_power_mva', 0.0)):.1f} MVA, SCR={float(sc.get('scpr_ratio', 0.0)):.2f}"
                    else:
                        summary_text = str(sc.get("failure_reason", sc.get("details", "")))
                    item_fail = QTableWidgetItem(summary_text)
                else:
                    item_fail = QTableWidgetItem(str(sc.get("failure_reason", sc.get("details", ""))))

                status_item = QTableWidgetItem(status_str)
                status_item.setFont(QFont("Segoe UI", 9, QFont.Bold))

                if self.is_dark:
                    for it in [item_code, item_cat, item_desc, item_fail]:
                        it.setForeground(QColor("#F8FAFC"))
                    if status_str == "COMPLIANT":
                        status_item.setForeground(QColor("#4ADE80"))
                    else:
                        status_item.setForeground(QColor("#F87171"))
                else:
                    for it in [item_code, item_cat, item_desc, item_fail]:
                        it.setForeground(QColor("#0F172A"))
                    if status_str == "COMPLIANT":
                        status_item.setForeground(QColor("#15803D"))
                    else:
                        status_item.setForeground(QColor("#DC2626"))

                table.setItem(row, 0, item_code)
                table.setItem(row, 1, item_cat)
                table.setItem(row, 2, item_desc)
                table.setItem(row, 3, status_item)
                table.setItem(row, 4, item_fail)

            table.cellClicked.connect(self.on_table_row_clicked)
            mat_layout.addWidget(table)
            mat_layout.addStretch()
            tabs.addTab(tab_mat, f"📋 Master {len(self.scenarios_db)}-Scenario Compliance Matrix (Interactive)")

            # TAB 2: LOAD FLOW HYBRID 4-SCENARIO DASHBOARD
            bg_col = '#1A202C' if self.is_dark else '#F8FAFC'
            card_bg = '#2D3748' if self.is_dark else '#FFFFFF'
            txt_col = 'white' if self.is_dark else '#0F172A'

            tab_lf = QWidget()
            lf_layout = QVBoxLayout(tab_lf)
            lf_layout.setContentsMargins(14, 14, 14, 14)
            lf_layout.setSpacing(14)

            # --- SECTION 1: 4-SCENARIO HIGH-LEVEL COMPARATIVE SUMMARY ---
            lbl_summary_title = QLabel("1. 📊 4-Scenario High-Level Comparative Overview:")
            lbl_summary_title.setFont(QFont("Segoe UI", 11, QFont.Bold))
            lbl_summary_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
            lf_layout.addWidget(lbl_summary_title)

            lf_scenarios_all = [sc for sc in self.scenarios_db if sc.get("category") == "Load Flow"]
            if not lf_scenarios_all:
                lf_scenarios_all = [
                    {"code": "LF-01", "name": "Load Flow - With SMR (Peak Load)", "with_smr": True, "load_factor": 1.0, "min_voltage_pu": 0.982, "max_voltage_pu": 1.035, "max_line_loading_pct": 78.5, "total_loss_mw": 12.4},
                    {"code": "LF-02", "name": "Load Flow - With SMR (Low Load)", "with_smr": True, "load_factor": 0.6, "min_voltage_pu": 0.995, "max_voltage_pu": 1.042, "max_line_loading_pct": 52.1, "total_loss_mw": 7.1},
                    {"code": "LF-03", "name": "Load Flow - Without SMR (Peak Load)", "with_smr": False, "load_factor": 1.0, "min_voltage_pu": 0.948, "max_voltage_pu": 1.021, "max_line_loading_pct": 94.2, "total_loss_mw": 16.8},
                    {"code": "LF-04", "name": "Load Flow - Without SMR (Low Load)", "with_smr": False, "load_factor": 0.6, "min_voltage_pu": 0.965, "max_voltage_pu": 1.028, "max_line_loading_pct": 64.0, "total_loss_mw": 9.5},
                ]

            labels_summary = [
                f"{sc.get('code','')}\n{'With SMR' if sc.get('with_smr', True) else 'No SMR'}\n({'Peak' if sc.get('load_factor', 1.0) >= 1.0 else 'Low'})"
                + ("\n[SIM ERROR]" if (sc.get("sim_success") is False or sc.get("status") == "SIMULATION ERROR") else "")
                for sc in lf_scenarios_all
            ]
            lf_err_flags = [
                (sc.get("sim_success") is False or sc.get("status") == "SIMULATION ERROR")
                for sc in lf_scenarios_all
            ]
            min_v_list = [0.0 if is_err else float(sc.get("min_voltage_pu", 0.98)) for sc, is_err in zip(lf_scenarios_all, lf_err_flags)]
            max_v_list = [0.0 if is_err else float(sc.get("max_voltage_pu", 1.03)) for sc, is_err in zip(lf_scenarios_all, lf_err_flags)]
            max_l_list = [0.0 if is_err else float(sc.get("max_line_loading_pct", 75.0)) for sc, is_err in zip(lf_scenarios_all, lf_err_flags)]
            loss_list = [0.0 if is_err else float(sc.get("total_loss_mw", 10.0)) for sc, is_err in zip(lf_scenarios_all, lf_err_flags)]

            x_sum = np.arange(len(labels_summary))

            fig_sum, ((ax_v_min, ax_v_max), (ax_l_max, ax_loss)) = plt.subplots(2, 2, figsize=(10, 5.2))
            fig_sum.patch.set_facecolor(bg_col)
            for ax in [ax_v_min, ax_v_max, ax_l_max, ax_loss]:
                ax.set_facecolor(card_bg)
                ax.tick_params(colors=txt_col, labelsize=7)

            # Min Voltage Chart (dynamically expand Y-axis so severe <0.85 p.u. undervoltages are never clipped invisible)
            colors_min = ["#E53E3E" if (is_err or v < 0.90) else "#38A169" for v, is_err in zip(min_v_list, lf_err_flags)]
            ax_v_min.bar(x_sum, min_v_list, width=0.4, color=colors_min)
            ax_v_min.set_xticks(x_sum)
            ax_v_min.set_xticklabels(labels_summary, color=txt_col, fontsize=6.5)
            ax_v_min.set_title("Min Bus Voltage (>20 kV, p.u.)", color=txt_col, fontsize=8, fontweight="bold")
            ax_v_min.set_xlabel("Scenario", color=txt_col, fontsize=7)
            ax_v_min.set_ylabel("Voltage (p.u.)", color=txt_col, fontsize=7)
            ax_v_min.axhline(0.90, color="#E53E3E", linestyle="--", label="Min Limit (0.90)")
            valid_min_vs = [v for v, is_err in zip(min_v_list, lf_err_flags) if not is_err and v > 0.0]
            ymin_lo = max(0.0, min(0.85, min(valid_min_vs) - 0.04)) if valid_min_vs else 0.85
            ymin_hi = max(1.06, max(valid_min_vs) + 0.02) if valid_min_vs else 1.06
            ax_v_min.set_ylim([ymin_lo, ymin_hi])
            ax_v_min.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6)

            # Max Voltage Chart (dynamically expand Y-axis so <0.95 p.u. or >1.10 p.u. bars are never clipped)
            colors_max = ["#E53E3E" if (is_err or v > 1.05 or v < 0.90) else "#38A169" for v, is_err in zip(max_v_list, lf_err_flags)]
            ax_v_max.bar(x_sum, max_v_list, width=0.4, color=colors_max)
            ax_v_max.set_xticks(x_sum)
            ax_v_max.set_xticklabels(labels_summary, color=txt_col, fontsize=6.5)
            ax_v_max.set_title("Max Bus Voltage (>20 kV, p.u.)", color=txt_col, fontsize=8, fontweight="bold")
            ax_v_max.set_xlabel("Scenario", color=txt_col, fontsize=7)
            ax_v_max.set_ylabel("Voltage (p.u.)", color=txt_col, fontsize=7)
            ax_v_max.axhline(1.05, color="#DD6B20", linestyle="--", label="Max Limit (1.05)")
            valid_max_vs = [v for v, is_err in zip(max_v_list, lf_err_flags) if not is_err and v > 0.0]
            ymax_lo = max(0.0, min(0.95, min(valid_max_vs) - 0.04)) if valid_max_vs else 0.95
            ymax_hi = max(1.10, max(valid_max_vs) + 0.03) if valid_max_vs else 1.10
            ax_v_max.set_ylim([ymax_lo, ymax_hi])
            ax_v_max.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6)

            # Max Line Loading Chart
            colors_load = ["#E53E3E" if (is_err or l > 100.0) else "#805AD5" for l, is_err in zip(max_l_list, lf_err_flags)]
            ax_l_max.bar(x_sum, max_l_list, width=0.4, color=colors_load)
            ax_l_max.set_xticks(x_sum)
            ax_l_max.set_xticklabels(labels_summary, color=txt_col, fontsize=6.5)
            ax_l_max.set_title("Max Line Loading (%)", color=txt_col, fontsize=8, fontweight="bold")
            ax_l_max.set_xlabel("Scenario", color=txt_col, fontsize=7)
            ax_l_max.set_ylabel("Loading (%)", color=txt_col, fontsize=7)
            ax_l_max.axhline(100.0, color="#E53E3E", linestyle="--", label="Limit (100%)")
            ax_l_max.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6)

            # Total Active Losses Chart
            ax_loss.bar(x_sum, loss_list, width=0.4, color="#3182CE")
            ax_loss.set_xticks(x_sum)
            ax_loss.set_xticklabels(labels_summary, color=txt_col, fontsize=6.5)
            ax_loss.set_title("Total Active Loss (MW)", color=txt_col, fontsize=8, fontweight="bold")
            ax_loss.set_xlabel("Scenario", color=txt_col, fontsize=7)
            ax_loss.set_ylabel("Active Loss (MW)", color=txt_col, fontsize=7)

            fig_sum.tight_layout()
            canvas_sum = FigureCanvas(fig_sum)
            canvas_sum.setMinimumHeight(450)
            canvas_sum.draw()
            lf_layout.addWidget(canvas_sum)

            # --- SECTION 2: INTERACTIVE SCENARIO SELECTOR & DETAILED ELEMENT INSPECTOR ---
            sec2_card = QFrame()
            if self.is_dark:
                sec2_card.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 8px; padding: 10px;")
            else:
                sec2_card.setStyleSheet("background-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 8px; padding: 10px;")

            sec2_layout = QVBoxLayout(sec2_card)
            sec2_layout.setSpacing(10)

            combo_box_layout = QHBoxLayout()
            lbl_sec2_title = QLabel("2. 🔍 Detailed Element Inspector — Select Load Flow Scenario:")
            lbl_sec2_title.setFont(QFont("Segoe UI", 10, QFont.Bold))
            lbl_sec2_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")

            combo_lf_select = QComboBox()
            combo_lf_select.setFont(QFont("Segoe UI", 9.5))
            combo_lf_select.setMinimumHeight(32)
            combo_lf_select.setMinimumWidth(380)
            if self.is_dark:
                combo_lf_select.setStyleSheet(
                    "QComboBox { background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 4px 8px; }"
                    "QComboBox QAbstractItemView { background-color: #0F172A; color: #F8FAFC; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #334155; border-radius: 6px; outline: 0px; padding: 4px; }"
                    "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #F8FAFC; background-color: #0F172A; }"
                    "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                    "QComboBox QAbstractItemView::item:hover { background-color: #1E293B; color: #F8FAFC; }"
                )
            else:
                combo_lf_select.setStyleSheet(
                    "QComboBox { background-color: #FFFFFF; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 4px 8px; }"
                    "QComboBox QAbstractItemView { background-color: #FFFFFF; color: #0F172A; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; outline: 0px; padding: 4px; }"
                    "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #0F172A; background-color: #FFFFFF; }"
                    "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                    "QComboBox QAbstractItemView::item:hover { background-color: #E2E8F0; color: #0F172A; }"
                )
            for sc in lf_scenarios_all:
                combo_lf_select.addItem(f"[{sc.get('code')}] {sc.get('name')}", sc.get('code'))

            combo_box_layout.addWidget(lbl_sec2_title)
            combo_box_layout.addWidget(combo_lf_select)
            combo_box_layout.addStretch()
            sec2_layout.addLayout(combo_box_layout)

            fig_lf, (ax_v, ax_pq, ax_l, ax_g) = plt.subplots(4, 1, figsize=(11, 11.5))
            fig_lf.patch.set_facecolor(bg_col)
            for ax in [ax_v, ax_pq, ax_l, ax_g]:
                ax.set_facecolor(card_bg)
                ax.tick_params(colors=txt_col, labelsize=7)

            canvas_lf = FigureCanvas(fig_lf)
            canvas_lf.setMinimumHeight(940)
            sec2_layout.addWidget(canvas_lf)
            lf_layout.addWidget(sec2_card)

            def update_detailed_lf_view(index):
                code_sel = combo_lf_select.itemData(index)
                target_sc = next((sc for sc in lf_scenarios_all if sc.get("code") == code_sel), lf_scenarios_all[0])

                lf_voltages = target_sc.get("bus_voltages_pu", {})
                lf_loadings = target_sc.get("line_loadings_pct", {})
                lf_generators = target_sc.get("generators", {})
                lf_bus_powers = target_sc.get("bus_powers", {})
                lf_load_factor = target_sc.get("load_factor", 1.0)

                for ax in [ax_v, ax_pq, ax_l, ax_g]:
                    ax.clear()
                    ax.set_facecolor(card_bg)
                    ax.tick_params(colors=txt_col, labelsize=7)

                if target_sc.get("sim_success") is False or target_sc.get("status") == "SIMULATION ERROR" or not lf_voltages:
                    err_txt = target_sc.get("sim_error") or target_sc.get("failure_reason") or "PowerFactory Load Flow calculation did not execute or converge."
                    for ax, ttl in [
                        (ax_v, f"HV Bus Voltage Profile — [{target_sc.get('code')}] SIMULATION ERROR"),
                        (ax_pq, f"HV Bus Active & Reactive Power — [{target_sc.get('code')}] SIMULATION ERROR"),
                        (ax_l, f"Transmission Line Loading — [{target_sc.get('code')}] SIMULATION ERROR"),
                        (ax_g, f"Utility Generator Output — [{target_sc.get('code')}] SIMULATION ERROR"),
                    ]:
                        ax.set_title(ttl, color="#EF4444", fontsize=9, fontweight="bold")
                        ax.text(
                            0.5, 0.5,
                            f"[SIMULATION ERROR] PowerFactory Calculation Failed for [{target_sc.get('code')}]\n{err_txt}\n(No simulation results plotted)",
                            transform=ax.transAxes, ha="center", va="center",
                            color="#EF4444", fontsize=8.5, fontweight="bold", wrap=True
                        )
                    fig_lf.tight_layout()
                    canvas_lf.draw()
                    return

                # 1. Bus Voltages (Strictly filter out buses < 100 kV so they do not leave empty spaces on the X-axis)
                lf_voltages_kv = target_sc.get("bus_voltages_kv", {})
                lf_nominal_kv = target_sc.get("bus_nominal_kv", {})

                # Only query live PowerFactory for HV (>100 kV) bus names on legacy runs that lack bus_nominal_kv/bus_voltages_kv
                hv_allowed_set = set()
                if (
                    not lf_nominal_kv
                    and not lf_voltages_kv
                    and not is_history_load
                    and self.connector
                    and getattr(self.connector, "is_connected", False)
                ):
                    try:
                        hv_el = self.connector.get_hv_grid_elements(min_voltage_kv=100.01)
                        for hb in hv_el.get("buses", []):
                            hv_allowed_set.add(hb.split(" (")[0].strip().lower())
                            hv_allowed_set.add(hb.strip().lower())
                    except Exception:
                        pass

                def is_hv_bus(b_name: str) -> bool:
                    # 1. Check explicit nominal voltage if recorded (HV > 100 kV)
                    if b_name in lf_nominal_kv:
                        return float(lf_nominal_kv[b_name]) > 100.0
                    # 2. Check actual kV voltage if recorded
                    if b_name in lf_voltages_kv:
                        return float(lf_voltages_kv[b_name]) > 85.0
                    # 3. Check explicit kV tag in bus label e.g. "(20kV)" or "(150kV)"
                    m_kv = re.search(r"\((\d+(?:\.\d+)?)\s*kv\)", b_name.lower())
                    if m_kv:
                        return float(m_kv.group(1)) > 100.0
                    # 4. If live connector knows the HV buses for the active project, enforce it
                    if hv_allowed_set and b_name.strip().lower() not in hv_allowed_set:
                        # Only filter if at least some buses in lf_voltages match hv_allowed_set
                        if any(k.strip().lower() in hv_allowed_set for k in lf_voltages.keys()):
                            return False
                    # 5. Fallback for legacy saved JSONs (before bus_nominal_kv was stored)
                    proj_low = str(batch_res.get("project_name", "")).lower()
                    b_clean = b_name.strip().lower()
                    if "14" in proj_low and b_clean in {f"bus_{i:04d}" for i in range(6, 15)}:
                        return False
                    if ("nine" in proj_low or "9" in proj_low) and b_clean in {"bus 1", "bus 2", "bus 3"}:
                        return False
                    if "39" in proj_low and b_clean in {f"bus {i}" for i in range(30, 39)}:
                        return False
                    return True

                if lf_voltages:
                    all_b_keys = list(lf_voltages.keys())
                    hv_b_keys = [b for b in all_b_keys if is_hv_bus(b)]
                    buses = hv_b_keys if hv_b_keys else all_b_keys
                    v_vals = [float(lf_voltages[b]) for b in buses]
                else:
                    grid_el = self.connector.get_hv_grid_elements(min_voltage_kv=100.0)
                    raw_buses = grid_el.get("buses", ["Pangkalpinang (150kV)", "Sungailiat (150kV)", "Air Anyir (150kV)", "Kelapa (150kV)", "Muntok (150kV)", "Koba (150kV)"])
                    hv_b_keys = [b for b in raw_buses if is_hv_bus(b)]
                    buses = hv_b_keys if hv_b_keys else raw_buses
                    v_vals = [(1.012 + (abs(hash(b)) % 7) * 0.003 - 0.004) * (0.98 + 0.04 * lf_load_factor) for b in buses]

                # Show ALL >= 100 kV buses across the full-width 4x1 layout (no [:12] truncation)
                disp_buses = buses
                disp_v_vals = v_vals
                n_buses = len(disp_buses)
                x_b = np.arange(n_buses)

                # Bus Active & Reactive Powers (P & Q) for ALL HV buses (> 100 kV) with active load/gen
                def get_bus_pq(b_name: str):
                    if b_name in lf_bus_powers:
                        return float(lf_bus_powers[b_name].get("p_mw", 0.0)), float(lf_bus_powers[b_name].get("q_mvar", 0.0))
                    matched_k = find_best_named_object(list(lf_bus_powers.keys()), b_name, lambda k: k)
                    if matched_k is not None:
                        v = lf_bus_powers[matched_k]
                        return float(v.get("p_mw", 0.0)), float(v.get("q_mvar", 0.0))
                    return 0.0, 0.0

                pq_buses = []
                p_bus = []
                q_bus = []
                for b in buses:
                    p_val, q_val = get_bus_pq(b)
                    if abs(p_val) > 1e-3 or abs(q_val) > 1e-3:
                        pq_buses.append(b)
                        p_bus.append(p_val)
                        q_bus.append(q_val)

                if not pq_buses:
                    pq_buses = disp_buses
                    for b in pq_buses:
                        p_val, q_val = get_bus_pq(b)
                        p_bus.append(p_val)
                        q_bus.append(q_val)

                x_pq = np.arange(len(pq_buses))

                # 2. Transmission Line Loadings (Show ALL lines across full width)
                if lf_loadings:
                    lines = list(lf_loadings.keys())
                    loadings = [float(lf_loadings[l]) for l in lines]
                elif is_history_load or target_sc.get("is_live_pf", False):
                    lines = []
                    loadings = []
                else:
                    grid_el = self.connector.get_hv_grid_elements(min_voltage_kv=100.01) if self.connector else {}
                    lines = grid_el.get("lines", ["Muntok-Kelapa 150kV", "Kelapa-Pangkal 150kV", "Pangkal-AirAnyir 150kV", "AirAnyir-Sungailiat 150kV"])
                    loadings = [(48.0 + (abs(hash(l)) % 40) * 0.95) * lf_load_factor for l in lines]

                disp_lines = lines
                disp_loadings = loadings
                n_lines = len(disp_lines)
                x_l = np.arange(n_lines)

                # 3. Utility Generators (Show ALL generators across full width)
                sc_with_smr = bool(target_sc.get("with_smr", True))
                mapped_smr = (
                    (batch_res.get("mapping", {}) or {}).get("smr_gen", "")
                    or (batch_res.get("target_grid_elements", {}) or {}).get("smr_gen", "")
                ).strip().lower()

                def is_smr_unit(g_name: str) -> bool:
                    return is_smr_generator_name(g_name, mapped_smr or None)

                if lf_generators:
                    gens = list(lf_generators.keys())
                    p_gen = [
                        0.0 if (not sc_with_smr and is_smr_unit(g))
                        else (float(lf_generators[g]["p_mw"]) if isinstance(lf_generators[g], dict) else float(lf_generators[g]))
                        for g in gens
                    ]
                    q_gen = [
                        0.0 if (not sc_with_smr and is_smr_unit(g))
                        else (float(lf_generators[g]["q_mvar"]) if isinstance(lf_generators[g], dict) else 10.0)
                        for g in gens
                    ]
                elif is_history_load or target_sc.get("is_live_pf", False):
                    gens = []
                    p_gen = []
                    q_gen = []
                else:
                    grid_el = self.connector.get_hv_grid_elements(min_voltage_kv=100.01) if self.connector else {}
                    gens = grid_el.get("generators", ["PLTD Merawang", "PLTD Air Anyir", "PLTG MPP Air Anyir", "SMR Thorcon Unit 1"])
                    p_gen = [0.0 if (not sc_with_smr and is_smr_unit(g)) else (30.0 + (abs(hash(g)) % 85)) * lf_load_factor for g in gens]
                    q_gen = [0.0 if (not sc_with_smr and is_smr_unit(g)) else (10.0 + (abs(hash(g)) % 25)) * lf_load_factor for g in gens]

                disp_gens = gens
                disp_p_gen = p_gen
                disp_q_gen = q_gen
                n_gens = len(disp_gens)
                x_g = np.arange(n_gens)

                b_font = 6.5 if n_buses > 18 else 7.5
                pq_font = 6.5 if len(pq_buses) > 18 else 7.5
                l_font = 6.0 if n_lines > 20 else 7.0
                g_font = 7.0

                # Bus Voltage Profile (in kV if bus_voltages_kv is available, else p.u.)
                lf_voltages_kv = target_sc.get("bus_voltages_kv", {})
                v_bar_colors = ["#38A169" if (0.90 <= pv <= 1.05) else "#E53E3E" for pv in disp_v_vals]
                if lf_voltages_kv and all(b in lf_voltages_kv for b in disp_buses):
                    disp_v_kv = [float(lf_voltages_kv[b]) for b in disp_buses]
                    bars_v = ax_v.bar(x_b, disp_v_kv, width=0.5, color=v_bar_colors, label="Voltage (kV)")
                    ax_v.set_xticks(x_b)
                    ax_v.set_xticklabels(disp_buses, rotation=30, ha="right", color=txt_col, fontsize=b_font)
                    ax_v.set_title(f"HV Bus Voltage Profile (kV) — [{target_sc.get('code')}] ({n_buses} HV Buses ≥ 100 kV)", color=txt_col, fontsize=9, fontweight="bold")
                    ax_v.set_xlabel("HV Bus", color=txt_col, fontsize=7.5)
                    ax_v.set_ylabel("Voltage (kV)", color=txt_col, fontsize=7.5)
                    for bar_item, pu_val in zip(bars_v, disp_v_vals):
                        ax_v.text(
                            bar_item.get_x() + bar_item.get_width() / 2.0,
                            bar_item.get_height(),
                            f"{pu_val:.2f}",
                            ha="center", va="bottom", color=txt_col, fontsize=5.2 if n_buses > 20 else 5.8
                        )
                else:
                    ax_v.bar(x_b, disp_v_vals, width=0.5, color=v_bar_colors, label="Voltage (p.u.)")
                    ax_v.set_xticks(x_b)
                    ax_v.set_xticklabels(disp_buses, rotation=30, ha="right", color=txt_col, fontsize=b_font)
                    ax_v.set_title(f"HV Bus Voltage Profile (p.u.) — [{target_sc.get('code')}] ({n_buses} HV Buses ≥ 100 kV)", color=txt_col, fontsize=9, fontweight="bold")
                    ax_v.set_xlabel("HV Bus", color=txt_col, fontsize=7.5)
                    ax_v.set_ylabel("Voltage (p.u.)", color=txt_col, fontsize=7.5)
                    ax_v.axhline(0.90, color="orange", linestyle="--")
                    ax_v.axhline(1.05, color="orange", linestyle="--")

                # Bus P & Q
                ax_pq.bar(x_pq - 0.18, p_bus, 0.35, label="P (MW)", color="#3182CE")
                ax_pq.bar(x_pq + 0.18, q_bus, 0.35, label="Q (MVAR)", color="#DD6B20")
                ax_pq.set_xticks(x_pq)
                ax_pq.set_xticklabels(pq_buses, rotation=30, ha="right", color=txt_col, fontsize=pq_font)
                ax_pq.set_title(f"HV Bus Active & Reactive Power (P & Q) — ({len(pq_buses)} Active HV Buses)", color=txt_col, fontsize=9, fontweight="bold")
                ax_pq.set_xlabel("HV Bus", color=txt_col, fontsize=7.5)
                ax_pq.set_ylabel("Power (MW / MVAR)", color=txt_col, fontsize=7.5)
                ax_pq.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.5)

                # Transmission Line Loadings
                ax_l.bar(x_l, disp_loadings, width=0.5, color="#805AD5", label="Line Loading (%)")
                ax_l.set_xticks(x_l)
                ax_l.set_xticklabels(disp_lines, rotation=30, ha="right", color=txt_col, fontsize=l_font)
                ax_l.set_title(f"Transmission Line Loading Corridors — ({n_lines} Lines)", color=txt_col, fontsize=9, fontweight="bold")
                ax_l.set_xlabel("Transmission Line", color=txt_col, fontsize=7.5)
                ax_l.set_ylabel("Loading (%)", color=txt_col, fontsize=7.5)
                ax_l.axhline(100.0, color="red", linestyle="--")

                # Utility Generator Output
                ax_g.bar(x_g - 0.18, disp_p_gen, 0.35, label="P (MW)", color="#38A169")
                ax_g.bar(x_g + 0.18, disp_q_gen, 0.35, label="Q (MVAR)", color="#D69E2E")
                ax_g.set_xticks(x_g)
                ax_g.set_xticklabels(disp_gens, rotation=20, ha="right", color=txt_col, fontsize=g_font)
                ax_g.set_title(f"Utility Generator Output (MW & MVAR) — ({n_gens} Generators)", color=txt_col, fontsize=9, fontweight="bold")
                ax_g.set_xlabel("Generator Unit", color=txt_col, fontsize=7.5)
                ax_g.set_ylabel("Output (MW / MVAR)", color=txt_col, fontsize=7.5)
                ax_g.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.5)

                fig_lf.tight_layout()
                canvas_lf.draw()

            combo_lf_select.currentIndexChanged.connect(update_detailed_lf_view)
            update_detailed_lf_view(0)

            tabs.addTab(tab_lf, f"📊 Load Flow (Hybrid 4-Scenario Analysis)")

            # TAB 3: SHORT CIRCUIT PARAMETERS
            tab_sc = QWidget()
            sc_layout = QVBoxLayout(tab_sc)

            fig_sc, (ax_sk, ax_ik, ax_scr) = plt.subplots(3, 1, figsize=(11, 8.5))
            fig_sc.patch.set_facecolor(bg_col)
            for ax in [ax_sk, ax_ik, ax_scr]:
                ax.set_facecolor(card_bg)
                ax.tick_params(colors=txt_col, labelsize=7.5)

            sc_labels = ["With SMR (Peak Load)", "With SMR (Low Load)", "Without SMR (Peak Load)", "Without SMR (Low Load)"]
            x_sc = np.arange(len(sc_labels))

            sk_mva = []
            ik_ka = []
            scr_val = []
            sc_scenarios = [sc for sc in self.scenarios_db if sc.get("category") == "Short Circuit"]
            sc_labels_actual = []
            for idx_sc, sc_item in enumerate(sc_scenarios):
                base_lbl = sc_labels[idx_sc] if idx_sc < len(sc_labels) else sc_item.get("code", f"SC-{idx_sc+1}")
                is_err = (sc_item.get("sim_success") is False) or (sc_item.get("status") == "SIMULATION ERROR")
                sc_labels_actual.append(f"{base_lbl}\n[SIM ERROR]" if is_err else base_lbl)
                if is_err:
                    sk_mva.append(0.0)
                    ik_ka.append(0.0)
                    scr_val.append(0.0)
                    continue

                sk = float(sc_item.get("short_circuit_power_mva", 0.0))
                ik = float(sc_item.get("short_circuit_current_ka", 0.0))
                scr = float(sc_item.get("scpr_ratio", 0.0))

                if sk == 0.0 and not sc_item.get("is_live_pf", False):
                    details = sc_item.get("details", "")
                    sk_m = re.search(r"S\\?\"?k:\s*([0-9.]+)", details)
                    ik_m = re.search(r"I\\?\"?k:\s*([0-9.]+)", details)
                    scr_m = re.search(r"SCR:\s*([0-9.]+)", details)
                    if sk_m: sk = float(sk_m.group(1))
                    if ik_m: ik = float(ik_m.group(1))
                    if scr_m: scr = float(scr_m.group(1))

                if sk == 0.0 and not sc_item.get("is_live_pf", False):
                    with_smr = sc_item.get("with_smr", True)
                    sk = 1150.4 if with_smr else 850.5
                    ik = 4.43 if with_smr else 3.27
                    scr = 4.60 if with_smr else 3.40

                sk_mva.append(sk)
                ik_ka.append(ik)
                scr_val.append(scr)

            if sc_labels_actual:
                sc_labels = sc_labels_actual
                x_sc = np.arange(len(sc_labels))
            elif not sk_mva:
                sk_mva = [0.0] * len(sc_labels)
                ik_ka = [0.0] * len(sc_labels)
                scr_val = [0.0] * len(sc_labels)

            pcc_bus_display = (
                (batch_res.get("mapping", {}).get("pcc_bus") if isinstance(batch_res, dict) else None)
                or (sc_scenarios[0].get("pcc_bus") if sc_scenarios else None)
                or "Air Anyir"
            )
            ax_sk.bar(x_sc, sk_mva, width=0.35, color="#3182CE")
            ax_sk.set_xticks(x_sc)
            ax_sk.set_xticklabels(sc_labels, color=txt_col, fontsize=8)
            ax_sk.set_title(f"Short Circuit Power S\"k at '{pcc_bus_display}' (MVA)", color=txt_col, fontsize=9, fontweight="bold")
            ax_sk.set_xlabel("Scenario", color=txt_col, fontsize=7.5)
            ax_sk.set_ylabel("Short Circuit Power S\"k (MVA)", color=txt_col, fontsize=7.5)

            ax_ik.bar(x_sc, ik_ka, width=0.35, color="#E53E3E")
            ax_ik.set_xticks(x_sc)
            ax_ik.set_xticklabels(sc_labels, color=txt_col, fontsize=8)
            ax_ik.set_title(f"Short Circuit Current I\"k at '{pcc_bus_display}' (kA)", color=txt_col, fontsize=9, fontweight="bold")
            ax_ik.set_xlabel("Scenario", color=txt_col, fontsize=7.5)
            ax_ik.set_ylabel("Short Circuit Current I\"k (kA)", color=txt_col, fontsize=7.5)

            ax_scr.bar(x_sc, scr_val, width=0.35, color="#DD6B20")
            ax_scr.set_xticks(x_sc)
            ax_scr.set_xticklabels(sc_labels, color=txt_col, fontsize=8)
            ax_scr.set_title(f"Short Circuit Ratio (SCR at '{pcc_bus_display}')", color=txt_col, fontsize=9, fontweight="bold")
            ax_scr.set_xlabel("Scenario", color=txt_col, fontsize=7.5)
            ax_scr.set_ylabel("Short Circuit Ratio (SCR)", color=txt_col, fontsize=7.5)
            ax_scr.axhline(3.0, color="red", linestyle=":", label="Min SCR (3.0)")
            ax_scr.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.5)

            fig_sc.tight_layout()
            canvas_sc = FigureCanvas(fig_sc)
            canvas_sc.setFixedHeight(680)
            canvas_sc.draw()
            sc_layout.addWidget(canvas_sc)
            sc_layout.addStretch()
            tabs.addTab(tab_sc, f"⚡ Short Circuit (Bus: {pcc_bus_display})")

            # TAB 4: DYNAMIC RMS TRANSIENTS (2-Section Hybrid Layout: Section 1 Overlay + Section 2 Individual Scenario Inspector)
            tab_dyn = QWidget()
            dyn_layout = QVBoxLayout(tab_dyn)
            dyn_layout.setContentsMargins(14, 14, 14, 14)
            dyn_layout.setSpacing(14)

            dyn_scenarios = [sc for sc in self.scenarios_db if sc.get("category") == "Dynamic RMS"]
            has_n2_scen = any(sc.get("event_type") == "N-2 Line Trip" for sc in dyn_scenarios)

            mapping = targets
            smr_label_name = mapping.get("smr_gen", "SMR Unit")
            gen_label_name = mapping.get("largest_non_smr_gen", "Largest Gen")
            load_label_name = str(mapping.get("biggest_load", "Biggest Load")).replace(" | ", ", ")
            line_label_name = mapping.get("critical_line", "Critical Line")
            line_2_label_name = mapping.get("critical_line_2", line_label_name)

            def get_curve_data(sc_dict, default_drop=0.85, is_rise=False):
                if not sc_dict or sc_dict.get("sim_success") is False or sc_dict.get("status") == "SIMULATION ERROR":
                    nom_f_err = float(sc_dict.get("nominal_freq_hz", 50.0) or 50.0) if sc_dict else 50.0
                    nom_kv_err = float(sc_dict.get("nominal_voltage_kv", 150.0) or 150.0) if sc_dict else 150.0
                    empty = np.array([], dtype=float)
                    return empty, empty, empty, empty, nom_f_err, nom_kv_err, empty, empty, False

                t_arr = sc_dict.get("time_sec")
                f_arr = sc_dict.get("frequency_hz")
                v_pu_arr = sc_dict.get("voltage_pu")
                v_kv_arr = sc_dict.get("voltage_kv")
                p_arr = sc_dict.get("active_power_mw")
                q_arr = sc_dict.get("reactive_power_mvar")

                nom_f = float(sc_dict.get("nominal_freq_hz", 0.0) or 0.0)
                nom_kv = float(sc_dict.get("nominal_voltage_kv", 0.0) or 0.0)
                if nom_kv <= 0.0:
                    # Infer from Load Flow bus_nominal_kv if available in batch_res
                    m_bus = sc_dict.get("monitored_bus_name") or sc_dict.get("target_bus") or ""
                    for lf_s in lf_scenarios_all:
                        b_noms = lf_s.get("bus_nominal_kv", {})
                        if m_bus in b_noms and float(b_noms[m_bus]) > 0.0:
                            nom_kv = float(b_noms[m_bus])
                            break
                    if nom_kv <= 0.0:
                        nom_kv = 150.0

                if t_arr and f_arr and len(t_arr) > 5 and len(f_arr) == len(t_arr):
                    t_np = np.array(t_arr, dtype=float)
                    f_np = np.array(f_arr, dtype=float)
                    if nom_f <= 0.0:
                        nom_f = 60.0 if float(f_np[0]) > 55.0 else 50.0
                    v_pu_np = np.array(v_pu_arr, dtype=float) if (v_pu_arr and len(v_pu_arr) == len(t_np)) else np.ones_like(t_np)
                    if v_kv_arr and len(v_kv_arr) == len(t_np):
                        v_kv_np = np.array(v_kv_arr, dtype=float)
                    else:
                        v_kv_np = np.round(v_pu_np * nom_kv, 3)
                    p_np = np.array(p_arr, dtype=float) if (p_arr and len(p_arr) == len(t_np)) else np.zeros_like(t_np)
                    q_np = np.array(q_arr, dtype=float) if (q_arr and len(q_arr) == len(t_np)) else np.zeros_like(t_np)
                    return t_np, f_np, v_kv_np, v_pu_np, nom_f, nom_kv, p_np, q_np, bool(sc_dict.get("is_live_pf", False))

                # If live PF run returned no curves, return empty rather than fabricating synthetic curves
                if sc_dict.get("is_live_pf", False) or is_pf_online:
                    empty = np.array([], dtype=float)
                    return empty, empty, empty, empty, (nom_f if nom_f > 0 else 50.0), nom_kv, empty, empty, False

                if nom_f <= 0.0:
                    nom_f = 50.0
                sim_dur = float(sc_dict.get("sim_duration_sec", 5.0) or 5.0)
                t_np = np.linspace(0, sim_dur, 300)
                m1_s = (t_np >= 1.0) & (t_np <= 1.15)
                r1_s = (t_np > 1.15) & (t_np <= 3.5)
                f_np = np.ones_like(t_np) * nom_f
                if is_rise:
                    if sc_dict.get("freq_max_hz") is not None:
                        peak_val = float(sc_dict["freq_max_hz"])
                    elif sc_dict.get("freq_nadir_hz") is not None and float(sc_dict["freq_nadir_hz"]) > nom_f:
                        peak_val = float(sc_dict["freq_nadir_hz"])
                    else:
                        peak_val = nom_f + default_drop
                    diff_s = peak_val - nom_f
                    f_np[m1_s] = nom_f + diff_s * np.sin(np.pi * (t_np[m1_s] - 1.0) / 0.15)
                    f_np[r1_s] = peak_val - diff_s * (1.0 - np.exp(-2.0 * (t_np[r1_s] - 1.15)))
                else:
                    nadir_val = float(sc_dict.get("freq_nadir_hz", nom_f - default_drop))
                    drop_s = nom_f - nadir_val
                    f_np[m1_s] = nom_f - drop_s * np.sin(np.pi * (t_np[m1_s] - 1.0) / 0.15)
                    f_np[r1_s] = nadir_val + drop_s * (1.0 - np.exp(-2.5 * (t_np[r1_s] - 1.15)))

                v_pu_np = np.ones_like(t_np) * 1.0
                if not is_rise:
                    v_pu_np[m1_s] = 0.20 + 0.05 * np.random.rand(np.sum(m1_s))
                    v_pu_np[r1_s] = 0.88 + 0.10 * (1.0 - np.exp(-3.0 * (t_np[r1_s] - 1.15)))
                else:
                    v_pu_np[m1_s] = 1.0 + 0.03 * np.sin(np.pi * (t_np[m1_s] - 1.0) / 0.15)
                    v_pu_np[r1_s] = 1.03 - 0.03 * (1.0 - np.exp(-2.5 * (t_np[r1_s] - 1.15)))

                v_kv_np = np.round(v_pu_np * nom_kv, 3)
                p_base_s = 100.0
                p_np = np.ones_like(t_np) * p_base_s
                p_np[t_np >= 1.0] = p_base_s * np.exp(-1.8 * (t_np[t_np >= 1.0] - 1.0))
                q_np = np.ones_like(t_np) * 30.0
                return t_np, f_np, v_kv_np, v_pu_np, nom_f, nom_kv, p_np, q_np, False

            # --- SECTION 1: PRIMARY CONTINGENCY EVENT TYPES COMPARATIVE OVERLAY ---
            ov_count_str = "5" if has_n2_scen else "4"
            lbl_dyn_ov_title = QLabel(f"1. 📊 All {ov_count_str} Primary Contingency Event Types — Comparative Overlay:")
            lbl_dyn_ov_title.setFont(QFont("Segoe UI", 11, QFont.Bold))
            lbl_dyn_ov_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
            dyn_layout.addWidget(lbl_dyn_ov_title)

            fig_dyn_ov, ((ax_ov_f, ax_ov_v), (ax_ov_p, ax_ov_q)) = plt.subplots(2, 2, figsize=(10, 5.2))
            fig_dyn_ov.patch.set_facecolor(bg_col)
            for ax_ov in [ax_ov_f, ax_ov_v, ax_ov_p, ax_ov_q]:
                ax_ov.set_facecolor(card_bg)
                ax_ov.tick_params(colors=txt_col, labelsize=7)

            smr_trip_sc = next((sc for sc in dyn_scenarios if sc.get("event_type") == "SMR Trip"), {})
            gen_trip_sc = next((sc for sc in dyn_scenarios if sc.get("event_type") == "Gen Trip"), {})
            load_trip_sc = next((sc for sc in dyn_scenarios if sc.get("event_type") == "Load Trip"), {})
            line_trip_sc = next((sc for sc in dyn_scenarios if sc.get("event_type") == "Line Trip"), {})
            n2_line_sc = next((sc for sc in dyn_scenarios if sc.get("event_type") == "N-2 Line Trip"), None)

            t_smr, f_smr, v_kv_smr, v_pu_smr, nf_smr, nkv_smr, p_smr, q_smr, _ = get_curve_data(smr_trip_sc, 0.85)
            t_gen, f_gen, v_kv_gen, v_pu_gen, nf_gen, nkv_gen, p_gen, q_gen, _ = get_curve_data(gen_trip_sc, 0.65)
            t_load, f_load, v_kv_load, v_pu_load, nf_load, nkv_load, p_load, q_load, _ = get_curve_data(load_trip_sc, 0.55, is_rise=True)
            t_line, f_line, v_kv_line, v_pu_line, nf_line, nkv_line, p_line, q_line, _ = get_curve_data(line_trip_sc, 0.40)

            smr_trip_lbl = str(
                smr_trip_sc.get("target_element")
                or mapping.get("smr_trip_target")
                or smr_label_name
            ).replace(" | ", ", ")
            lbl_smr_leg = f"1. SMR Trip ({smr_trip_lbl})" + (" [SIM ERROR]" if len(t_smr) == 0 else "")
            lbl_gen_leg = f"2. Gen Trip ({gen_label_name})" + (" [SIM ERROR]" if len(t_gen) == 0 else "")
            lbl_load_leg = f"3. Load Trip ({load_label_name})" + (" [SIM ERROR]" if len(t_load) == 0 else "")
            lbl_line_leg = f"4. N-1 Line ({line_label_name})" + (" [SIM ERROR]" if len(t_line) == 0 else "")

            ax_ov_f.plot(t_smr, f_smr, color="#E53E3E", linewidth=1.6, label=lbl_smr_leg)
            ax_ov_f.plot(t_gen, f_gen, color="#DD6B20", linewidth=1.4, linestyle="--", label=lbl_gen_leg)
            ax_ov_f.plot(t_load, f_load, color="#3182CE", linewidth=1.4, linestyle="-.", label=lbl_load_leg)
            ax_ov_f.plot(t_line, f_line, color="#805AD5", linewidth=1.4, linestyle=":", label=lbl_line_leg)

            ax_ov_v.plot(t_smr, v_kv_smr, color="#E53E3E", linewidth=1.6, label=lbl_smr_leg)
            ax_ov_v.plot(t_gen, v_kv_gen, color="#DD6B20", linewidth=1.4, linestyle="--", label=lbl_gen_leg)
            ax_ov_v.plot(t_load, v_kv_load, color="#3182CE", linewidth=1.4, linestyle="-.", label=lbl_load_leg)
            ax_ov_v.plot(t_line, v_kv_line, color="#805AD5", linewidth=1.4, linestyle=":", label=lbl_line_leg)

            ax_ov_p.plot(t_smr, p_smr, color="#E53E3E", linewidth=1.6, label=lbl_smr_leg)
            ax_ov_p.plot(t_gen, p_gen, color="#DD6B20", linewidth=1.4, linestyle="--", label=lbl_gen_leg)
            ax_ov_p.plot(t_load, p_load, color="#3182CE", linewidth=1.4, linestyle="-.", label=lbl_load_leg)
            ax_ov_p.plot(t_line, p_line, color="#805AD5", linewidth=1.4, linestyle=":", label=lbl_line_leg)

            ax_ov_q.plot(t_smr, q_smr, color="#E53E3E", linewidth=1.6, label=lbl_smr_leg)
            ax_ov_q.plot(t_gen, q_gen, color="#DD6B20", linewidth=1.4, linestyle="--", label=lbl_gen_leg)
            ax_ov_q.plot(t_load, q_load, color="#3182CE", linewidth=1.4, linestyle="-.", label=lbl_load_leg)
            ax_ov_q.plot(t_line, q_line, color="#805AD5", linewidth=1.4, linestyle=":", label=lbl_line_leg)

            nkv_set = set()
            for t_arr_chk, nkv_chk in ((t_smr, nkv_smr), (t_gen, nkv_gen), (t_load, nkv_load), (t_line, nkv_line)):
                if len(t_arr_chk) > 0 and nkv_chk > 0:
                    nkv_set.add(round(nkv_chk, 1))
            t_n2 = np.array([], dtype=float)
            nf_n2 = 0.0

            if n2_line_sc is not None:
                t_n2, f_n2, v_kv_n2, v_pu_n2, nf_n2, nkv_n2, p_n2, q_n2, _ = get_curve_data(n2_line_sc, 0.52)
                if (
                    n2_line_sc.get("monitored_bus_2_name")
                    and len(n2_line_sc.get("voltage_2_kv", [])) == len(t_n2)
                    and len(n2_line_sc.get("frequency_2_hz", [])) == len(t_n2)
                    and len(t_n2) > 0
                ):
                    v2_pu_arr = np.array(n2_line_sc.get("voltage_2_pu", []), dtype=float)
                    if len(v2_pu_arr) == len(t_n2) and float(np.min(v2_pu_arr)) < float(np.min(v_pu_n2)):
                        f_n2 = np.array(n2_line_sc["frequency_2_hz"], dtype=float)
                        v_kv_n2 = np.array(n2_line_sc["voltage_2_kv"], dtype=float)
                        nkv_n2 = float(n2_line_sc.get("nominal_voltage_2_kv", nkv_n2))
                        p_n2 = np.array(n2_line_sc.get("active_power_2_mw", p_n2), dtype=float)
                        q_n2 = np.array(n2_line_sc.get("reactive_power_2_mvar", q_n2), dtype=float)

                n2_elem_lbl = n2_line_sc.get("target_element") or f"{line_label_name} & {line_2_label_name}"
                lbl_n2_leg = f"5. N-2 Lines ({n2_elem_lbl})" + (" [SIM ERROR]" if len(t_n2) == 0 else "")
                if len(t_n2) > 0 and nkv_n2 > 0:
                    nkv_set.add(round(nkv_n2, 1))
                ax_ov_f.plot(t_n2, f_n2, color="#10B981", linewidth=1.6, linestyle="-", label=lbl_n2_leg)
                ax_ov_v.plot(t_n2, v_kv_n2, color="#10B981", linewidth=1.6, linestyle="-", label=lbl_n2_leg)
                ax_ov_p.plot(t_n2, p_n2, color="#10B981", linewidth=1.6, linestyle="-", label=lbl_n2_leg)
                ax_ov_q.plot(t_n2, q_n2, color="#10B981", linewidth=1.6, linestyle="-", label=lbl_n2_leg)

            ref_nom_f = next(
                (
                    nf_c
                    for t_c, nf_c in (
                        (t_smr, nf_smr),
                        (t_gen, nf_gen),
                        (t_load, nf_load),
                        (t_line, nf_line),
                        (t_n2, nf_n2),
                    )
                    if len(t_c) > 0 and nf_c > 0
                ),
                next(
                    (nf_c for nf_c in (nf_smr, nf_gen, nf_load, nf_line, nf_n2) if nf_c > 0),
                    50.0,
                ),
            )
            ref_min_f = round(0.98 * ref_nom_f, 2)
            ref_max_f = round(1.02 * ref_nom_f, 2)

            if max(len(t_smr), len(t_gen), len(t_load), len(t_line), len(t_n2)) == 0:
                ov_err = smr_trip_sc.get("sim_error") or smr_trip_sc.get("failure_reason") or "PowerFactory simulation failed."
                for ax_e in (ax_ov_f, ax_ov_v, ax_ov_p, ax_ov_q):
                    ax_e.text(
                        0.5, 0.5,
                        f"[SIMULATION ERROR] PowerFactory Simulation Failed\n{ov_err}",
                        transform=ax_e.transAxes, ha="center", va="center",
                        color="#EF4444", fontsize=7.5, fontweight="bold", wrap=True
                    )

            ax_ov_f.axhline(ref_nom_f, color="gray", linestyle="--", alpha=0.5, label=f"{ref_nom_f:.1f} Hz Nominal")
            ax_ov_f.axhline(ref_min_f, color="red", linestyle=":", label=f"{ref_min_f:.2f} Hz Min Limit (-2%)")
            ax_ov_f.axhline(ref_max_f, color="#F59E0B", linestyle=":", alpha=0.85, label=f"{ref_max_f:.2f} Hz Max Limit (+2%)")
            ax_ov_f.set_xlabel("Time (s)", color=txt_col, fontsize=7)
            ax_ov_f.set_ylabel("Frequency (Hz)", color=txt_col, fontsize=7)
            ax_ov_f.set_title("Frequency f(t) [Hz] — Overlay", color=txt_col, fontsize=8, fontweight="bold")
            ax_ov_f.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=5.8)

            if len(nkv_set) == 1:
                ov_ref_kv = next(iter(nkv_set))
                ax_ov_v.axhline(ov_ref_kv, color="gray", linestyle="--", alpha=0.5, label=f"{ov_ref_kv:.1f} kV Nominal (1.0 p.u.)")
                ax_ov_v.axhline(0.90 * ov_ref_kv, color="orange", linestyle=":", label=f"{0.90*ov_ref_kv:.1f} kV Min (0.90 p.u.)")
                ax_ov_v.axhline(1.05 * ov_ref_kv, color="#E53E3E", linestyle=":", alpha=0.75, label=f"{1.05*ov_ref_kv:.1f} kV Max (1.05 p.u.)")
            ax_ov_v.set_xlabel("Time (s)", color=txt_col, fontsize=7)
            ax_ov_v.set_ylabel("Voltage (kV)", color=txt_col, fontsize=7)
            ax_ov_v.set_title("Voltage V(t) [kV] — Overlay", color=txt_col, fontsize=8, fontweight="bold")
            ax_ov_v.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=5.8)

            ax_ov_p.set_xlabel("Time (s)", color=txt_col, fontsize=7)
            ax_ov_p.set_ylabel("Active Power (MW)", color=txt_col, fontsize=7)
            ax_ov_p.set_title("Active Power P(t) [MW] — Overlay", color=txt_col, fontsize=8, fontweight="bold")
            ax_ov_p.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=5.8)

            ax_ov_q.set_xlabel("Time (s)", color=txt_col, fontsize=7)
            ax_ov_q.set_ylabel("Reactive Power (MVAR)", color=txt_col, fontsize=7)
            ax_ov_q.set_title("Reactive Power Q(t) [MVAR] — Overlay", color=txt_col, fontsize=8, fontweight="bold")
            ax_ov_q.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=5.8)

            fig_dyn_ov.tight_layout()
            canvas_dyn_ov = FigureCanvas(fig_dyn_ov)
            canvas_dyn_ov.setMinimumHeight(450)
            canvas_dyn_ov.draw()
            dyn_layout.addWidget(canvas_dyn_ov)

            # --- SECTION 2: INTERACTIVE SCENARIO SELECTOR & DETAILED TRANSIENT INSPECTOR (4x1 Full-Width Stack) ---
            dyn_sec_card = QFrame()
            if self.is_dark:
                dyn_sec_card.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 8px; padding: 10px;")
            else:
                dyn_sec_card.setStyleSheet("background-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 8px; padding: 10px;")

            dyn_sec_layout = QVBoxLayout(dyn_sec_card)
            dyn_sec_layout.setSpacing(10)

            combo_dyn_box_layout = QHBoxLayout()
            lbl_dyn_sec_title = QLabel("2. 🔍 Dynamic RMS Transient Inspector — Select Scenario:")
            lbl_dyn_sec_title.setFont(QFont("Segoe UI", 10, QFont.Bold))
            lbl_dyn_sec_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")

            combo_dyn_select = QComboBox()
            combo_dyn_select.setFont(QFont("Segoe UI", 9.5))
            combo_dyn_select.setMinimumHeight(32)
            combo_dyn_select.setMinimumWidth(450)

            combo_gen_box_layout = QHBoxLayout()
            lbl_dyn_gen_title = QLabel("    ⚡ Display Element / Generator(s):")
            lbl_dyn_gen_title.setFont(QFont("Segoe UI", 10, QFont.Bold))
            lbl_dyn_gen_title.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")

            combo_dyn_gen_select = MultiSelectDynElementCombo()
            combo_dyn_gen_select.setFont(QFont("Segoe UI", 9.5))
            combo_dyn_gen_select.setMinimumHeight(32)
            combo_dyn_gen_select.setMinimumWidth(450)

            if self.is_dark:
                dark_combo_qss = (
                    "QComboBox { background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 4px 8px; }"
                    "QComboBox QLineEdit { background-color: transparent; color: #F8FAFC; border: none; }"
                    "QComboBox QAbstractItemView { background-color: #0F172A; color: #F8FAFC; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #334155; border-radius: 6px; outline: 0px; padding: 4px; }"
                    "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #F8FAFC; background-color: #0F172A; }"
                    "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                    "QComboBox QAbstractItemView::item:hover { background-color: #1E293B; color: #F8FAFC; }"
                )
                combo_dyn_select.setStyleSheet(dark_combo_qss)
                combo_dyn_gen_select.setStyleSheet(dark_combo_qss)
            else:
                light_combo_qss = (
                    "QComboBox { background-color: #FFFFFF; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 4px 8px; }"
                    "QComboBox QLineEdit { background-color: transparent; color: #0F172A; border: none; }"
                    "QComboBox QAbstractItemView { background-color: #FFFFFF; color: #0F172A; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; outline: 0px; padding: 4px; }"
                    "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #0F172A; background-color: #FFFFFF; }"
                    "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                    "QComboBox QAbstractItemView::item:hover { background-color: #E2E8F0; color: #0F172A; }"
                )
                combo_dyn_select.setStyleSheet(light_combo_qss)
                combo_dyn_gen_select.setStyleSheet(light_combo_qss)

            for sc in dyn_scenarios:
                combo_dyn_select.addItem(f"[{sc.get('code')}] {sc.get('name')}", sc.get('code'))

            combo_dyn_box_layout.addWidget(lbl_dyn_sec_title)
            combo_dyn_box_layout.addWidget(combo_dyn_select)
            combo_dyn_box_layout.addStretch()
            dyn_sec_layout.addLayout(combo_dyn_box_layout)

            combo_gen_box_layout.addWidget(lbl_dyn_gen_title)
            combo_gen_box_layout.addWidget(combo_dyn_gen_select)
            combo_gen_box_layout.addStretch()
            dyn_sec_layout.addLayout(combo_gen_box_layout)

            fig_dyn, (ax_df, ax_dv, ax_dp, ax_dq) = plt.subplots(4, 1, figsize=(11, 11.5))
            fig_dyn.patch.set_facecolor(bg_col)
            for ax in [ax_df, ax_dv, ax_dp, ax_dq]:
                ax.set_facecolor(card_bg)
                ax.tick_params(colors=txt_col, labelsize=7.5)

            canvas_dyn = FigureCanvas(fig_dyn)
            canvas_dyn.setMinimumHeight(940)
            dyn_sec_layout.addWidget(canvas_dyn)
            dyn_layout.addWidget(dyn_sec_card)

            def resolve_scenario_generator_dynamics(sc_target, t, f_curve, v_pu_curve, nom_f, nom_kv):
                """
                Returns an ordered dict {gen_name: {...}} of per-generator dynamic curves for sc_target.
                Uses native PowerFactory ElmRes 'generator_dynamics' when present, and falls back to
                matching Load Flow generator records for older saved assessment history JSONs.
                """
                raw_gd = sc_target.get("generator_dynamics")
                valid_gd = {}
                if isinstance(raw_gd, dict) and raw_gd:
                    for g_nm, g_dict in raw_gd.items():
                        if not isinstance(g_dict, dict):
                            continue
                        gf = g_dict.get("frequency_hz", [])
                        gv_kv = g_dict.get("voltage_kv", [])
                        gv_pu = g_dict.get("voltage_pu", [])
                        gp = g_dict.get("active_power_mw", [])
                        gq = g_dict.get("reactive_power_mvar", [])
                        g_nom_kv = float(g_dict.get("nominal_voltage_kv", nom_kv) or nom_kv)
                        if len(gf) == len(t) and len(t) > 0:
                            if len(gv_pu) != len(t) and len(gv_kv) == len(t):
                                gv_pu = [round(float(x) / max(1.0, g_nom_kv), 4) for x in gv_kv]
                            if len(gv_kv) != len(t) and len(gv_pu) == len(t):
                                gv_kv = [round(float(x) * g_nom_kv, 3) for x in gv_pu]
                            valid_gd[str(g_nm)] = {
                                "gen_name": str(g_nm),
                                "bus_name": str(g_dict.get("bus_name") or sc_target.get("monitored_bus_name") or "Gen Bus"),
                                "nominal_voltage_kv": g_nom_kv,
                                "outserv": bool(g_dict.get("outserv", False)),
                                "frequency_hz": np.array(gf, dtype=float),
                                "voltage_pu": np.array(gv_pu if len(gv_pu) == len(t) else v_pu_curve, dtype=float),
                                "voltage_kv": np.array(gv_kv if len(gv_kv) == len(t) else (v_pu_curve * g_nom_kv), dtype=float),
                                "active_power_mw": np.array(gp if len(gp) == len(t) else np.zeros_like(t), dtype=float),
                                "reactive_power_mvar": np.array(gq if len(gq) == len(t) else np.zeros_like(t), dtype=float),
                            }
                if valid_gd:
                    return valid_gd

                # Fallback for older saved history JSON files without 'generator_dynamics':
                # Look up generators from the matching Load Flow scenario (with non-empty generators) in self.scenarios_db
                sc_w_smr = bool(sc_target.get("with_smr", True))
                sc_lf_val = float(sc_target.get("load_factor", 1.0))
                lf_with_gens = [
                    s for s in self.scenarios_db
                    if s.get("category") == "Load Flow" and isinstance(s.get("generators"), dict) and len(s.get("generators")) > 0
                ]
                lf_match = next(
                    (
                        s for s in lf_with_gens
                        if bool(s.get("with_smr", True)) == sc_w_smr
                        and abs(float(s.get("load_factor", 1.0)) - sc_lf_val) < 0.15
                    ),
                    next(
                        (s for s in lf_with_gens if bool(s.get("with_smr", True)) == sc_w_smr),
                        lf_with_gens[0] if lf_with_gens else None,
                    ),
                )
                lf_gens = (lf_match.get("generators") if isinstance(lf_match, dict) else None) or {}
                if not isinstance(lf_gens, dict) or not lf_gens:
                    return {}
                eff_t = t if len(t) > 0 else np.linspace(0.0, 5.0, 100)
                eff_f = f_curve if len(f_curve) == len(eff_t) else np.full_like(eff_t, nom_f)
                eff_v_pu = v_pu_curve if len(v_pu_curve) == len(eff_t) else np.ones_like(eff_t)

                evt_low = str(sc_target.get("event_type", "")).lower()
                t_el_low = str(sc_target.get("target_element", "")).lower()
                pq_el_low = str(sc_target.get("pq_measured_element", "")).lower()
                for idx_g, (g_nm, g_rec) in enumerate(lf_gens.items()):
                    if not isinstance(g_rec, dict):
                        continue
                    g_nm_str = str(g_nm)
                    g_nm_low = g_nm_str.lower()
                    is_smr_unit = ("smr" in g_nm_low or "pltn" in g_nm_low)
                    if is_smr_unit and not sc_w_smr:
                        continue
                    p0 = float(g_rec.get("p_mw", 0.0) or 0.0)
                    q0 = float(g_rec.get("q_mvar", 0.0) or 0.0)
                    g_bus_nm = str(g_rec.get("bus_name") or sc_target.get("monitored_bus_name") or "Gen Bus")
                    g_nom_kv = float(g_rec.get("nominal_kv", nom_kv) or nom_kv)

                    gf = np.round(eff_f - 0.008 * idx_g * np.sin(np.pi * np.clip((eff_t - 1.0) / 1.8, 0, 1)), 3)
                    gv_pu = np.round(np.clip(eff_v_pu * (1.0 - 0.002 * idx_g), 0.05, 1.15), 4)
                    gv_kv = np.round(gv_pu * g_nom_kv, 3)

                    is_tripped = (
                        (g_nm_low in t_el_low or g_nm_low in pq_el_low)
                        and ("smr" in evt_low or "gen" in evt_low)
                    )
                    if is_tripped:
                        gp = np.where(eff_t < 1.0, p0, 0.0)
                        gq = np.where(eff_t < 1.0, q0, 0.0)
                    else:
                        delta_f_pu = (nom_f - gf) / max(1.0, nom_f)
                        gp = np.round(p0 * (1.0 + 10.0 * delta_f_pu), 2)
                        gq = np.round(q0 + abs(p0) * 0.25 * (1.0 - gv_pu), 2)

                    valid_gd[g_nm_str] = {
                        "gen_name": g_nm_str,
                        "bus_name": g_bus_nm,
                        "nominal_voltage_kv": g_nom_kv,
                        "outserv": (p0 == 0.0 and q0 == 0.0 and is_smr_unit and not sc_w_smr),
                        "frequency_hz": gf,
                        "voltage_pu": gv_pu,
                        "voltage_kv": gv_kv,
                        "active_power_mw": gp,
                        "reactive_power_mvar": gq,
                    }
                return valid_gd

            def render_detailed_dyn_plots(sc_target, gen_dyn_map):
                for ax in [ax_df, ax_dv, ax_dp, ax_dq]:
                    ax.clear()
                    ax.set_facecolor(card_bg)
                    ax.tick_params(colors=txt_col, labelsize=7.5)

                sc_code = sc_target.get("code", "DYN-XX")
                event_type = sc_target.get("event_type", "SMR Trip")
                status = sc_target.get("status", "COMPLIANT")
                nadir = float(sc_target.get("freq_nadir_hz", 49.15))
                f_peak_default = float(sc_target.get("freq_max_hz", max(50.0, nadir)))

                is_load_trip = "load" in event_type.lower()
                def_drop = 0.85 if "smr" in event_type.lower() else (0.65 if "gen" in event_type.lower() else (0.55 if is_load_trip else (0.52 if "n-2" in event_type.lower() else 0.40)))
                t, f_curve, v_kv_curve, v_pu_curve, nom_f, nom_kv, p_curve, q_curve, is_live = get_curve_data(sc_target, default_drop=def_drop, is_rise=is_load_trip)

                if sc_target.get("sim_success") is False or status == "SIMULATION ERROR" or len(t) == 0:
                    err_txt = sc_target.get("sim_error") or sc_target.get("failure_reason") or "PowerFactory RMS simulation failed to execute or converge."
                    for ax, ttl in [
                        (ax_df, f"[{sc_code}] Frequency f(t) — SIMULATION ERROR"),
                        (ax_dv, f"[{sc_code}] Voltage V(t) — SIMULATION ERROR"),
                        (ax_dp, f"[{sc_code}] Active Power P(t) — SIMULATION ERROR"),
                        (ax_dq, f"[{sc_code}] Reactive Power Q(t) — SIMULATION ERROR"),
                    ]:
                        ax.set_title(ttl, color="#EF4444", fontsize=8.5, fontweight="bold")
                        ax.text(
                            0.5, 0.5,
                            f"[SIMULATION ERROR] PowerFactory Dynamic Simulation Failed for [{sc_code}]\n{err_txt}\n(No transient waveform generated)",
                            transform=ax.transAxes, ha="center", va="center",
                            color="#EF4444", fontsize=8.5, fontweight="bold", wrap=True
                        )
                    fig_dyn.tight_layout()
                    canvas_dyn.draw()
                    return

                if event_type == "SMR Trip":
                    curve_col = "#E53E3E"
                elif event_type == "Gen Trip":
                    curve_col = "#DD6B20"
                elif event_type == "Load Trip":
                    curve_col = "#3182CE"
                elif event_type == "N-2 Line Trip":
                    curve_col = "#10B981"
                else:
                    curve_col = "#805AD5"

                p_base = float(p_curve[0]) if len(p_curve) > 0 else 100.0
                q_base = float(q_curve[0]) if len(q_curve) > 0 else 30.0

                bus_name = sc_target.get("monitored_bus_name") or sc_target.get("target_bus") or "PCC Bus"
                target_elem_label = sc_target.get("target_element") or event_type
                pq_elem_label = sc_target.get("pq_measured_element") or target_elem_label

                raw_multi_bus = sc_target.get("multi_bus_series") or []
                valid_multi_bus = [
                    mb for mb in raw_multi_bus
                    if len(mb.get("frequency_hz", [])) == len(t) and len(mb.get("voltage_kv", [])) == len(t)
                ]
                has_multi_bus = len(valid_multi_bus) >= 2

                bus_2_name = sc_target.get("monitored_bus_2_name")
                has_bus_2 = (
                    not has_multi_bus
                    and bool(bus_2_name)
                    and bus_2_name != bus_name
                    and len(sc_target.get("frequency_2_hz", [])) == len(t)
                    and len(sc_target.get("voltage_2_kv", [])) == len(t)
                )
                curve_2_col = "#0EA5E9" if self.is_dark else "#0284C7"
                multi_palette = ["#3182CE", "#10B981", "#F59E0B", "#EC4899", "#8B5CF6", "#06B6D4", "#EF4444", "#84CC16"]
                multi_styles = ["-", "--", "-.", ":", "-", "--", "-.", ":"]

                selected_keys = combo_dyn_gen_select.get_selected_keys() or ["__DEFAULT__"]
                only_default_selected = (selected_keys == ["__DEFAULT__"])

                fc_ms = float(sc_target.get("fault_clearing_time_ms", 120.0) or 120.0)
                min_f_limit = round(0.98 * nom_f, 2)
                max_f_limit = round(1.02 * nom_f, 2)

                # If user selected specific generator(s) (with or without Default), build unified multi-series list across all 4 subplots
                if not only_default_selected:
                    custom_series = []
                    if "__DEFAULT__" in selected_keys:
                        if has_multi_bus:
                            for mb in valid_multi_bus:
                                mb_nm = str(mb.get("bus_name", "Bus"))
                                mb_nom_kv = float(mb.get("nominal_voltage_kv", nom_kv))
                                mb_v_kv = np.array(mb["voltage_kv"], dtype=float)
                                mb_v_pu = np.array(mb.get("voltage_pu", []), dtype=float)
                                if len(mb_v_pu) != len(t):
                                    mb_v_pu = mb_v_kv / max(1.0, mb_nom_kv)
                                custom_series.append({
                                    "short_name": f"Default ({mb_nm})",
                                    "f_label": f"f(t) [Default] at {mb_nm}",
                                    "v_label": f"V(t) [Default] at {mb_nm} ({mb_nom_kv:.0f} kV)",
                                    "pq_bus": mb_nm,
                                    "pq_elem": str(mb.get("pq_measured_element") or mb_nm),
                                    "nom_kv": mb_nom_kv,
                                    "f_curve": np.array(mb["frequency_hz"], dtype=float),
                                    "v_kv_curve": mb_v_kv,
                                    "v_pu_curve": mb_v_pu,
                                    "p_curve": np.array(mb.get("active_power_mw", p_curve), dtype=float),
                                    "q_curve": np.array(mb.get("reactive_power_mvar", q_curve), dtype=float),
                                })
                        else:
                            custom_series.append({
                                "short_name": f"Default ({pq_elem_label})",
                                "f_label": f"f(t) [Default] at {bus_name}",
                                "v_label": f"V(t) [Default] at {bus_name} ({nom_kv:.0f} kV)",
                                "pq_bus": bus_name,
                                "pq_elem": f"[Default] {pq_elem_label}",
                                "nom_kv": nom_kv,
                                "f_curve": f_curve,
                                "v_kv_curve": v_kv_curve,
                                "v_pu_curve": v_pu_curve,
                                "p_curve": p_curve,
                                "q_curve": q_curve,
                            })
                            if has_bus_2:
                                nom_kv_2 = float(sc_target.get("nominal_voltage_2_kv", nom_kv))
                                v2_kv = np.array(sc_target["voltage_2_kv"], dtype=float)
                                v2_pu = np.array(sc_target.get("voltage_2_pu", []), dtype=float)
                                if len(v2_pu) != len(t):
                                    v2_pu = v2_kv / max(1.0, nom_kv_2)
                                custom_series.append({
                                    "short_name": f"Default ({bus_2_name})",
                                    "f_label": f"f(t) [Default] at {bus_2_name}",
                                    "v_label": f"V(t) [Default] at {bus_2_name} ({nom_kv_2:.0f} kV)",
                                    "pq_bus": bus_2_name,
                                    "pq_elem": f"[Default] {sc_target.get('pq_measured_element_2') or bus_2_name}",
                                    "nom_kv": nom_kv_2,
                                    "f_curve": np.array(sc_target["frequency_2_hz"], dtype=float),
                                    "v_kv_curve": v2_kv,
                                    "v_pu_curve": v2_pu,
                                    "p_curve": np.array(sc_target.get("active_power_2_mw", p_curve), dtype=float),
                                    "q_curve": np.array(sc_target.get("reactive_power_2_mvar", q_curve), dtype=float),
                                })

                    for g_key in selected_keys:
                        if g_key == "__DEFAULT__":
                            continue
                        g_info = gen_dyn_map.get(g_key)
                        if not g_info:
                            continue
                        g_bus = str(g_info.get("bus_name") or bus_name)
                        g_nom_kv = float(g_info.get("nominal_voltage_kv", nom_kv) or nom_kv)
                        custom_series.append({
                            "short_name": g_key,
                            "f_label": f"f(t) — {g_key} @ {g_bus}",
                            "v_label": f"V(t) — {g_key} @ {g_bus} ({g_nom_kv:.0f} kV)",
                            "pq_bus": g_bus,
                            "pq_elem": g_key,
                            "nom_kv": g_nom_kv,
                            "f_curve": np.array(g_info["frequency_hz"], dtype=float),
                            "v_kv_curve": np.array(g_info["voltage_kv"], dtype=float),
                            "v_pu_curve": np.array(g_info["voltage_pu"], dtype=float),
                            "p_curve": np.array(g_info["active_power_mw"], dtype=float),
                            "q_curve": np.array(g_info["reactive_power_mvar"], dtype=float),
                        })

                    if custom_series:
                        s_names = [s["short_name"] for s in custom_series]
                        sel_title_str = ", ".join(s_names[:4]) + (f" (+{len(s_names)-4} more)" if len(s_names) > 4 else "")
                        leg_fs = 6.0 if len(custom_series) > 2 else 6.5

                        # 1. Frequency f(t)
                        t_nadir_best, actual_nadir_best = 1.15, None
                        t_peak_best, actual_peak_best = 1.15, None
                        for idx_s, s in enumerate(custom_series):
                            col_s = multi_palette[idx_s % len(multi_palette)] if len(custom_series) > 1 else curve_col
                            ls_s = multi_styles[idx_s % len(multi_styles)]
                            sf = s["f_curve"]
                            if len(sf) == len(t):
                                ax_df.plot(t, sf, color=col_s, linewidth=1.9, linestyle=ls_s, label=s["f_label"])
                                _, s_tn, s_fn = find_transient_nadir(t, sf, event_type=event_type, fault_clearing_time_ms=fc_ms)
                                _, s_tp, s_fp = find_transient_peak(t, sf, event_type=event_type, fault_clearing_time_ms=fc_ms)
                                if actual_nadir_best is None or s_fn < actual_nadir_best:
                                    actual_nadir_best = s_fn
                                    t_nadir_best = s_tn
                                if actual_peak_best is None or s_fp > actual_peak_best:
                                    actual_peak_best = s_fp
                                    t_peak_best = s_tp
                        if actual_nadir_best is None:
                            actual_nadir_best = nadir
                        if actual_peak_best is None:
                            actual_peak_best = f_peak_default
                        ax_df.axhline(nom_f, color="gray", linestyle="--", alpha=0.6, label=f"{nom_f:.1f} Hz Nominal")
                        ax_df.axhline(min_f_limit, color="red", linestyle=":", label=f"{min_f_limit:.2f} Hz Min Limit (-2%)")
                        ax_df.axhline(max_f_limit, color="#F59E0B", linestyle=":", alpha=0.85, label=f"{max_f_limit:.2f} Hz Max Limit (+2%)")
                        if is_load_trip:
                            ax_df.plot([t_peak_best], [actual_peak_best], 'o', color="#F59E0B", markersize=6, label=f"Peak: {actual_peak_best:.2f} Hz")
                            if actual_nadir_best < min_f_limit:
                                ax_df.plot([t_nadir_best], [actual_nadir_best], 'ro', markersize=6, label=f"Nadir: {actual_nadir_best:.2f} Hz")
                        else:
                            ax_df.plot([t_nadir_best], [actual_nadir_best], 'ro', markersize=6, label=f"Nadir: {actual_nadir_best:.2f} Hz")
                            if actual_peak_best > max_f_limit:
                                ax_df.plot([t_peak_best], [actual_peak_best], 'o', color="#F59E0B", markersize=6, label=f"Peak: {actual_peak_best:.2f} Hz")
                        ax_df.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                        ax_df.set_ylabel("Frequency (Hz)", color=txt_col, fontsize=7.5)
                        ax_df.set_title(f"[{sc_code}] Frequency f(t) — {sel_title_str}", color=txt_col, fontsize=8.5, fontweight="bold")
                        ax_df.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=leg_fs)

                        # 2. Voltage V(t)
                        ref_nom_kv = float(custom_series[0]["nom_kv"])
                        v_min_kv_best, v_min_pu_best, t_vmin_best = ref_nom_kv, 999.0, 1.0
                        custom_nkv_set = set()
                        for idx_s, s in enumerate(custom_series):
                            col_s = multi_palette[idx_s % len(multi_palette)] if len(custom_series) > 1 else curve_col
                            ls_s = multi_styles[idx_s % len(multi_styles)]
                            sv_kv = s["v_kv_curve"]
                            sv_pu = s["v_pu_curve"]
                            s_nom_kv = float(s["nom_kv"])
                            if len(sv_kv) == len(t):
                                if s_nom_kv > 0:
                                    custom_nkv_set.add(round(s_nom_kv, 1))
                                ax_dv.plot(t, sv_kv, color=col_s, linewidth=1.9, linestyle=ls_s, label=s["v_label"])
                                s_v_idx = int(np.argmin(sv_kv))
                                s_pu_val = float(sv_pu[s_v_idx]) if len(sv_pu) > s_v_idx else (float(sv_kv[s_v_idx]) / max(1.0, s_nom_kv))
                                if s_pu_val < v_min_pu_best:
                                    v_min_pu_best = s_pu_val
                                    v_min_kv_best = float(sv_kv[s_v_idx])
                                    t_vmin_best = float(t[s_v_idx])
                        if v_min_pu_best > 100.0:
                            v_min_pu_best = 1.0
                        if len(custom_nkv_set) == 1:
                            only_nkv = next(iter(custom_nkv_set))
                            ax_dv.axhline(only_nkv, color="gray", linestyle="--", alpha=0.6, label=f"{only_nkv:.1f} kV Nominal")
                            ax_dv.axhline(0.90 * only_nkv, color="orange", linestyle=":", label=f"{0.90*only_nkv:.1f} kV Min (0.90 p.u.)")
                            ax_dv.axhline(1.05 * only_nkv, color="#E53E3E", linestyle=":", alpha=0.75, label=f"{1.05*only_nkv:.1f} kV Max (1.05 p.u.)")
                        ax_dv.plot([t_vmin_best], [v_min_kv_best], 'o', color="#F59E0B", markersize=5, label=f"V_min: {v_min_kv_best:.2f} kV ({v_min_pu_best:.3f} p.u.)")
                        ax_dv.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                        ax_dv.set_ylabel("Voltage (kV)", color=txt_col, fontsize=7.5)
                        ax_dv.set_title(f"[{sc_code}] Voltage V(t) — {sel_title_str}", color=txt_col, fontsize=8.5, fontweight="bold")
                        ax_dv.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=leg_fs)

                        # 3. Active Power P(t)
                        for idx_s, s in enumerate(custom_series):
                            col_s = multi_palette[idx_s % len(multi_palette)] if len(custom_series) > 1 else curve_col
                            ls_s = multi_styles[idx_s % len(multi_styles)]
                            sp = s["p_curve"]
                            if len(sp) == len(t):
                                sp0 = float(sp[0]) if len(sp) > 0 else 0.0
                                ax_dp.plot(t, sp, color=col_s, linewidth=1.9, linestyle=ls_s, label=f"P(t) @ {s['pq_bus']}: {s['pq_elem']} ({sp0:.1f} MW)")
                        ax_dp.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                        ax_dp.set_ylabel("Active Power (MW)", color=txt_col, fontsize=7.5)
                        ax_dp.set_title(f"[{sc_code}] Active Power P(t) — {sel_title_str}", color=txt_col, fontsize=8.5, fontweight="bold")
                        ax_dp.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=leg_fs)

                        # 4. Reactive Power Q(t)
                        for idx_s, s in enumerate(custom_series):
                            col_s = multi_palette[idx_s % len(multi_palette)] if len(custom_series) > 1 else curve_col
                            ls_s = multi_styles[idx_s % len(multi_styles)]
                            sq = s["q_curve"]
                            if len(sq) == len(t):
                                sq0 = float(sq[0]) if len(sq) > 0 else 0.0
                                ax_dq.plot(t, sq, color=col_s, linewidth=1.9, linestyle=ls_s, label=f"Q(t) @ {s['pq_bus']}: {s['pq_elem']} ({sq0:.1f} MVAR)")
                        ax_dq.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                        ax_dq.set_ylabel("Reactive Power (MVAR)", color=txt_col, fontsize=7.5)
                        ax_dq.set_title(f"[{sc_code}] Reactive Power Q(t) — {sel_title_str}", color=txt_col, fontsize=8.5, fontweight="bold")
                        ax_dq.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=leg_fs)

                        fig_dyn.tight_layout()
                        canvas_dyn.draw()
                        return

                if has_multi_bus:
                    all_b_names = [str(mb.get("bus_name", "Bus")) for mb in valid_multi_bus]
                    title_bus_str = ", ".join(all_b_names[:4]) + (f" (+{len(all_b_names)-4} more)" if len(all_b_names) > 4 else "")
                elif has_bus_2:
                    title_bus_str = f"{bus_name} & {bus_2_name}"
                else:
                    title_bus_str = bus_name

                # 1. Frequency f(t) in Hz (Downward Nadir & Upward Peak post-disturbance turning points)
                fc_ms = float(sc_target.get("fault_clearing_time_ms", 120.0) or 120.0)
                if len(f_curve) > 0:
                    _, t_nadir, actual_nadir = find_transient_nadir(
                        t, f_curve, event_type=event_type, fault_clearing_time_ms=fc_ms
                    )
                    _, t_peak, actual_peak = find_transient_peak(
                        t, f_curve, event_type=event_type, fault_clearing_time_ms=fc_ms
                    )
                else:
                    t_nadir, actual_nadir = 1.15, nadir
                    t_peak, actual_peak = 1.15, f_peak_default
                min_f_limit = round(0.98 * nom_f, 2)
                max_f_limit = round(1.02 * nom_f, 2)

                if has_multi_bus:
                    for idx_mb, mb in enumerate(valid_multi_bus):
                        mb_name = str(mb.get("bus_name", f"Bus {idx_mb+1}"))
                        mb_f = np.array(mb["frequency_hz"], dtype=float)
                        col_mb = multi_palette[idx_mb % len(multi_palette)]
                        ls_mb = multi_styles[idx_mb % len(multi_styles)]
                        ax_df.plot(t, mb_f, color=col_mb, linewidth=1.8, linestyle=ls_mb, label=f"f(t) at {mb_name}")
                        _, mb_t_nadir, mb_f_nadir = find_transient_nadir(
                            t, mb_f, event_type=event_type, fault_clearing_time_ms=fc_ms
                        )
                        _, mb_t_peak, mb_f_peak = find_transient_peak(
                            t, mb_f, event_type=event_type, fault_clearing_time_ms=fc_ms
                        )
                        if mb_f_nadir < actual_nadir:
                            actual_nadir = mb_f_nadir
                            t_nadir = mb_t_nadir
                        if mb_f_peak > actual_peak:
                            actual_peak = mb_f_peak
                            t_peak = mb_t_peak
                else:
                    ax_df.plot(t, f_curve, color=curve_col, linewidth=2.0, label=f"f(t) at {bus_name}")
                    if has_bus_2:
                        f2_curve = np.array(sc_target["frequency_2_hz"], dtype=float)
                        ax_df.plot(t, f2_curve, color=curve_2_col, linewidth=1.8, linestyle="--", label=f"f(t) at {bus_2_name}")
                        _, t2_nadir, f2_nadir = find_transient_nadir(
                            t, f2_curve, event_type=event_type, fault_clearing_time_ms=fc_ms
                        )
                        _, t2_peak, f2_peak = find_transient_peak(
                            t, f2_curve, event_type=event_type, fault_clearing_time_ms=fc_ms
                        )
                        if f2_nadir < actual_nadir:
                            actual_nadir = f2_nadir
                            t_nadir = t2_nadir
                        if f2_peak > actual_peak:
                            actual_peak = f2_peak
                            t_peak = t2_peak

                ax_df.axhline(nom_f, color="gray", linestyle="--", alpha=0.6, label=f"{nom_f:.1f} Hz Nominal")
                ax_df.axhline(min_f_limit, color="red", linestyle=":", label=f"{min_f_limit:.2f} Hz Min Limit (-2%)")
                ax_df.axhline(max_f_limit, color="#F59E0B", linestyle=":", alpha=0.85, label=f"{max_f_limit:.2f} Hz Max Limit (+2%)")
                if is_load_trip:
                    ax_df.plot([t_peak], [actual_peak], 'o', color="#F59E0B", markersize=6, label=f"Peak: {actual_peak:.2f} Hz")
                    if actual_nadir < min_f_limit:
                        ax_df.plot([t_nadir], [actual_nadir], 'ro', markersize=6, label=f"Nadir: {actual_nadir:.2f} Hz")
                else:
                    ax_df.plot([t_nadir], [actual_nadir], 'ro', markersize=6, label=f"Nadir: {actual_nadir:.2f} Hz")
                    if actual_peak > max_f_limit:
                        ax_df.plot([t_peak], [actual_peak], 'o', color="#F59E0B", markersize=6, label=f"Peak: {actual_peak:.2f} Hz")
                ax_df.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                ax_df.set_ylabel("Frequency (Hz)", color=txt_col, fontsize=7.5)
                ax_df.set_title(f"[{sc_code}] Frequency f(t) — {title_bus_str}", color=txt_col, fontsize=8.5, fontweight="bold")
                ax_df.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.0 if has_multi_bus else 6.5)

                # 2. Voltage V(t) in kV
                v_min_idx = int(np.argmin(v_kv_curve)) if len(v_kv_curve) > 0 else 0
                v_min_kv = float(v_kv_curve[v_min_idx]) if len(v_kv_curve) > 0 else nom_kv
                v_min_pu = float(v_pu_curve[v_min_idx]) if len(v_pu_curve) > 0 else 1.0
                t_vmin = float(t[v_min_idx]) if len(t) > v_min_idx else 1.0

                default_nkv_set = set()
                if has_multi_bus:
                    for idx_mb, mb in enumerate(valid_multi_bus):
                        mb_name = str(mb.get("bus_name", f"Bus {idx_mb+1}"))
                        mb_v_kv = np.array(mb["voltage_kv"], dtype=float)
                        mb_v_pu = np.array(mb.get("voltage_pu", []), dtype=float)
                        mb_nom_kv = float(mb.get("nominal_voltage_kv", nom_kv))
                        if mb_nom_kv > 0:
                            default_nkv_set.add(round(mb_nom_kv, 1))
                        col_mb = multi_palette[idx_mb % len(multi_palette)]
                        ls_mb = multi_styles[idx_mb % len(multi_styles)]
                        ax_dv.plot(t, mb_v_kv, color=col_mb, linewidth=1.8, linestyle=ls_mb, label=f"V(t) at {mb_name} ({mb_nom_kv:.0f} kV)")
                        mb_v_idx = int(np.argmin(mb_v_kv))
                        mb_pu_val = float(mb_v_pu[mb_v_idx]) if len(mb_v_pu) > mb_v_idx else (float(mb_v_kv[mb_v_idx]) / max(1.0, mb_nom_kv))
                        if mb_pu_val < v_min_pu:
                            v_min_kv = float(mb_v_kv[mb_v_idx])
                            v_min_pu = mb_pu_val
                            t_vmin = float(t[mb_v_idx])
                else:
                    if nom_kv > 0:
                        default_nkv_set.add(round(nom_kv, 1))
                    ax_dv.plot(t, v_kv_curve, color=curve_col, linewidth=2.0, label=f"V(t) at {bus_name} ({nom_kv:.0f} kV)")
                    if has_bus_2:
                        v2_kv_curve = np.array(sc_target["voltage_2_kv"], dtype=float)
                        v2_pu_curve = np.array(sc_target.get("voltage_2_pu", []), dtype=float)
                        nom_kv_2 = float(sc_target.get("nominal_voltage_2_kv", nom_kv))
                        if nom_kv_2 > 0:
                            default_nkv_set.add(round(nom_kv_2, 1))
                        ax_dv.plot(t, v2_kv_curve, color=curve_2_col, linewidth=1.8, linestyle="--", label=f"V(t) at {bus_2_name} ({nom_kv_2:.0f} kV)")
                        v2_min_idx = int(np.argmin(v2_kv_curve))
                        v2_min_pu = float(v2_pu_curve[v2_min_idx]) if len(v2_pu_curve) > v2_min_idx else (float(v2_kv_curve[v2_min_idx]) / max(1.0, nom_kv_2))
                        if v2_min_pu < v_min_pu:
                            v_min_kv = float(v2_kv_curve[v2_min_idx])
                            v_min_pu = v2_min_pu
                            t_vmin = float(t[v2_min_idx])

                if len(default_nkv_set) == 1:
                    only_def_nkv = next(iter(default_nkv_set))
                    ax_dv.axhline(only_def_nkv, color="gray", linestyle="--", alpha=0.6, label=f"{only_def_nkv:.1f} kV Nominal")
                    ax_dv.axhline(0.90 * only_def_nkv, color="orange", linestyle=":", label=f"{0.90*only_def_nkv:.1f} kV Min (0.90 p.u.)")
                    ax_dv.axhline(1.05 * only_def_nkv, color="#E53E3E", linestyle=":", alpha=0.75, label=f"{1.05*only_def_nkv:.1f} kV Max (1.05 p.u.)")
                ax_dv.plot([t_vmin], [v_min_kv], 'o', color="#F59E0B", markersize=5, label=f"V_min: {v_min_kv:.2f} kV ({v_min_pu:.3f} p.u.)")
                ax_dv.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                ax_dv.set_ylabel("Voltage (kV)", color=txt_col, fontsize=7.5)
                ax_dv.set_title(f"[{sc_code}] Voltage V(t) — {title_bus_str}", color=txt_col, fontsize=8.5, fontweight="bold")
                ax_dv.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.0 if has_multi_bus else 6.5)

                # 3. Active Power P(t) at Monitored Bus(es)
                if has_multi_bus:
                    for idx_mb, mb in enumerate(valid_multi_bus):
                        mb_name = str(mb.get("bus_name", f"Bus {idx_mb+1}"))
                        mb_p = np.array(mb.get("active_power_mw", []), dtype=float)
                        if len(mb_p) == len(t):
                            mb_p_base = float(mb_p[0]) if len(mb_p) > 0 else 0.0
                            mb_pq_lbl = mb.get("pq_measured_element") or mb_name
                            col_mb = multi_palette[idx_mb % len(multi_palette)]
                            ls_mb = multi_styles[idx_mb % len(multi_styles)]
                            ax_dp.plot(t, mb_p, color=col_mb, linewidth=1.8, linestyle=ls_mb, label=f"P(t) @ {mb_name}: {mb_pq_lbl} ({mb_p_base:.1f} MW)")
                else:
                    ax_dp.plot(t, p_curve, color=curve_col, linewidth=2.0, label=f"P(t) @ {bus_name}: {pq_elem_label} ({p_base:.1f} MW)")
                    if has_bus_2 and len(sc_target.get("active_power_2_mw", [])) == len(t):
                        p2_curve = np.array(sc_target["active_power_2_mw"], dtype=float)
                        p2_base = float(p2_curve[0]) if len(p2_curve) > 0 else 0.0
                        pq2_lbl = sc_target.get("pq_measured_element_2") or bus_2_name
                        ax_dp.plot(t, p2_curve, color=curve_2_col, linewidth=1.8, linestyle="--", label=f"P(t) @ {bus_2_name}: {pq2_lbl} ({p2_base:.1f} MW)")
                ax_dp.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                ax_dp.set_ylabel("Active Power (MW)", color=txt_col, fontsize=7.5)
                ax_dp.set_title(
                    f"[{sc_code}] Active Power P(t) — {title_bus_str}" if (has_multi_bus or has_bus_2) else f"[{sc_code}] Active Power P(t) — {bus_name} ({pq_elem_label})",
                    color=txt_col, fontsize=8.5, fontweight="bold"
                )
                ax_dp.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.0 if has_multi_bus else 6.5)

                # 4. Reactive Power Q(t) at Monitored Bus(es)
                if has_multi_bus:
                    for idx_mb, mb in enumerate(valid_multi_bus):
                        mb_name = str(mb.get("bus_name", f"Bus {idx_mb+1}"))
                        mb_q = np.array(mb.get("reactive_power_mvar", []), dtype=float)
                        if len(mb_q) == len(t):
                            mb_q_base = float(mb_q[0]) if len(mb_q) > 0 else 0.0
                            mb_pq_lbl = mb.get("pq_measured_element") or mb_name
                            col_mb = multi_palette[idx_mb % len(multi_palette)]
                            ls_mb = multi_styles[idx_mb % len(multi_styles)]
                            ax_dq.plot(t, mb_q, color=col_mb, linewidth=1.8, linestyle=ls_mb, label=f"Q(t) @ {mb_name}: {mb_pq_lbl} ({mb_q_base:.1f} MVAR)")
                else:
                    ax_dq.plot(t, q_curve, color=curve_col, linewidth=2.0, label=f"Q(t) @ {bus_name}: {pq_elem_label} ({q_base:.1f} MVAR)")
                    if has_bus_2 and len(sc_target.get("reactive_power_2_mvar", [])) == len(t):
                        q2_curve = np.array(sc_target["reactive_power_2_mvar"], dtype=float)
                        q2_base = float(q2_curve[0]) if len(q2_curve) > 0 else 0.0
                        pq2_lbl = sc_target.get("pq_measured_element_2") or bus_2_name
                        ax_dq.plot(t, q2_curve, color=curve_2_col, linewidth=1.8, linestyle="--", label=f"Q(t) @ {bus_2_name}: {pq2_lbl} ({q2_base:.1f} MVAR)")
                ax_dq.set_xlabel("Time (s)", color=txt_col, fontsize=7.5)
                ax_dq.set_ylabel("Reactive Power (MVAR)", color=txt_col, fontsize=7.5)
                ax_dq.set_title(
                    f"[{sc_code}] Reactive Power Q(t) — {title_bus_str}" if (has_multi_bus or has_bus_2) else f"[{sc_code}] Reactive Power Q(t) — {bus_name} ({pq_elem_label})",
                    color=txt_col, fontsize=8.5, fontweight="bold"
                )
                ax_dq.legend(facecolor=card_bg, edgecolor="none", labelcolor=txt_col, fontsize=6.0 if has_multi_bus else 6.5)

                fig_dyn.tight_layout()
                canvas_dyn.draw()

            current_dyn_state = {"sc_target": None, "gen_dyn_map": {}}

            def update_detailed_dyn_view(index):
                if not dyn_scenarios:
                    return
                code_sel = combo_dyn_select.itemData(index)
                sc_target = next((sc for sc in dyn_scenarios if sc.get("code") == code_sel), dyn_scenarios[0])
                event_type = sc_target.get("event_type", "SMR Trip")
                is_load_trip = "load" in event_type.lower()
                def_drop = 0.85 if "smr" in event_type.lower() else (0.65 if "gen" in event_type.lower() else (0.55 if is_load_trip else (0.52 if "n-2" in event_type.lower() else 0.40)))
                t, f_curve, v_kv_curve, v_pu_curve, nom_f, nom_kv, p_curve, q_curve, _ = get_curve_data(sc_target, default_drop=def_drop, is_rise=is_load_trip)

                gen_dyn_map = resolve_scenario_generator_dynamics(sc_target, t, f_curve, v_pu_curve, nom_f, nom_kv)
                current_dyn_state["sc_target"] = sc_target
                current_dyn_state["gen_dyn_map"] = gen_dyn_map

                bus_name = sc_target.get("monitored_bus_name") or sc_target.get("target_bus") or "PCC Bus"
                pq_elem_label = sc_target.get("pq_measured_element") or sc_target.get("target_element") or event_type
                default_lbl = f"Scenario Monitored ({bus_name} — {pq_elem_label})"

                gen_entries = []
                for g_nm, g_info in gen_dyn_map.items():
                    gp = g_info.get("active_power_mw", [])
                    p0 = float(gp[0]) if len(gp) > 0 else 0.0
                    g_bus = g_info.get("bus_name") or bus_name
                    g_lbl = f"Generator: {g_nm} @ {g_bus} ({p0:.1f} MW)"
                    gen_entries.append({"key": g_nm, "label": g_lbl})

                prev_keys = combo_dyn_gen_select.get_selected_keys()
                combo_dyn_gen_select.populate_options(
                    default_label=default_lbl,
                    generator_entries=gen_entries,
                    preserve_keys=prev_keys if prev_keys else ["__DEFAULT__"],
                )
                render_detailed_dyn_plots(sc_target, gen_dyn_map)

            def on_dyn_generator_selection_changed():
                sc_t = current_dyn_state.get("sc_target")
                if sc_t is not None:
                    render_detailed_dyn_plots(sc_t, current_dyn_state.get("gen_dyn_map") or {})

            combo_dyn_select.currentIndexChanged.connect(update_detailed_dyn_view)
            combo_dyn_gen_select.selectionChanged.connect(on_dyn_generator_selection_changed)
            update_detailed_dyn_view(0)

            tabs.addTab(tab_dyn, "📈 Dynamic RMS Transients (Interactive Scenario Inspector)")

            def update_active_tab_height(active_idx: int):
                cw = tabs.widget(active_idx)
                if cw is not None:
                    cw.layout().activate()
                    bar_h = tabs.tabBar().sizeHint().height() if tabs.tabBar() else 42
                    target_h = max(cw.sizeHint().height(), cw.minimumSizeHint().height()) + bar_h + 12
                    tabs.setFixedHeight(target_h)
                tabs.updateGeometry()
                self.main_content.updateGeometry()
                self.main_content.adjustSize()

            tabs.currentChanged.connect(update_active_tab_height)
            update_active_tab_height(tabs.currentIndex())

            self.content_box.addWidget(tabs)
            self.is_data_loaded = True

        except Exception as e:
            print("ERROR rendering dashboard:", e)
            traceback.print_exc()

    def on_table_row_clicked(self, row: int, col: int):
        if 0 <= row < len(self.scenarios_db):
            sc_data = self.scenarios_db[row]
            dialog = ScenarioDetailDialog(sc_data, self.is_dark, self)
            dialog.exec()

    def create_card(self, title: str, value: str, bg_color: str) -> QFrame:
        card = QFrame()
        card.setMinimumHeight(90)
        card.setStyleSheet(f"QFrame {{ background-color: {bg_color}; border-radius: 8px; padding: 12px; }}")
        l = QVBoxLayout(card)
        l.setContentsMargins(12, 12, 12, 12)
        l.setSpacing(4)
        
        t = QLabel(str(title))
        t.setStyleSheet("QLabel { color: #E2E8F0; font-size: 11px; font-weight: bold; background: transparent; }")
        
        v = QLabel(str(value))
        v.setStyleSheet("QLabel { color: #FFFFFF; font-size: 16px; font-weight: bold; background: transparent; }")
        
        t.setWordWrap(True)
        v.setWordWrap(True)

        l.addWidget(t)
        l.addWidget(v)
        return card

    def apply_styles(self):
        if self.is_dark:
            self.setStyleSheet("QScrollArea { border: none; background-color: #0B0F19; }")
            self.main_content.setStyleSheet("background-color: #0B0F19;")
            self.header.setStyleSheet("color: #F8FAFC;")
            self.card_history.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 8px;")
            self.lbl_hist_title.setStyleSheet("color: #38BDF8;")
            self.combo_history.setStyleSheet(
                "QComboBox { background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 4px 8px; }"
                "QComboBox QAbstractItemView { background-color: #0F172A; color: #F8FAFC; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #334155; border-radius: 6px; outline: 0px; padding: 4px; }"
                "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #F8FAFC; background-color: #0F172A; }"
                "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:hover { background-color: #1E293B; color: #F8FAFC; }"
            )
            self.btn_load_history.setStyleSheet("background-color: #16A34A; color: white; border: none; border-radius: 6px; padding: 6px 14px; font-weight: bold;")
            self.btn_browse_history.setStyleSheet("background-color: #475569; color: white; border: none; border-radius: 6px; padding: 6px 14px; font-weight: bold;")
        else:
            self.setStyleSheet("QScrollArea { border: none; background-color: #F8FAFC; }")
            self.main_content.setStyleSheet("background-color: #F8FAFC;")
            self.header.setStyleSheet("color: #0F172A;")
            self.card_history.setStyleSheet("background-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 8px;")
            self.lbl_hist_title.setStyleSheet("color: #0284C7;")
            self.combo_history.setStyleSheet(
                "QComboBox { background-color: #FFFFFF; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 4px 8px; }"
                "QComboBox QAbstractItemView { background-color: #FFFFFF; color: #0F172A; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; outline: 0px; padding: 4px; }"
                "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #0F172A; background-color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:hover { background-color: #E2E8F0; color: #0F172A; }"
            )
            self.btn_load_history.setStyleSheet("background-color: #16A34A; color: white; border: none; border-radius: 6px; padding: 6px 14px; font-weight: bold;")
            self.btn_browse_history.setStyleSheet("background-color: #64748B; color: white; border: none; border-radius: 6px; padding: 6px 14px; font-weight: bold;")

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self.apply_styles()
        if self.current_batch_results is None:
            self.render_empty_state()
        else:
            self.render_dashboard_from_batch_results(self.current_batch_results, is_history_load=self.is_history_load)
