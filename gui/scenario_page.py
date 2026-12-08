# -*- coding: utf-8 -*-
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, 
                             QFrame, QComboBox, QDoubleSpinBox, QMessageBox, QScrollArea, QProgressBar,
                             QApplication, QLineEdit, QListView)
from PySide6.QtCore import Qt, QEvent, Signal, QTimer
from PySide6.QtGui import QFont, QStandardItemModel, QStandardItem

from core.batch_runner import GridImpactBatchRunner


class _PopupSearchMixin:
    """
    Adds a live 🔍 Search input bar at the top of any QComboBox dropdown popup
    (works seamlessly for both single-select and checkable multi-select combos).
    """

    def _init_popup_search(self, placeholder: str = "🔍 Search component..."):
        self._search_placeholder = placeholder
        self._search_edit = None
        self._search_is_dark = True
        self._search_single_select = False
        self._setup_popup_search_bar()

    def _setup_popup_search_bar(self):
        view = self.view()
        if not isinstance(view, QListView):
            view = QListView(self)
            self.setView(view)
        container = view.parentWidget()
        if container is None or container.layout() is None:
            return
        if self._search_edit is None:
            self._search_edit = QLineEdit(container)
            self._search_edit.setObjectName("popupSearchBox")
            self._search_edit.setPlaceholderText(self._search_placeholder)
            self._search_edit.setClearButtonEnabled(True)
            self._search_edit.setMinimumHeight(30)
            self._search_edit.setFont(QFont("Segoe UI", 9.5))
            self._search_edit.textChanged.connect(self._filter_popup_rows)
            self._search_edit.installEventFilter(self)
            container.layout().insertWidget(0, self._search_edit)
            self.set_search_theme(self._search_is_dark)

    def set_search_theme(self, is_dark: bool):
        self._search_is_dark = bool(is_dark)
        if not self._search_edit:
            return
        if is_dark:
            self._search_edit.setStyleSheet(
                "QLineEdit#popupSearchBox { background-color: #1E293B; color: #F8FAFC; "
                "border: 1px solid #38BDF8; border-radius: 5px; padding: 4px 8px; margin: 4px 4px 2px 4px; }"
                "QLineEdit#popupSearchBox:focus { border: 1.5px solid #38BDF8; background-color: #0F172A; }"
            )
        else:
            self._search_edit.setStyleSheet(
                "QLineEdit#popupSearchBox { background-color: #F8FAFC; color: #0F172A; "
                "border: 1px solid #0284C7; border-radius: 5px; padding: 4px 8px; margin: 4px 4px 2px 4px; }"
                "QLineEdit#popupSearchBox:focus { border: 1.5px solid #0284C7; background-color: #FFFFFF; }"
            )

    def _filter_popup_rows(self, text: str):
        view = self.view()
        model = self.model()
        if not view or not model or not hasattr(view, "setRowHidden"):
            return
        tokens = [t for t in (text or "").strip().lower().split() if t]
        first_visible = -1
        for row in range(model.rowCount()):
            idx = model.index(row, self.modelColumn())
            item_text = str(model.data(idx, Qt.DisplayRole) or "").lower()
            matched = all(tok in item_text for tok in tokens) if tokens else True
            view.setRowHidden(row, not matched)
            if matched and first_visible == -1:
                first_visible = row
        if tokens and first_visible >= 0:
            view.setCurrentIndex(model.index(first_visible, self.modelColumn()))

    def _focus_search_box(self):
        if self._search_edit and self._search_edit.isVisible():
            self._search_edit.setFocus(Qt.PopupFocusReason)
            self._search_edit.selectAll()

    def _handle_search_event(self, obj, event) -> bool:
        if self._search_edit is not None and obj == self._search_edit:
            if event.type() == QEvent.KeyPress:
                if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self._search_single_select:
                    view = self.view()
                    model = self.model()
                    cur = view.currentIndex() if view else None
                    if cur and cur.isValid() and not view.isRowHidden(cur.row()):
                        self.setCurrentIndex(cur.row())
                        self.hidePopup()
                        return True
                    if model and view:
                        for r in range(model.rowCount()):
                            if not view.isRowHidden(r):
                                self.setCurrentIndex(r)
                                self.hidePopup()
                                return True
                elif event.key() == Qt.Key_Down and self.view():
                    self.view().setFocus()
                    return True
                elif event.key() == Qt.Key_Escape:
                    self.hidePopup()
                    return True
        return False

    def showPopup(self):
        self._setup_popup_search_bar()
        if self._search_edit:
            self._search_edit.blockSignals(True)
            self._search_edit.clear()
            self._search_edit.blockSignals(False)
        self._filter_popup_rows("")
        super().showPopup()
        QTimer.singleShot(0, self._focus_search_box)

    def hidePopup(self):
        super().hidePopup()
        if self._search_edit:
            self._search_edit.blockSignals(True)
            self._search_edit.clear()
            self._search_edit.blockSignals(False)
        self._filter_popup_rows("")


class SearchableComboBox(_PopupSearchMixin, QComboBox):
    """Single-select QComboBox with a live search bar inside its dropdown popup."""

    def __init__(self, parent=None, placeholder: str = "🔍 Search component..."):
        super().__init__(parent)
        self._init_popup_search(placeholder=placeholder)
        self._search_single_select = True

    def eventFilter(self, obj, event):
        if self._handle_search_event(obj, event):
            return True
        return super().eventFilter(obj, event)


