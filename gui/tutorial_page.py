# -*- coding: utf-8 -*-
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QFrame, QScrollArea)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont

class TutorialPage(QScrollArea):
    """Integrated Step-by-Step User Guide and Operating Manual."""

    def __init__(self, connector):
        super().__init__()
        self.connector = connector
        self.is_dark = True

        self.setWidgetResizable(True)
        self.main_content = QWidget()
        self.setWidget(self.main_content)

        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout(self.main_content)
        layout.setContentsMargins(36, 36, 36, 36)
        layout.setSpacing(24)

        # Header
        header_box = QVBoxLayout()
        self.header = QLabel("📖 Operating Manual & Step-by-Step User Guide")
        self.header.setFont(QFont("Segoe UI", 18, QFont.Bold))
        self.desc = QLabel("Comprehensive guide for conducting 26-Scenario Grid Impact Studies under Indonesian Grid Code (ESDM No. 20/2020).")
        self.desc.setFont(QFont("Segoe UI", 10))
        header_box.addWidget(self.header)
        header_box.addWidget(self.desc)
        layout.addLayout(header_box)

        # Card 1: Overview & Workflow Strategy
        self.card_overview = QFrame()
        cov_layout = QVBoxLayout(self.card_overview)
        self.t_cov = QLabel("1. Software Workflow Overview")
        self.t_cov.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.b_cov = QLabel(
            "This software automates statutory 26-scenario grid impact assessment studies for integrating Small Modular Reactors (SMR), "
            "Nuclear Power Plants (PLTN), or large-scale power plants into DIgSILENT PowerFactory grid models.\n\n"
            "The 26 scenarios cover:\n"
            "  • Load Flow (LF-01 to LF-04): With/Without SMR across Peak Load & Low Load.\n"
            "  • Short Circuit (SC-01 to SC-04): Balanced 3-phase IEC 60909 fault at the PCC Busbar (Tk = 1.0 s thermal rating).\n"
            "  • Dynamic RMS Stability (DYN-01 to DYN-18): SMR Trip, Multi-Substation Load Rejection, Largest Non-SMR Gen Trip, N-1 Line Fault & Trip, and N-2 Double Line Fault & Trip (120 ms fault clearing time).\n\n"
            "The workflow follows 4 sequential steps:\n"
            "  • Step 1: Project & PFD Setup (Connect PowerFactory, activate an installed project, or import a custom .pfd archive)\n"
            "  • Step 2: Scenario Mapper (Inspect smart auto-detection or configure grid elements, multi-bus loads, N-2 lines, and operation scenarios)\n"
            "  • Step 3: Visual Dashboard (Inspect High-Voltage transmission charts ≥100 kV, Dynamic Transients, and Executive Summary)\n"
            "  • Step 4: Executive PDF Report (Export official multi-page PDF report for PLN & ESDM review)"
        )
        self.b_cov.setWordWrap(True)
        self.b_cov.setFont(QFont("Segoe UI", 10))
        cov_layout.addWidget(self.t_cov)
        cov_layout.addWidget(self.b_cov)
        layout.addWidget(self.card_overview)

        # Card 2: Step 1 Detailed Guide
        self.card_s1 = QFrame()
        cs1_layout = QVBoxLayout(self.card_s1)
        self.t_s1 = QLabel("2. Step 1: PowerFactory Environment & Project Setup")
        self.t_s1.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.b_s1 = QLabel(
            "How to operate Step 1:\n"
            "  1. Ensure DIgSILENT PowerFactory (2024 / 2023 / 2022) and Python 3.12 API path are configured (click 'Browse API Folder...' and 'Reconnect API' if needed).\n"
            "  2. Select an installed PowerFactory project from Section 2 (click '🔄 Refresh Projects' to update the list), then click '✅ Activate Selected Project'.\n"
            "  3. Or, to load an external archive, click 'Browse .pfd File...' in Section 3 and click 'Load & Import .pfd' to import via PowerFactory ComPfdimport and auto-activate it.\n"
            "  4. Add SMR Units (Section 4): Select any HV POI busbar (>100 kV), set how many 45 MW (52.94 MVA) units to add from the built-in SMR_v5.dz template (with SEXS AVR, gov_iPWR_v1 governor, and 60 MVA step-up transformer), and click '➕ Add SMR Unit(s)'. Repeat on the same or different HV buses to place multiple SMRs, or remove injected units anytime.\n"
            "  5. Verify the Active Grid Model Status Summary shows 'Connected to PowerFactory' along with total buses, High-Voltage buses (>100 kV), generators, and lines."
        )
        self.b_s1.setWordWrap(True)
        self.b_s1.setFont(QFont("Segoe UI", 10))
        cs1_layout.addWidget(self.t_s1)
        cs1_layout.addWidget(self.b_s1)
        layout.addWidget(self.card_s1)

        # Card 3: Step 2 Detailed Guide (Auto-Detection Rules & Multi-Select)
        self.card_s2 = QFrame()
        cs2_layout = QVBoxLayout(self.card_s2)
        self.t_s2 = QLabel("3. Step 2: Universal Grid Mapper & 26-Scenario Setup")
        self.t_s2.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.b_s2 = QLabel(
            "How Smart Auto-Detection & Manual Configuration work:\n"
            "  1. SMR Generator Unit(s) (Multi-Select & 1b Contingency Mode): Auto-detects all generators matching 'SMR', 'PLTN', 'Reaktor', 'Thorcon', or injected via SMR_v5.dz. All checked SMR units are toggled Out-of-Service (0 MW) in Without-SMR scenarios. Choose 'Single SMR Unit N-1' or 'Simultaneous Plant Trip' for DYN-01/DYN-02.\n"
            "  2. PCC Substation Busbar (>100 kV): Lists High-Voltage (>100 kV) busbars and auto-detects the HV interconnection busbar across any SMR step-up transformer for Short-Circuit calculations.\n"
            "  3. Largest Non-SMR Generator: Auto-detects the largest conventional generator (pgini / TypSym sgn) for Gen Trip (DYN-11 to DYN-14).\n"
            "  4. Tripped Load Substation Bus(es) (Multi-Bus Selection): Aggregates all loads per HV substation busbar, prioritizing [Load-Only] substations. You can check one or multiple substations in the dropdown—all ElmLod loads at the selected buses will trip simultaneously at t = 1.00 s while preserving all generators and transmission lines.\n"
            "  5. Tripped Transmission Line (N-1 & N-2): Primary critical line for N-1 (DYN-07 to DYN-10), plus '5b. Second Tripped Transmission Line' for simultaneous N-2 Double Line Fault & Trip (DYN-15 to DYN-18).\n"
            "  6. Operation Scenarios & RMS Settings: Lists native PowerFactory Operation Scenarios (IntScenario) for 'Peak Load'/'WBP' and 'Low Load'/'LWBP' (with manual dropdown override or % Load Scaling fallback) and lets you set the Dynamic RMS stop time (tstop) while automatically preserving your model state after execution.\n\n"
            "Execution:\n"
            "  • Click 'Execute All 26 Impact Assessment Scenarios' to run all Load Flow, Short Circuit, and Dynamic RMS simulations and auto-save results to JSON history."
        )
        self.b_s2.setWordWrap(True)
        self.b_s2.setFont(QFont("Segoe UI", 10))
        cs2_layout.addWidget(self.t_s2)
        cs2_layout.addWidget(self.b_s2)
        layout.addWidget(self.card_s2)

        # Card 4: Step 3 Detailed Guide
        self.card_s3 = QFrame()
        cs3_layout = QVBoxLayout(self.card_s3)
        self.t_s3 = QLabel("4. Step 3: Visual Dashboard & Executive Summary")
        self.t_s3.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.b_s3 = QLabel(
            "Navigating the Dashboard (or loading past runs via Saved Assessment History):\n"
            "  • Master 26-Scenario Compliance Matrix Tab: Complete results table for all 26 scenarios. Click any row to open the detailed PowerFactory calculation summary box.\n"
            "  • Load Flow Tab: Section 1 shows a 2x2 Comparative Overview across LF-01 to LF-04 (>20 kV voltage limits 0.90–1.05 p.u. and line loading ≤100%). Section 2 shows a full-width 4x1 Detailed Element Inspector plotting HV bus voltages, bus P/Q powers, all line loadings, and all generator outputs.\n"
            "  • Short Circuit Tab: Full-width 3x1 stacked view of Short-Circuit Power S\"k (MVA), Initial Fault Current I\"k (kA), and Short Circuit Ratio (SCR ≥ 3.0) at the selected PCC busbar.\n"
            "  • Dynamic RMS Tab: Section 1 shows a 2x2 Comparative Overlay of all 5 primary contingency types. Section 2 is a full-width 4x1 Transient Inspector for individual scenarios (DYN-01 to DYN-18) with multi-select generator dynamic curves (f, V, P, Q) and compliance verification for both Frequency (±2%) and Post-Contingency Voltage (0.90–1.05 p.u.)."
        )
        self.b_s3.setWordWrap(True)
        self.b_s3.setFont(QFont("Segoe UI", 10))
        cs3_layout.addWidget(self.t_s3)
        cs3_layout.addWidget(self.b_s3)
        layout.addWidget(self.card_s3)

        # Card 5: Step 4 Detailed Guide
        self.card_s4 = QFrame()
        cs4_layout = QVBoxLayout(self.card_s4)
        self.t_s4 = QLabel("5. Step 4: Executive PDF Exporter")
        self.t_s4.setFont(QFont("Segoe UI", 12, QFont.Bold))
        self.b_s4 = QLabel(
            "Exporting Official PDF Reports:\n"
            "  1. Ensure you have executed the 26-Scenario Assessment in Step 2 or loaded a saved run in Step 3.\n"
            "  2. Click '📄 Export Executive Grid Impact PDF Report' and choose a save location on your computer.\n"
            "  3. The exporter generates a multi-page executive PDF report containing the Executive Compliance Overview, "
            "ESDM No. 20/2020 Technical Assessment Standards, and the Master 26-Scenario Compliance Matrix & Failure Rationales Table (with non-compliant scenarios highlighted in red)."
        )
        self.b_s4.setWordWrap(True)
        self.b_s4.setFont(QFont("Segoe UI", 10))
        cs4_layout.addWidget(self.t_s4)
        cs4_layout.addWidget(self.b_s4)
        layout.addWidget(self.card_s4)

        layout.addStretch()
        self.apply_styles()

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self.apply_styles()

    def apply_styles(self):
        cards = [self.card_overview, self.card_s1, self.card_s2, self.card_s3, self.card_s4]
        titles = [self.t_cov, self.t_s1, self.t_s2, self.t_s3, self.t_s4]
        bodies = [self.b_cov, self.b_s1, self.b_s2, self.b_s3, self.b_s4]

        if self.is_dark:
            self.setStyleSheet("QScrollArea { border: none; background-color: #0B0F19; }")
            self.main_content.setStyleSheet("background-color: #0B0F19;")
            self.header.setStyleSheet("color: #F8FAFC;")
            self.desc.setStyleSheet("color: #94A3B8;")

            for c in cards:
                c.setStyleSheet("background-color: #1E293B; border: 1px solid #334155; border-radius: 10px; padding: 20px;")
            for t in titles:
                t.setStyleSheet("color: #38BDF8;")
            for b in bodies:
                b.setStyleSheet("color: #F8FAFC;")
        else:
            self.setStyleSheet("QScrollArea { border: none; background-color: #F8FAFC; }")
            self.main_content.setStyleSheet("background-color: #F8FAFC;")
            self.header.setStyleSheet("color: #0F172A;")
            self.desc.setStyleSheet("color: #475569;")

            for c in cards:
                c.setStyleSheet("background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 10px; padding: 20px;")
            for t in titles:
                t.setStyleSheet("color: #0284C7;")
            for b in bodies:
                b.setStyleSheet("color: #0F172A;")
