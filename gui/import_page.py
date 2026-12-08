# -*- coding: utf-8 -*-
import os
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, 
                             QFileDialog, QFrame, QMessageBox, QLineEdit, QComboBox, QScrollArea,
                             QSpinBox, QListWidget)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont

from gui.scenario_page import SearchableComboBox

class ImportPage(QScrollArea):
    def __init__(self, connector):
        super().__init__()
        self.connector = connector
        self.selected_file_path = None
        self.is_dark = True

        self.setWidgetResizable(True)
        self.main_content = QWidget()
        self.setWidget(self.main_content)

        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout(self.main_content)
        layout.setContentsMargins(36, 36, 36, 36)
        layout.setSpacing(20)

        header_box = QVBoxLayout()
        self.header = QLabel("Step 1: PowerFactory Environment & Project Import")
        self.header.setFont(QFont("Segoe UI", 18, QFont.Bold))
        self.desc = QLabel("Connect to DIgSILENT PowerFactory, activate an installed project database, or import a custom .pfd archive.")
        self.desc.setFont(QFont("Segoe UI", 10))
        header_box.addWidget(self.header)
        header_box.addWidget(self.desc)
        layout.addLayout(header_box)

        # API Folder Setup Card
        self.card_api = QFrame()
        api_layout = QVBoxLayout(self.card_api)
        api_layout.setSpacing(12)

        self.lbl_api_title = QLabel("1. PowerFactory Python API Folder Path:")
        self.lbl_api_title.setFont(QFont("Segoe UI", 11, QFont.Bold))

        api_input_box = QHBoxLayout()
        self.txt_api_path = QLineEdit(self.connector.pf_path)
        self.txt_api_path.setFont(QFont("Segoe UI", 10))
        self.txt_api_path.setMinimumHeight(36)

        self.btn_browse_api = QPushButton("Browse API Folder...")
        self.btn_browse_api.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_browse_api.setMinimumHeight(36)
        self.btn_browse_api.clicked.connect(self.browse_api_folder)

        self.btn_connect_api = QPushButton("Reconnect API")
        self.btn_connect_api.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_connect_api.setMinimumHeight(36)
        self.btn_connect_api.clicked.connect(self.reconnect_api)

        api_input_box.addWidget(self.txt_api_path)
        api_input_box.addWidget(self.btn_browse_api)
        api_input_box.addWidget(self.btn_connect_api)

        api_layout.addWidget(self.lbl_api_title)
        api_layout.addLayout(api_input_box)
        layout.addWidget(self.card_api)

        # Database Project Selector Card
        self.card_db = QFrame()
        db_layout = QVBoxLayout(self.card_db)
        db_layout.setSpacing(12)

        self.lbl_db_title = QLabel("2. Select Installed PowerFactory Project Database:")
        self.lbl_db_title.setFont(QFont("Segoe UI", 11, QFont.Bold))

        db_input_box = QHBoxLayout()
        self.combo_projects = SearchableComboBox(placeholder="🔍 Search PowerFactory project...")
        self.combo_projects.setFont(QFont("Segoe UI", 10))
        self.combo_projects.setMinimumHeight(36)

        self.btn_refresh_projects = QPushButton("🔄 Refresh Projects")
        self.btn_refresh_projects.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_refresh_projects.setMinimumHeight(36)
        self.btn_refresh_projects.clicked.connect(self.refresh_installed_projects)

        self.btn_activate_project = QPushButton("✅ Activate Selected Project")
        self.btn_activate_project.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_activate_project.setMinimumHeight(36)
        self.btn_activate_project.clicked.connect(self.activate_selected_project)

        db_input_box.addWidget(self.combo_projects)
        db_input_box.addWidget(self.btn_refresh_projects)
        db_input_box.addWidget(self.btn_activate_project)

        db_layout.addWidget(self.lbl_db_title)
        db_layout.addLayout(db_input_box)
        layout.addWidget(self.card_db)

        # Custom PFD Import Card
        self.card_pfd = QFrame()
        pfd_layout = QVBoxLayout(self.card_pfd)
        pfd_layout.setSpacing(12)

        self.lbl_pfd_title = QLabel("3. Import Custom PowerFactory Project File (.pfd):")
        self.lbl_pfd_title.setFont(QFont("Segoe UI", 11, QFont.Bold))

        pfd_input_box = QHBoxLayout()
        self.txt_pfd_path = QLineEdit()
        self.txt_pfd_path.setPlaceholderText("Select custom .pfd file...")
        self.txt_pfd_path.setFont(QFont("Segoe UI", 10))
        self.txt_pfd_path.setMinimumHeight(36)

        self.btn_browse_pfd = QPushButton("Browse .pfd File...")
        self.btn_browse_pfd.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_browse_pfd.setMinimumHeight(36)
        self.btn_browse_pfd.clicked.connect(self.browse_pfd_file)

        self.btn_load_pfd = QPushButton("Load & Import .pfd")
        self.btn_load_pfd.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_load_pfd.setMinimumHeight(36)
        self.btn_load_pfd.clicked.connect(self.import_pfd)

        pfd_input_box.addWidget(self.txt_pfd_path)
        pfd_input_box.addWidget(self.btn_browse_pfd)
        pfd_input_box.addWidget(self.btn_load_pfd)

        pfd_layout.addWidget(self.lbl_pfd_title)
        pfd_layout.addLayout(pfd_input_box)
        layout.addWidget(self.card_pfd)

        # SMR Template Injection Card (Built-in SMR_v5.dz, Multi-Unit / Multi-Bus)
        self.card_smr = QFrame()
        smr_layout = QVBoxLayout(self.card_smr)
        smr_layout.setSpacing(10)

        self.lbl_smr_title = QLabel("4. Add SMR Units to Model (Built-in Template: SMR_v5.dz):")
        self.lbl_smr_title.setFont(QFont("Segoe UI", 11, QFont.Bold))

        self.lbl_smr_tpl_info = QLabel(
            "Built-in Template (SMR_v5.dz): 45 MW / 52.94 MVA NuScale Synchronous Gen + SEXS AVR + gov_iPWR_v1 & iPWR Plant Control + 150/13.8 kV (60 MVA) GSU Trafo. "
            "Connect to any HV POI busbar; repeat to place multiple SMR units on the same or different HV buses."
        )
        self.lbl_smr_tpl_info.setFont(QFont("Segoe UI", 9))
        self.lbl_smr_tpl_info.setWordWrap(True)

        smr_ctrl_box = QHBoxLayout()
        smr_ctrl_box.setSpacing(10)

        self.lbl_poi_bus = QLabel("HV Busbar (POI):")
        self.lbl_poi_bus.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.combo_poi_bus = SearchableComboBox(placeholder="🔍 Search HV POI busbar...")
        self.combo_poi_bus.setFont(QFont("Segoe UI", 10))
        self.combo_poi_bus.setMinimumHeight(36)
        self.combo_poi_bus.setMinimumWidth(240)

        self.lbl_smr_count = QLabel("Units:")
        self.lbl_smr_count.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.spin_smr_count = QSpinBox()
        self.spin_smr_count.setFont(QFont("Segoe UI", 10))
        self.spin_smr_count.setMinimumHeight(36)
        self.spin_smr_count.setRange(1, 20)
        self.spin_smr_count.setValue(1)
        self.spin_smr_count.setSuffix(" x 45 MW")

        self.btn_add_smr = QPushButton("➕ Add SMR Unit(s)")
        self.btn_add_smr.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_add_smr.setMinimumHeight(36)
        self.btn_add_smr.clicked.connect(self.add_smr_units)

        smr_ctrl_box.addWidget(self.lbl_poi_bus)
        smr_ctrl_box.addWidget(self.combo_poi_bus, 1)
        smr_ctrl_box.addWidget(self.lbl_smr_count)
        smr_ctrl_box.addWidget(self.spin_smr_count)
        smr_ctrl_box.addWidget(self.btn_add_smr)

        self.lbl_injected_smr = QLabel("Injected SMR Units in Active Project (0 units):")
        self.lbl_injected_smr.setFont(QFont("Segoe UI", 9, QFont.Bold))

        self.list_injected_smrs = QListWidget()
        self.list_injected_smrs.setFont(QFont("Segoe UI", 9))
        self.list_injected_smrs.setFixedHeight(96)

        smr_btn_row = QHBoxLayout()
        self.btn_remove_smr = QPushButton("🗑 Remove Selected Unit")
        self.btn_remove_smr.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_remove_smr.setMinimumHeight(32)
        self.btn_remove_smr.clicked.connect(self.remove_selected_smr)

        self.btn_remove_all_smr = QPushButton("🧹 Remove All Injected SMRs")
        self.btn_remove_all_smr.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.btn_remove_all_smr.setMinimumHeight(32)
        self.btn_remove_all_smr.clicked.connect(self.remove_all_smrs)

        smr_btn_row.addWidget(self.btn_remove_smr)
        smr_btn_row.addWidget(self.btn_remove_all_smr)
        smr_btn_row.addStretch()

        smr_layout.addWidget(self.lbl_smr_title)
        smr_layout.addWidget(self.lbl_smr_tpl_info)
        smr_layout.addLayout(smr_ctrl_box)
        smr_layout.addWidget(self.lbl_injected_smr)
        smr_layout.addWidget(self.list_injected_smrs)
        smr_layout.addLayout(smr_btn_row)
        layout.addWidget(self.card_smr)

        # Active Model Info Card
        self.card_info = QFrame()
        info_layout = QVBoxLayout(self.card_info)
        info_layout.setSpacing(8)

        self.lbl_info_title = QLabel("Active Grid Model Status Summary:")
        self.lbl_info_title.setFont(QFont("Segoe UI", 11, QFont.Bold))

        self.lbl_status = QLabel("Checking connection...")
        self.lbl_status.setFont(QFont("Segoe UI", 10))
        self.lbl_buses = QLabel("Substation Buses: --")
        self.lbl_buses.setFont(QFont("Segoe UI", 10))
        self.lbl_gens = QLabel("Generators: --")
        self.lbl_gens.setFont(QFont("Segoe UI", 10))
        self.lbl_lines = QLabel("Transmission Lines: --")
        self.lbl_lines.setFont(QFont("Segoe UI", 10))

        info_layout.addWidget(self.lbl_info_title)
        info_layout.addWidget(self.lbl_status)
        info_layout.addWidget(self.lbl_buses)
        info_layout.addWidget(self.lbl_gens)
        info_layout.addWidget(self.lbl_lines)

        layout.addWidget(self.card_info)
        layout.addStretch()

        self.refresh_installed_projects()
        self.refresh_smr_injection_panel()
        self.update_summary_display()
        self.apply_styles()

    def notify_main_window_of_project_change(self):
        main_win = self.window()
        if hasattr(main_win, "scenario_page"):
            main_win.scenario_page.latest_batch_results = None
            main_win.scenario_page.progress_bar.setValue(0)
            main_win.scenario_page.lbl_status_log.setText("Status: Ready to execute 26 scenarios.")
            main_win.scenario_page.elements_loaded = False
            main_win.scenario_page.refresh_element_mapping()
        if hasattr(main_win, "dashboard_page") and not getattr(main_win.dashboard_page, "is_history_load", False):
            main_win.dashboard_page.current_batch_results = None
            main_win.dashboard_page.render_empty_state()

    def browse_api_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select PowerFactory Python 3.12 API Folder", self.connector.pf_path)
        if folder:
            self.txt_api_path.setText(folder)

    def reconnect_api(self):
        path = self.txt_api_path.text().strip()
        if self.connector.set_custom_api_path(path):
            QMessageBox.information(self, "Connected", f"✅ Connected to PowerFactory API at:\n{path}")
            self.refresh_installed_projects()
            self.refresh_smr_injection_panel()
            self.update_summary_display()
            self.notify_main_window_of_project_change()
        else:
            QMessageBox.critical(self, "Connection Failed", f"❌ Failed to connect at:\n{path}\n\nDetails:\n{self.connector.last_error_message}")

    def refresh_installed_projects(self):
        projects = self.connector.get_installed_projects()
        self.combo_projects.clear()
        if projects:
            self.combo_projects.addItems(projects)
            if self.connector.active_project_name and self.connector.active_project_name in projects:
                self.combo_projects.setCurrentText(self.connector.active_project_name)

    def activate_selected_project(self):
        proj_name = self.combo_projects.currentText()
        if not proj_name:
            return
        if self.connector.activate_project_by_name(proj_name):
            QMessageBox.information(self, "Project Activated", f"✅ PowerFactory Project '{proj_name}' is now active!")
            self.refresh_smr_injection_panel()
            self.update_summary_display()
            self.notify_main_window_of_project_change()
        else:
            QMessageBox.warning(self, "Activation Failed", f"⚠️ Could not activate project '{proj_name}'.")

    def browse_pfd_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select PowerFactory Project File", "", "PowerFactory Files (*.pfd);;All Files (*.*)")
        if path:
            self.txt_pfd_path.setText(path)

    def import_pfd(self):
        path = self.txt_pfd_path.text().strip()
        if not path or not os.path.exists(path):
            QMessageBox.warning(self, "Invalid File", "Please select a valid .pfd file path.")
            return

        if self.connector.load_custom_pfd(path):
            self.refresh_installed_projects()
            self.refresh_smr_injection_panel()
            self.update_summary_display()
            self.notify_main_window_of_project_change()
            QMessageBox.information(
                self,
                "Import & Activation Successful",
                f"✅ Successfully imported and activated PowerFactory project:\n"
                f"• Active Project: {self.connector.active_project_name}\n"
                f"• Source File: {path}"
            )
        else:
            self.refresh_smr_injection_panel()
            self.update_summary_display()
            self.notify_main_window_of_project_change()
            QMessageBox.warning(
                self,
                "PFD Import Notice",
                f"⚠️ Could not automatically import/activate .pfd via PowerFactory API:\n{path}\n\n"
                f"Tip: Ensure PowerFactory is connected, or import the .pfd once inside PowerFactory (File -> Import -> Data) and select it from '2. Select Installed PowerFactory Project Database'."
            )

    def refresh_smr_injection_panel(self):
        current_poi = self.combo_poi_bus.currentData()
        self.combo_poi_bus.clear()
        buses = self.connector.get_hv_busbars(min_kv=100.01)
        for b in buses:
            self.combo_poi_bus.addItem(b["label"], b)
        if current_poi and isinstance(current_poi, dict):
            for idx in range(self.combo_poi_bus.count()):
                d = self.combo_poi_bus.itemData(idx)
                if isinstance(d, dict) and d.get("name") == current_poi.get("name"):
                    self.combo_poi_bus.setCurrentIndex(idx)
                    break

        self.list_injected_smrs.clear()
        units = self.connector.get_injected_smr_units()
        total_mw = sum(float(u.get("pgini_mw", 45.0)) for u in units)
        self.lbl_injected_smr.setText(f"Injected SMR Units in Active Project ({len(units)} unit{'s' if len(units) != 1 else ''} | {total_mw:.1f} MW Total):")
        if not units:
            self.list_injected_smrs.addItem("No SMR units injected from SMR_v5.dz yet.")
        else:
            for u in units:
                self.list_injected_smrs.addItem(u["label"])
                item = self.list_injected_smrs.item(self.list_injected_smrs.count() - 1)
                item.setData(Qt.UserRole, u["gen_name"])

    def add_smr_units(self):
        bus_info = self.combo_poi_bus.currentData()
        if not isinstance(bus_info, dict) or not bus_info.get("name"):
            QMessageBox.warning(self, "No Target Busbar", "Please select a valid HV POI busbar.")
            return
        poi_name = bus_info["name"]
        poi_kv = float(bus_info.get("uknom_kv", 150.0) or 0.0)
        count = int(self.spin_smr_count.value())

        if poi_kv > 0.0 and abs(poi_kv - 150.0) > 5.0:
            reply = QMessageBox.question(
                self,
                "HV Busbar Voltage Check",
                f"Selected busbar '{poi_name}' is {poi_kv:g} kV, whereas the built-in template transformer "
                f"(SMR_v5.dz) has a fixed 150/13.8 kV HV rating.\n\n"
                f"Proceed adding {count} SMR unit(s) to '{poi_name}'?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                return

        res = self.connector.inject_smr_units(poi_name, count=count)
        self.refresh_smr_injection_panel()
        self.update_summary_display()
        self.notify_main_window_of_project_change()

        if res.get("success"):
            QMessageBox.information(self, "SMR Unit(s) Added", f"✅ {res.get('message')}")
        else:
            QMessageBox.warning(self, "SMR Injection Notice", f"⚠️ {res.get('message')}")

    def remove_selected_smr(self):
        cur_item = self.list_injected_smrs.currentItem()
        if not cur_item:
            QMessageBox.information(self, "Select Unit", "Please select an injected SMR unit from the list to remove.")
            return
        gen_name = cur_item.data(Qt.UserRole)
        if not gen_name:
            return
        res = self.connector.remove_injected_smr_unit(gen_name=gen_name, remove_all=False)
        self.refresh_smr_injection_panel()
        self.update_summary_display()
        self.notify_main_window_of_project_change()
        if res.get("success"):
            QMessageBox.information(self, "SMR Unit Removed", f"✅ {res.get('message')}")
        else:
            QMessageBox.warning(self, "Remove Failed", f"⚠️ {res.get('message')}")

    def remove_all_smrs(self):
        units = self.connector.get_injected_smr_units()
        if not units:
            return
        reply = QMessageBox.question(
            self,
            "Confirm Removal",
            f"Remove all {len(units)} GIAT-injected SMR unit(s) from the active project?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        res = self.connector.remove_injected_smr_unit(remove_all=True)
        self.refresh_smr_injection_panel()
        self.update_summary_display()
        self.notify_main_window_of_project_change()
        QMessageBox.information(self, "Injected SMRs Cleared", f"✅ {res.get('message')}")

    def update_summary_display(self):
        summary = self.connector.get_summary()
        all_buses = summary.get("all_buses", summary.get("buses", []))
        hv_buses = summary.get("hv_buses", summary.get("buses", []))
        preview_list = hv_buses if hv_buses else all_buses
        preview_str = ", ".join(preview_list[:4])
        suffix = "..." if len(preview_list) > 4 else ""
        self.lbl_status.setText(f"Engine Status: {summary.get('status', 'Ready')}")
        self.lbl_buses.setText(
            f"Substation Buses: {len(all_buses)} total buses | {len(hv_buses)} HV buses (>100 kV)"
            + (f" ({preview_str}{suffix})" if preview_str else "")
        )
        gens_list = summary.get("generators", [])
        gen_preview = ", ".join(gens_list[:3]) + ("..." if len(gens_list) > 3 else "")
        self.lbl_gens.setText(
            f"Generators: {len(gens_list)} units" + (f" ({gen_preview})" if gen_preview else "")
        )
        self.lbl_lines.setText(f"Transmission Lines: {len(summary.get('lines', []))} lines")

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self.apply_styles()

    def apply_styles(self):
        cards = [self.card_api, self.card_db, self.card_pfd, self.card_smr, self.card_info]
        titles = [self.lbl_api_title, self.lbl_db_title, self.lbl_pfd_title, self.lbl_smr_title, self.lbl_info_title]

        if self.is_dark:
            self.setStyleSheet("QScrollArea { border: none; background-color: #0B0F19; }")
            self.main_content.setStyleSheet("background-color: #0B0F19;")
            self.header.setStyleSheet("color: #F8FAFC;")
            self.desc.setStyleSheet("color: #94A3B8;")

            for c in cards:
                c.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 10px; padding: 20px;")
            for t in titles:
                t.setStyleSheet("color: #38BDF8;")

            self.lbl_smr_tpl_info.setStyleSheet("color: #94A3B8;")
            self.lbl_poi_bus.setStyleSheet("color: #F8FAFC;")
            self.lbl_smr_count.setStyleSheet("color: #F8FAFC;")
            self.lbl_injected_smr.setStyleSheet("color: #CBD5E1;")

            self.txt_api_path.setStyleSheet("background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 6px 12px;")
            self.txt_pfd_path.setStyleSheet("background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 6px 12px;")
            self.spin_smr_count.setStyleSheet("background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 6px 10px;")
            self.list_injected_smrs.setStyleSheet(
                "QListWidget { background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 4px; }"
                "QListWidget::item:selected { background-color: #0284C7; color: #FFFFFF; }"
            )
            combo_dark = (
                "QComboBox { background-color: #0F172A; color: #F8FAFC; border: 1px solid #475569; border-radius: 6px; padding: 6px 12px; }"
                "QComboBox QAbstractItemView { background-color: #0F172A; color: #F8FAFC; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #334155; border-radius: 6px; outline: 0px; padding: 4px; }"
                "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #F8FAFC; background-color: #0F172A; }"
                "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:hover { background-color: #1E293B; color: #F8FAFC; }"
            )
            self.combo_projects.setStyleSheet(combo_dark)
            self.combo_poi_bus.setStyleSheet(combo_dark)
            self.combo_projects.set_search_theme(True)
            self.combo_poi_bus.set_search_theme(True)

            self.lbl_status.setStyleSheet("color: #38BDF8; font-weight: bold;")
            self.lbl_buses.setStyleSheet("color: #F8FAFC;")
            self.lbl_gens.setStyleSheet("color: #F8FAFC;")
            self.lbl_lines.setStyleSheet("color: #F8FAFC;")

            self.btn_browse_api.setStyleSheet("background-color: #334155; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_connect_api.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_refresh_projects.setStyleSheet("background-color: #334155; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_activate_project.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_browse_pfd.setStyleSheet("background-color: #334155; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_load_pfd.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_add_smr.setStyleSheet("background-color: #16A34A; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_remove_smr.setStyleSheet("background-color: #334155; color: white; border: none; border-radius: 6px; padding: 6px 12px;")
            self.btn_remove_all_smr.setStyleSheet("background-color: #7F1D1D; color: white; border: none; border-radius: 6px; padding: 6px 12px;")
        else:
            self.setStyleSheet("QScrollArea { border: none; background-color: #F8FAFC; }")
            self.main_content.setStyleSheet("background-color: #F8FAFC;")
            self.header.setStyleSheet("color: #0F172A;")
            self.desc.setStyleSheet("color: #475569;")

            for c in cards:
                c.setStyleSheet("background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 10px; padding: 20px;")
            for t in titles:
                t.setStyleSheet("color: #0284C7;")

            self.lbl_smr_tpl_info.setStyleSheet("color: #475569;")
            self.lbl_poi_bus.setStyleSheet("color: #0F172A;")
            self.lbl_smr_count.setStyleSheet("color: #0F172A;")
            self.lbl_injected_smr.setStyleSheet("color: #334155;")

            self.txt_api_path.setStyleSheet("background-color: #F8FAFC; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 6px 12px;")
            self.txt_pfd_path.setStyleSheet("background-color: #F8FAFC; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 6px 12px;")
            self.spin_smr_count.setStyleSheet("background-color: #F8FAFC; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 6px 10px;")
            self.list_injected_smrs.setStyleSheet(
                "QListWidget { background-color: #F8FAFC; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 4px; }"
                "QListWidget::item:selected { background-color: #0284C7; color: #FFFFFF; }"
            )
            combo_light = (
                "QComboBox { background-color: #FFFFFF; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 6px 12px; }"
                "QComboBox QAbstractItemView { background-color: #FFFFFF; color: #0F172A; selection-background-color: #0284C7; selection-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; outline: 0px; padding: 4px; }"
                "QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; color: #0F172A; background-color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:selected { background-color: #0284C7; color: #FFFFFF; }"
                "QComboBox QAbstractItemView::item:hover { background-color: #E2E8F0; color: #0F172A; }"
            )
            self.combo_projects.setStyleSheet(combo_light)
            self.combo_poi_bus.setStyleSheet(combo_light)
            self.combo_projects.set_search_theme(False)
            self.combo_poi_bus.set_search_theme(False)

            self.lbl_status.setStyleSheet("color: #0284C7; font-weight: bold;")
            self.lbl_buses.setStyleSheet("color: #0F172A;")
            self.lbl_gens.setStyleSheet("color: #0F172A;")
            self.lbl_lines.setStyleSheet("color: #0F172A;")

            self.btn_browse_api.setStyleSheet("background-color: #E2E8F0; color: #0F172A; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_connect_api.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_refresh_projects.setStyleSheet("background-color: #E2E8F0; color: #0F172A; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_activate_project.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_browse_pfd.setStyleSheet("background-color: #E2E8F0; color: #0F172A; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_load_pfd.setStyleSheet("background-color: #0284C7; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_add_smr.setStyleSheet("background-color: #16A34A; color: white; border: none; border-radius: 6px; padding: 8px 14px;")
            self.btn_remove_smr.setStyleSheet("background-color: #E2E8F0; color: #0F172A; border: none; border-radius: 6px; padding: 6px 12px;")
            self.btn_remove_all_smr.setStyleSheet("background-color: #DC2626; color: white; border: none; border-radius: 6px; padding: 6px 12px;")