class MultiSelectSubstationCombo(_PopupSearchMixin, QComboBox):
    """
    Checkable Multi-Select QComboBox with live search allowing users to search and select
    one or multiple Load Substation Buses simultaneously for Load Rejection scenarios (DYN-03..DYN-06).
    """
    selectionChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.lineEdit().setReadOnly(True)
        self.lineEdit().setCursor(Qt.PointingHandCursor)
        self._model = QStandardItemModel(self)
        self.setModel(self._model)
        self._substation_records = []
        self._init_popup_search(placeholder="🔍 Search load substation...")
        self.view().viewport().installEventFilter(self)
        self.lineEdit().installEventFilter(self)

    def eventFilter(self, obj, event):
        if self._handle_search_event(obj, event):
            return True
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
                    if not any(
                        self._model.item(i) and self._model.item(i).checkState() == Qt.Checked
                        for i in range(self._model.rowCount())
                    ) and self._model.rowCount() > 0:
                        self._model.item(0).setCheckState(Qt.Checked)
                    self._update_display_text()
                    self.selectionChanged.emit()
                    return True
        return super().eventFilter(obj, event)

    def clear(self):
        self._model.clear()
        self._substation_records = []
        if self.lineEdit():
            self.lineEdit().setText("")

    def populate_substations(self, substations: list, default_bus_name: str = ""):
        self.clear()
        self._substation_records = list(substations or [])
        default_clean = (default_bus_name or "").strip().lower()
        any_checked = False

        for rec in self._substation_records:
            b_name = str(rec.get("bus_name", ""))
            lbl = str(rec.get("label", b_name))
            item = QStandardItem(lbl)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            item.setData(b_name, Qt.UserRole)
            item.setData(rec, Qt.UserRole + 1)

            if default_clean and b_name.strip().lower() == default_clean and not any_checked:
                item.setData(Qt.Checked, Qt.CheckStateRole)
                any_checked = True
            else:
                item.setData(Qt.Unchecked, Qt.CheckStateRole)
            self._model.appendRow(item)

        if not any_checked and self._model.rowCount() > 0:
            self._model.item(0).setData(Qt.Checked, Qt.CheckStateRole)

        self._update_display_text()

    def get_selected_records(self) -> list:
        selected = []
        for i in range(self._model.rowCount()):
            it = self._model.item(i)
            if it and it.checkState() == Qt.Checked:
                rec = it.data(Qt.UserRole + 1)
                if isinstance(rec, dict):
                    selected.append(rec)
                else:
                    selected.append({"bus_name": str(it.data(Qt.UserRole) or it.text()), "total_mw": 0.0, "load_count": 1, "is_load_only": True})
        if not selected and self._model.rowCount() > 0:
            it0 = self._model.item(0)
            rec0 = it0.data(Qt.UserRole + 1)
            if isinstance(rec0, dict):
                selected.append(rec0)
            else:
                selected.append({"bus_name": str(it0.data(Qt.UserRole) or it0.text()), "total_mw": 0.0, "load_count": 1, "is_load_only": True})
        return selected

    def get_selected_bus_names(self) -> list:
        return [str(r.get("bus_name", "")) for r in self.get_selected_records() if r.get("bus_name")]

    def get_mapping_string(self) -> str:
        names = self.get_selected_bus_names()
        return " | ".join(names) if names else ""

    def currentText(self) -> str:
        return self.get_mapping_string()

    def _update_display_text(self):
        recs = self.get_selected_records()
        if not recs:
            self.lineEdit().setText("No Load Substation Selected")
            return
        if len(recs) == 1:
            r = recs[0]
            lbl = r.get("label") or f"{r.get('bus_name')} ({float(r.get('total_mw', 0.0)):.1f} MW)"
            self.lineEdit().setText(f"☑ {lbl}")
        else:
            names_str = ", ".join(str(r.get("bus_name", "")) for r in recs)
            tot_mw = sum(float(r.get("total_mw", 0.0) or 0.0) for r in recs)
            tot_loads = sum(int(r.get("load_count", 1) or 1) for r in recs)
            self.lineEdit().setText(
                f"☑ {names_str}  ({len(recs)} Substations | {tot_loads} Loads | Total: {tot_mw:.1f} MW)"
            )


class MultiSelectGeneratorCombo(_PopupSearchMixin, QComboBox):
    """
    Checkable Multi-Select QComboBox with live search allowing users to search and select
    one or multiple SMR Generator Units (toggled on/off in With/Without SMR scenarios and selectable for DYN-01/02).
    """
    selectionChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.lineEdit().setReadOnly(True)
        self.lineEdit().setCursor(Qt.PointingHandCursor)
        self._model = QStandardItemModel(self)
        self.setModel(self._model)
        self._init_popup_search(placeholder="🔍 Search generator...")
        self.view().viewport().installEventFilter(self)
        self.lineEdit().installEventFilter(self)

    def eventFilter(self, obj, event):
        if self._handle_search_event(obj, event):
            return True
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
                    if not any(
                        self._model.item(i) and self._model.item(i).checkState() == Qt.Checked
                        for i in range(self._model.rowCount())
                    ) and self._model.rowCount() > 0:
                        self._model.item(0).setCheckState(Qt.Checked)
                    self._update_display_text()
                    self.selectionChanged.emit()
                    return True
        return super().eventFilter(obj, event)

    def clear(self):
        self._model.clear()
        if self.lineEdit():
            self.lineEdit().setText("")

    def populate_generators(self, gen_names: list, default_checked_names: list = None):
        self.clear()
        gens = list(gen_names or [])
        default_set = {str(n).strip().lower() for n in (default_checked_names or []) if n}
        any_checked = False

        for g_name in gens:
            item = QStandardItem(g_name)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            item.setData(g_name, Qt.UserRole)
            if g_name.strip().lower() in default_set:
                item.setData(Qt.Checked, Qt.CheckStateRole)
                any_checked = True
            else:
                item.setData(Qt.Unchecked, Qt.CheckStateRole)
            self._model.appendRow(item)

        if not any_checked and self._model.rowCount() > 0:
            self._model.item(0).setData(Qt.Checked, Qt.CheckStateRole)

        self._update_display_text()

    def get_selected_names(self) -> list:
        selected = []
        for i in range(self._model.rowCount()):
            it = self._model.item(i)
            if it and it.checkState() == Qt.Checked:
                selected.append(str(it.data(Qt.UserRole) or it.text()))
        if not selected and self._model.rowCount() > 0:
            it0 = self._model.item(0)
            selected.append(str(it0.data(Qt.UserRole) or it0.text()))
        return selected

    def get_mapping_string(self) -> str:
        names = self.get_selected_names()
        return " | ".join(names) if names else ""

    def currentText(self) -> str:
        return self.get_mapping_string()

    def _update_display_text(self):
        names = self.get_selected_names()
        if not names:
            self.lineEdit().setText("No SMR Generator Selected")
        elif len(names) == 1:
            self.lineEdit().setText(f"☑ {names[0]}")
        else:
            self.lineEdit().setText(f"☑ {', '.join(names)}  ({len(names)} SMR Units Selected)")

class ScenarioPage(QScrollArea):
    def __init__(self, connector):
        super().__init__()
        self.connector = connector
        self.batch_runner = GridImpactBatchRunner(connector)
        self.is_dark = True
        self.latest_batch_results = None
        self.elements_loaded = False
        self._is_running_batch = False

        self.setWidgetResizable(True)
        self.main_content = QWidget()
        self.setWidget(self.main_content)

        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout(self.main_content)
        layout.setContentsMargins(36, 36, 36, 36)
        layout.setSpacing(20)

        header_box = QVBoxLayout()
        self.header = QLabel("Step 2: Universal Grid Mapper & 26-Scenario Assessment")
        self.header.setFont(QFont("Segoe UI", 18, QFont.Bold))
        self.desc = QLabel("Inspect smart auto-detection status (DETECTED / NOT DETECTED) or manually configure generators, multi-bus load substations, N-2 line trips, and operation scenarios.")
        self.desc.setFont(QFont("Segoe UI", 10))
        header_box.addWidget(self.header)
        header_box.addWidget(self.desc)
        layout.addLayout(header_box)

        # Target Grid Element Mapper Card with Status Badges
        self.card_mapper = QFrame()
        map_layout = QVBoxLayout(self.card_mapper)
        map_layout.setSpacing(12)

        mapper_hdr_row = QHBoxLayout()
        self.title_mapper = QLabel("1. Target Grid Element Mapper & Auto-Detection Status:")
        self.title_mapper.setFont(QFont("Segoe UI", 11, QFont.Bold))
        self.btn_rescan_grid = QPushButton("🔄 Re-Scan Grid Elements")
        self.btn_rescan_grid.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_rescan_grid.setMinimumHeight(30)
        self.btn_rescan_grid.setCursor(Qt.PointingHandCursor)
        self.btn_rescan_grid.setToolTip("Re-scan active PowerFactory project and reset mappings to auto-detected defaults")
        self.btn_rescan_grid.clicked.connect(self.refresh_element_mapping)
        mapper_hdr_row.addWidget(self.title_mapper)
        mapper_hdr_row.addStretch()
        mapper_hdr_row.addWidget(self.btn_rescan_grid)
        map_layout.addLayout(mapper_hdr_row)

        # 1. SMR Status & Multi-Select Dropdown
        box_smr = QHBoxLayout()
        self.lbl_smr = QLabel("1. SMR Generator Unit(s) ('SMR' / 'PLTN' — Multi-Unit Selection):")
        self.lbl_smr_status = QLabel("🟢 DETECTED")
        self.lbl_smr_status.setFont(QFont("Segoe UI", 9, QFont.Bold))
        box_smr.addWidget(self.lbl_smr)
        box_smr.addStretch()
        box_smr.addWidget(self.lbl_smr_status)

        self.combo_smr = MultiSelectGeneratorCombo()
        self.combo_smr.setFont(QFont("Segoe UI", 10))
        self.combo_smr.setMinimumHeight(36)
        self.combo_smr.selectionChanged.connect(self.on_smr_selection_changed)
        self.lbl_smr_msg = QLabel("Status message...")
        self.lbl_smr_msg.setFont(QFont("Segoe UI", 8))

        self.lbl_smr_trip_mode = QLabel("1b. SMR Trip Contingency Mode (DYN-01 & DYN-02):")
        self.combo_smr_trip_mode = QComboBox()
        self.combo_smr_trip_mode.setFont(QFont("Segoe UI", 10))
        self.combo_smr_trip_mode.setMinimumHeight(36)
        self.combo_smr_trip_mode.addItems([
            "Single SMR Unit N-1 (Trip First Selected SMR Unit)",
            "Simultaneous Plant Trip (Trip All Selected SMR Units)"
        ])

        map_layout.addLayout(box_smr)
        map_layout.addWidget(self.combo_smr)
        map_layout.addWidget(self.lbl_smr_msg)
        map_layout.addWidget(self.lbl_smr_trip_mode)
        map_layout.addWidget(self.combo_smr_trip_mode)

        # 2. PCC Substation Busbar Status & Dropdown (Short Circuit Location)
        box_pcc = QHBoxLayout()
        self.lbl_pcc = QLabel("2. PCC Substation Busbar (Short Circuit Location):")
        self.lbl_pcc_status = QLabel("🟢 DETECTED")
        self.lbl_pcc_status.setFont(QFont("Segoe UI", 9, QFont.Bold))
        box_pcc.addWidget(self.lbl_pcc)
        box_pcc.addStretch()
        box_pcc.addWidget(self.lbl_pcc_status)

        self.combo_pcc_bus = SearchableComboBox(placeholder="🔍 Search PCC busbar...")
        self.combo_pcc_bus.setFont(QFont("Segoe UI", 10))
        self.combo_pcc_bus.setMinimumHeight(36)
        self.lbl_pcc_msg = QLabel("Status message...")
        self.lbl_pcc_msg.setFont(QFont("Segoe UI", 8))

        map_layout.addLayout(box_pcc)
        map_layout.addWidget(self.combo_pcc_bus)
        map_layout.addWidget(self.lbl_pcc_msg)

        # 3. Non-SMR Gen Status & Dropdown
        box_non_smr = QHBoxLayout()
        self.lbl_non_smr = QLabel("3. Largest Non-SMR Generator (Max MW Capacity):")
        self.lbl_non_smr_status = QLabel("🟢 DETECTED")
        self.lbl_non_smr_status.setFont(QFont("Segoe UI", 9, QFont.Bold))
        box_non_smr.addWidget(self.lbl_non_smr)
        box_non_smr.addStretch()
        box_non_smr.addWidget(self.lbl_non_smr_status)

        self.combo_non_smr = SearchableComboBox(placeholder="🔍 Search non-SMR generator...")
        self.combo_non_smr.setFont(QFont("Segoe UI", 10))
        self.combo_non_smr.setMinimumHeight(36)
        self.lbl_non_smr_msg = QLabel("Status message...")
        self.lbl_non_smr_msg.setFont(QFont("Segoe UI", 8))

        map_layout.addLayout(box_non_smr)
        map_layout.addWidget(self.combo_non_smr)
        map_layout.addWidget(self.lbl_non_smr_msg)

        # 4. Load Substation Status & Multi-Select Dropdown
        box_load = QHBoxLayout()
        self.lbl_big_load = QLabel("4. Tripped Load Substation Bus(es) (Multi-Bus Selection — Loads Only Tripped):")
        self.lbl_load_status = QLabel("🟢 DETECTED")
        self.lbl_load_status.setFont(QFont("Segoe UI", 9, QFont.Bold))
        box_load.addWidget(self.lbl_big_load)
        box_load.addStretch()
        box_load.addWidget(self.lbl_load_status)

        self.combo_big_load = MultiSelectSubstationCombo()
        self.combo_big_load.setFont(QFont("Segoe UI", 10))
        self.combo_big_load.setMinimumHeight(36)
        self.combo_big_load.selectionChanged.connect(self.on_load_substation_selection_changed)
        self.lbl_load_msg = QLabel("Status message...")
        self.lbl_load_msg.setFont(QFont("Segoe UI", 8))

        map_layout.addLayout(box_load)
        map_layout.addWidget(self.combo_big_load)
        map_layout.addWidget(self.lbl_load_msg)

        # 5. Line Status & Dropdown
        box_line = QHBoxLayout()
        self.lbl_crit_line = QLabel("5. Tripped Transmission Line:")
        self.lbl_line_status = QLabel("🟢 DETECTED")
        self.lbl_line_status.setFont(QFont("Segoe UI", 9, QFont.Bold))
        box_line.addWidget(self.lbl_crit_line)
        box_line.addStretch()
        box_line.addWidget(self.lbl_line_status)

        self.combo_crit_line = SearchableComboBox(placeholder="🔍 Search transmission line...")
        self.combo_crit_line.setFont(QFont("Segoe UI", 10))
        self.combo_crit_line.setMinimumHeight(36)
        self.lbl_line_msg = QLabel("Status message...")
        self.lbl_line_msg.setFont(QFont("Segoe UI", 8))

        map_layout.addLayout(box_line)
        map_layout.addWidget(self.combo_crit_line)
        map_layout.addWidget(self.lbl_line_msg)

        # 5b. Second Critical Transmission Line Dropdown (for N-2 Line Trip)
        self.lbl_crit_line_2 = QLabel("5b. Second Tripped Transmission Line (Manual Selection for N-2 Line Trip):")
        self.combo_crit_line_2 = SearchableComboBox(placeholder="🔍 Search second transmission line...")
        self.combo_crit_line_2.setFont(QFont("Segoe UI", 10))
        self.combo_crit_line_2.setMinimumHeight(36)

        map_layout.addWidget(self.lbl_crit_line_2)
        map_layout.addWidget(self.combo_crit_line_2)

        layout.addWidget(self.card_mapper)

        # 2. Hybrid Load & Dynamic Simulation Settings Card
        self.card_load = QFrame()
        load_layout = QVBoxLayout(self.card_load)
        load_layout.setSpacing(12)

        self.title_load = QLabel("2. Operation Scenarios & Dynamic Simulation Settings:")
        self.title_load.setFont(QFont("Segoe UI", 11, QFont.Bold))

        box_scen = QHBoxLayout()
        self.lbl_scen_title = QLabel("6. Operation Scenarios ('Peak Load'/'WBP' vs 'Low Load'/'LWBP'):")
        self.lbl_scen_status = QLabel("🟢 DETECTED")
        self.lbl_scen_status.setFont(QFont("Segoe UI", 9, QFont.Bold))
        box_scen.addWidget(self.lbl_scen_title)
        box_scen.addStretch()
        box_scen.addWidget(self.lbl_scen_status)

        self.lbl_scen_msg = QLabel("Status message...")
        self.lbl_scen_msg.setFont(QFont("Segoe UI", 8))

        self.lbl_peak_scen = QLabel("Peak Load Operation Scenario (WBP / Maximum Load):")
        self.combo_peak_scen = SearchableComboBox(placeholder="🔍 Search Peak Load scenario...")
        self.combo_peak_scen.setFont(QFont("Segoe UI", 10))
        self.combo_peak_scen.setMinimumHeight(36)
        self.combo_peak_scen.currentTextChanged.connect(self.on_scenario_dropdown_changed)

        self.lbl_low_scen = QLabel("Low Load Operation Scenario (LWBP / Off-Peak Load):")
        self.combo_low_scen = SearchableComboBox(placeholder="🔍 Search Low Load scenario...")
        self.combo_low_scen.setFont(QFont("Segoe UI", 10))
        self.combo_low_scen.setMinimumHeight(36)
        self.combo_low_scen.currentTextChanged.connect(self.on_scenario_dropdown_changed)

        self.lbl_low_ratio = QLabel("Low Load Ratio (% of Peak Load Fallback):")
        self.spin_low_ratio = QDoubleSpinBox()
        self.spin_low_ratio.setFont(QFont("Segoe UI", 10))
        self.spin_low_ratio.setMinimumHeight(36)
        self.spin_low_ratio.setRange(30.0, 90.0)
        self.spin_low_ratio.setValue(60.0)
        self.spin_low_ratio.setSuffix(" %")

        self.lbl_sim_stop_time = QLabel("Dynamic RMS Simulation Stop Time (tstop in seconds):")
        self.spin_sim_stop_time = QDoubleSpinBox()
        self.spin_sim_stop_time.setFont(QFont("Segoe UI", 10))
        self.spin_sim_stop_time.setMinimumHeight(36)
        self.spin_sim_stop_time.setRange(1.5, 120.0)
        self.spin_sim_stop_time.setSingleStep(1.0)
        self.spin_sim_stop_time.setDecimals(1)
        self.spin_sim_stop_time.setValue(5.0)
        self.spin_sim_stop_time.setSuffix(" s")

        load_layout.addWidget(self.title_load)
        load_layout.addLayout(box_scen)
        load_layout.addWidget(self.lbl_scen_msg)
        load_layout.addWidget(self.lbl_peak_scen)
        load_layout.addWidget(self.combo_peak_scen)
        load_layout.addWidget(self.lbl_low_scen)
        load_layout.addWidget(self.combo_low_scen)
        load_layout.addWidget(self.lbl_low_ratio)
        load_layout.addWidget(self.spin_low_ratio)
        load_layout.addWidget(self.lbl_sim_stop_time)
        load_layout.addWidget(self.spin_sim_stop_time)
        layout.addWidget(self.card_load)

        # 3. Batch Launcher Card
        self.card_run = QFrame()
        run_layout = QVBoxLayout(self.card_run)
        run_layout.setSpacing(12)

        self.btn_run_22 = QPushButton("Execute All 26 Impact Assessment Scenarios")
        self.btn_run_22.setFont(QFont("Segoe UI", 11, QFont.Bold))
        self.btn_run_22.setMinimumHeight(46)
        self.btn_run_22.clicked.connect(self.run_22_scenarios)

        self.progress_bar = QProgressBar()
        self.progress_bar.setMinimumHeight(22)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)

        self.lbl_status_log = QLabel("Status: Ready to execute 26 scenarios.")
        self.lbl_status_log.setFont(QFont("Segoe UI", 9))

        run_layout.addWidget(self.btn_run_22)
        run_layout.addWidget(self.progress_bar)
        run_layout.addWidget(self.lbl_status_log)
        layout.addWidget(self.card_run)

        layout.addStretch()
        self.apply_styles()

    def update_badge(self, label_status: QLabel, label_msg: QLabel, is_detected: bool, msg: str):
        label_msg.setText(msg)
        if is_detected:
            label_status.setText("🟢 DETECTED")
            label_status.setStyleSheet("color: #38A169; font-weight: bold;" if self.is_dark else "color: #15803D; font-weight: bold;")
            label_msg.setStyleSheet("color: #38BDF8;" if self.is_dark else "color: #0284C7;")
        else:
            label_status.setText("⚠️ NOT DETECTED (MANUAL FALLBACK)")
            label_status.setStyleSheet("color: #DD6B20; font-weight: bold;" if self.is_dark else "color: #C2410C; font-weight: bold;")
            label_msg.setStyleSheet("color: #CBD5E1;" if self.is_dark else "color: #475569;")

    def refresh_element_mapping(self):
        """Executes 5-point smart auto-detection and populates status badges."""
        # Reset manual overrides when refreshing from project
        self.connector.user_selected_peak_scen = None
        self.connector.user_selected_low_scen = None

        grid = self.connector.get_grid_elements()
        gens = grid.get("generators", [])
        buses = grid.get("buses", [])
        loads = grid.get("loads_list", [])
        load_substations = grid.get("load_substations", [])
        lines = grid.get("lines", [])
        scenarios = grid.get("scenarios", [])

        auto_targets = self.connector.auto_detect_5_targets()

        self.combo_smr.clear()
        self.combo_pcc_bus.clear()
        self.combo_non_smr.clear()
        self.combo_big_load.clear()
        self.combo_crit_line.clear()
        self.combo_crit_line_2.clear()

        self.combo_peak_scen.blockSignals(True)
        self.combo_low_scen.blockSignals(True)
        self.combo_peak_scen.clear()
        self.combo_low_scen.clear()

        smr_defaults = auto_targets.get("smr_gens") or ([auto_targets["smr_gen"]] if auto_targets.get("smr_gen") else [])
        if gens:
            self.combo_smr.populate_generators(gens, smr_defaults)
            self.combo_non_smr.addItems(gens)
            if auto_targets["largest_non_smr_gen"] in gens:
                self.combo_non_smr.setCurrentText(auto_targets["largest_non_smr_gen"])
        else:
            fallback_smr = smr_defaults if smr_defaults else [auto_targets["smr_gen"]]
            self.combo_smr.populate_generators(fallback_smr, fallback_smr)
            self.combo_non_smr.addItem(auto_targets["largest_non_smr_gen"])

        if buses:
            self.combo_pcc_bus.addItems(buses)
            if auto_targets.get("pcc_bus") in buses:
                self.combo_pcc_bus.setCurrentText(auto_targets["pcc_bus"])
        else:
            self.combo_pcc_bus.addItem(auto_targets.get("pcc_bus", "Air Anyir"))

        if load_substations:
            self.combo_big_load.populate_substations(load_substations, auto_targets.get("biggest_load", ""))
        elif loads:
            fallback_subs = [
                {"bus_name": ld_nm, "total_mw": 0.0, "load_count": 1, "is_load_only": True, "label": ld_nm}
                for ld_nm in loads
            ]
            self.combo_big_load.populate_substations(fallback_subs, auto_targets.get("biggest_load", ""))
        else:
            def_ld = auto_targets.get("biggest_load", "Biggest Load")
            self.combo_big_load.populate_substations(
                [{"bus_name": def_ld, "total_mw": 0.0, "load_count": 1, "is_load_only": True, "label": def_ld}],
                def_ld
            )

        if lines:
            self.combo_crit_line.addItems(lines)
            self.combo_crit_line_2.addItems(lines)
            if auto_targets["critical_line"] in lines:
                self.combo_crit_line.setCurrentText(auto_targets["critical_line"])
            # Default second critical line to another distinct line if available
            first_line = self.combo_crit_line.currentText()
            second_line = next((l for l in lines if l != first_line), first_line)
            if second_line in lines:
                self.combo_crit_line_2.setCurrentText(second_line)
        else:
            self.combo_crit_line.addItem(auto_targets["critical_line"])
            self.combo_crit_line_2.addItem(auto_targets["critical_line"])

        fallback_opt = "[None / Use % Load Scaling Fallback]"
        scen_items = list(scenarios) if scenarios else []
        for auto_s in (auto_targets.get("peak_scenario"), auto_targets.get("low_scenario")):
            if auto_s and auto_s not in scen_items and auto_targets.get("scenarios_detected"):
                scen_items.append(auto_s)
        if fallback_opt not in scen_items:
            scen_items.append(fallback_opt)

        self.combo_peak_scen.addItems(scen_items)
        self.combo_low_scen.addItems(scen_items)

        if auto_targets.get("scenarios_detected") and auto_targets.get("peak_scenario") in scen_items:
            self.combo_peak_scen.setCurrentText(auto_targets["peak_scenario"])
        else:
            self.combo_peak_scen.setCurrentText(fallback_opt)

        if auto_targets.get("scenarios_detected") and auto_targets.get("low_scenario") in scen_items:
            self.combo_low_scen.setCurrentText(auto_targets["low_scenario"])
        else:
            self.combo_low_scen.setCurrentText(fallback_opt)

        self.combo_peak_scen.blockSignals(False)
        self.combo_low_scen.blockSignals(False)

        self.update_badge(self.lbl_smr_status, self.lbl_smr_msg, auto_targets["smr_detected"], auto_targets["smr_msg"])
        self.update_badge(self.lbl_pcc_status, self.lbl_pcc_msg, auto_targets.get("pcc_detected", True), auto_targets.get("pcc_msg", "Detected PCC Substation Busbar"))
        self.update_badge(self.lbl_non_smr_status, self.lbl_non_smr_msg, auto_targets["non_smr_detected"], auto_targets["non_smr_msg"])
        self.update_badge(self.lbl_load_status, self.lbl_load_msg, auto_targets["load_detected"], auto_targets["load_msg"])
        self.update_badge(self.lbl_line_status, self.lbl_line_msg, auto_targets["line_detected"], auto_targets["line_msg"])
        self.update_badge(self.lbl_scen_status, self.lbl_scen_msg, auto_targets["scenarios_detected"], auto_targets["scen_msg"])

        self.elements_loaded = True

    def on_smr_selection_changed(self):
        """Updates the SMR status badge when user checks/unchecks SMR generators."""
        names = self.combo_smr.get_selected_names()
        if not names:
            return
        if len(names) == 1:
            msg = f"Selected SMR Unit: '{names[0]}' (Toggled in With/Without SMR scenarios)"
        else:
            msg = f"Selected {len(names)} SMR Units: [{', '.join(names)}] (All toggled together in With/Without SMR)"
        self.update_badge(self.lbl_smr_status, self.lbl_smr_msg, True, msg)

    def on_load_substation_selection_changed(self):
        """Updates the Load Substation status message when user checks/unchecks substations."""
        recs = self.combo_big_load.get_selected_records()
        if not recs:
            return
        names_str = ", ".join(str(r.get("bus_name", "")) for r in recs)
        tot_mw = sum(float(r.get("total_mw", 0.0) or 0.0) for r in recs)
        tot_loads = sum(int(r.get("load_count", 1) or 1) for r in recs)
        all_pure = all(bool(r.get("is_load_only", True)) for r in recs)
        tag = "Load-Only Substations" if all_pure else "Substations (Only Loads Tripped, Generators Preserved)"
        self.update_badge(
            self.lbl_load_status,
            self.lbl_load_msg,
            True,
            f"Selected {len(recs)} {tag}: [{names_str}] — Total Tripped Demand: {tot_mw:.1f} MW ({tot_loads} Load{'s' if tot_loads > 1 else ''})"
        )

    def on_scenario_dropdown_changed(self, _text: str = ""):
        """Updates connector scenario bindings and status badge when user manually selects a scenario."""
        peak_sel = self.combo_peak_scen.currentText()
        low_sel = self.combo_low_scen.currentText()
        if not peak_sel and not low_sel:
            return
        self.connector.set_selected_scenarios(peak_sel, low_sel)
        using_native = not (peak_sel.startswith("[None") and low_sel.startswith("[None"))
        if using_native:
            self.update_badge(
                self.lbl_scen_status,
                self.lbl_scen_msg,
                True,
                f"Active Operation Scenarios: Peak='{peak_sel}' | Low='{low_sel}'"
            )
        else:
            self.update_badge(
                self.lbl_scen_status,
                self.lbl_scen_msg,
                False,
                "Manual Fallback Active (Using Percentage Scaling Fallback 100% Peak / Low Ratio %)"
            )

    def run_22_scenarios(self):
        if self._is_running_batch:
            return
        if not self.elements_loaded:
            self.refresh_element_mapping()

        if not self.connector.is_connected:
            reply = QMessageBox.question(
                self, 
                "PowerFactory Connection Notice", 
                "DIgSILENT PowerFactory live API is not currently connected.\n\n"
                "Would you like to execute the 26-Scenario Assessment in Grid Simulation Mode?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes
            )
            if reply != QMessageBox.Yes:
                return

        peak_scen_sel = self.combo_peak_scen.currentText()
        low_scen_sel = self.combo_low_scen.currentText()
        self.connector.set_selected_scenarios(peak_scen_sel, low_scen_sel)

        selected_smrs = self.combo_smr.get_selected_names()
        if self.combo_smr_trip_mode.currentIndex() == 1:
            smr_trip_target = self.combo_smr.get_mapping_string()
        else:
            smr_trip_target = selected_smrs[0] if selected_smrs else self.combo_smr.get_mapping_string()

        mapping = {
            "smr_gen": self.combo_smr.get_mapping_string(),
            "smr_gens": selected_smrs,
            "smr_trip_target": smr_trip_target,
            "pcc_bus": self.combo_pcc_bus.currentText(),
            "largest_non_smr_gen": self.combo_non_smr.currentText(),
            "biggest_load": self.combo_big_load.get_mapping_string(),
            "biggest_load_buses": self.combo_big_load.get_selected_bus_names(),
            "critical_line": self.combo_crit_line.currentText(),
            "critical_line_2": self.combo_crit_line_2.currentText(),
            "peak_scenario": peak_scen_sel,
            "low_scenario": low_scen_sel
        }

        low_ratio = self.spin_low_ratio.value() / 100.0
        sim_stop_time_sec = float(self.spin_sim_stop_time.value())

        def update_progress(pct: int, msg: str):
            self.progress_bar.setValue(pct)
            self.lbl_status_log.setText(f"Status: [{pct}%] {msg}")
            QApplication.processEvents()

        main_win = self.window()
        self._is_running_batch = True
        self.btn_run_22.setEnabled(False)
        self.card_mapper.setEnabled(False)
        self.card_load.setEnabled(False)
        if hasattr(main_win, "sidebar"):
            main_win.sidebar.setEnabled(False)

        try:
            results = self.batch_runner.run_all_22_scenarios(
                mapping,
                low_ratio,
                update_progress,
                sim_duration_sec=sim_stop_time_sec
            )
        finally:
            self._is_running_batch = False
            self.btn_run_22.setEnabled(True)
            self.card_mapper.setEnabled(True)
            self.card_load.setEnabled(True)
            if hasattr(main_win, "sidebar"):
                main_win.sidebar.setEnabled(True)

        self.latest_batch_results = results

        if hasattr(main_win, "dashboard_page"):
            main_win.dashboard_page.set_batch_results(results)

        total_cnt = int(results.get("total_count", 26) or 26)
        sim_err_cnt = int(results.get("sim_error_count", 0) or 0)
        sim_ok_cnt = int(results.get("sim_success_count", total_cnt - sim_err_cnt))

        if sim_err_cnt > 0:
            err_samples = []
            seen_errs = set()
            for sc in results.get("scenarios", []):
                if sc.get("sim_success") is False or sc.get("status") == "SIMULATION ERROR":
                    e_msg = (sc.get("sim_error") or sc.get("failure_reason") or "Simulation failed.").strip()
                    if e_msg not in seen_errs:
                        seen_errs.add(e_msg)
                        err_samples.append(f"• [{sc.get('code')}] {e_msg}")
                    if len(err_samples) >= 3:
                        break
            err_block = "\n".join(err_samples) if err_samples else "• PowerFactory calculation did not converge."
            self.lbl_status_log.setText(
                f"Status: ⚠️ Finished with {sim_err_cnt} PowerFactory Simulation Error(s) ({sim_ok_cnt}/{total_cnt} Succeeded)."
            )
            QMessageBox.warning(
                self,
                "PowerFactory Simulation Errors Detected",
                f"⚠️ {sim_err_cnt} of {total_cnt} scenarios FAILED to execute in DIgSILENT PowerFactory!\n\n"
                f"• Project: {results['project_name']}\n"
                f"• PowerFactory Execution Succeeded: {sim_ok_cnt} / {total_cnt}\n"
                f"• PowerFactory Solver / Model Errors: {sim_err_cnt} / {total_cnt}\n"
                f"• ESDM Grid Code Compliant: {results['passed_count']} / {total_cnt}\n\n"
                f"PowerFactory Error Diagnostic(s):\n"
                f"{err_block}\n\n"
                f"Navigate to 'Step 3: Visual Dashboard' to inspect which scenarios failed and why."
            )
        else:
            mode_lbl = "in PowerFactory" if results.get("pf_online") else "in Grid Simulation Mode"
            exec_lbl = "PowerFactory Execution" if results.get("pf_online") else "Simulation Execution"
            self.lbl_status_log.setText(
                f"Status: ✅ All {total_cnt} scenarios executed {mode_lbl} ({results['passed_count']}/{total_cnt} Compliant)."
            )
            QMessageBox.information(
                self,
                "Batch Assessment Complete",
                f"✅ All {total_cnt} Assessment Scenarios Executed Successfully {mode_lbl}!\n\n"
                f"• Project: {results['project_name']}\n"
                f"• {exec_lbl}: {sim_ok_cnt} / {total_cnt} Succeeded\n"
                f"• Fault PCC Bus: {mapping['pcc_bus']}\n"
                f"• Dynamic RMS Stop Time: {sim_stop_time_sec:.1f} s\n"
                f"• ESDM Compliant: {results['passed_count']} / {total_cnt}\n\n"
                f"Navigate to 'Step 3: Visual Dashboard' to inspect the Master Compliance Matrix & Comparative Charts!"
            )

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self.apply_styles()

    def apply_styles(self):
        cards = [self.card_mapper, self.card_load, self.card_run]
        titles = [self.title_mapper, self.title_load]
        sublabels = [
            self.lbl_smr, self.lbl_smr_trip_mode, self.lbl_pcc, self.lbl_non_smr, self.lbl_big_load,
            self.lbl_crit_line, self.lbl_crit_line_2, self.lbl_scen_title,
            self.lbl_peak_scen, self.lbl_low_scen,
            self.lbl_low_ratio, self.lbl_sim_stop_time
        ]
        combos = [
            self.combo_smr, self.combo_smr_trip_mode, self.combo_pcc_bus, self.combo_non_smr, self.combo_big_load,
            self.combo_crit_line, self.combo_crit_line_2, self.combo_peak_scen, self.combo_low_scen
        ]

        if self.is_dark:
            self.setStyleSheet("QScrollArea { border: none; background-color: #0B0F19; }")
            self.main_content.setStyleSheet("background-color: #0B0F19;")
            self.header.setStyleSheet("color: #F8FAFC;")
            self.desc.setStyleSheet("color: #94A3B8;")

            for c in cards:
                c.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 10px; padding: 20px;")
            for t in titles:
                t.setStyleSheet("color: #38BDF8;")
            for s in sublabels:
                s.setStyleSheet("color: #F8FAFC; font-weight: bold; font-size: 11px;")

            combo_style = (
                "QComboBox { background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 6px 12px; }"
                "QComboBox QAbstractItemView { background-color: #0F172A; color: #F8FAFC; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #334155; border-radius: 6px; outline: 0px; padding: 4px; }"
                "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #F8FAFC; background-color: #0F172A; }"
                "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:hover { background-color: #1E293B; color: #F8FAFC; }"
            )
            for cb in combos:
                cb.setStyleSheet(combo_style)
                if hasattr(cb, "set_search_theme"):
                    cb.set_search_theme(self.is_dark)
            spin_style_dark = "background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 6px 12px;"
            self.spin_low_ratio.setStyleSheet(spin_style_dark)
            self.spin_sim_stop_time.setStyleSheet(spin_style_dark)

            self.btn_rescan_grid.setStyleSheet("background-color: #334155; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 5px 12px;")
            self.btn_run_22.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 10px;")
            self.lbl_status_log.setStyleSheet("color: #94A3B8;")
        else:
            self.setStyleSheet("QScrollArea { border: none; background-color: #F8FAFC; }")
            self.main_content.setStyleSheet("background-color: #F8FAFC;")
            self.header.setStyleSheet("color: #0F172A;")
            self.desc.setStyleSheet("color: #475569;")

            for c in cards:
                c.setStyleSheet("background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 10px; padding: 20px;")
            for t in titles:
                t.setStyleSheet("color: #0284C7;")
            for s in sublabels:
                s.setStyleSheet("color: #0F172A; font-weight: bold; font-size: 11px;")

            combo_style = (
                "QComboBox { background-color: #FFFFFF; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 6px 12px; }"
                "QComboBox QAbstractItemView { background-color: #FFFFFF; color: #0F172A; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; outline: 0px; padding: 4px; }"
                "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #0F172A; background-color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:hover { background-color: #E2E8F0; color: #0F172A; }"
            )
            for cb in combos:
                cb.setStyleSheet(combo_style)
                if hasattr(cb, "set_search_theme"):
                    cb.set_search_theme(self.is_dark)
            spin_style_light = "background-color: #F8FAFC; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 6px 12px;"
            self.spin_low_ratio.setStyleSheet(spin_style_light)
            self.spin_sim_stop_time.setStyleSheet(spin_style_light)

            self.btn_rescan_grid.setStyleSheet("background-color: #E2E8F0; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 5px 12px;")
            self.btn_run_22.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 10px;")
            self.lbl_status_log.setStyleSheet("color: #475569;")
