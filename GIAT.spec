# -*- mode: python ; coding: utf-8 -*-
import os

block_cipher = None
proj_dir = os.path.abspath(SPECPATH)

a = Analysis(
    [os.path.join(proj_dir, "main.py")],
    pathex=[proj_dir],
    binaries=[],
    datas=[
        (os.path.join(proj_dir, "assets"), "assets"),
        (os.path.join(proj_dir, "SMR_v5.dz"), "."),
    ],
    hiddenimports=[
        "core",
        "core.app_paths",
        "core.pf_connector",
        "core.steady_state",
        "core.dynamic_sim",
        "core.grid_code_rules",
        "core.batch_runner",
        "gui",
        "gui.main_window",
        "gui.import_page",
        "gui.scenario_page",
        "gui.dashboard_page",
        "gui.report_page",
        "gui.tutorial_page",
        "reporting",
        "reporting.pdf_generator",
        "matplotlib.backends.backend_qtagg",
        "reportlab.graphics.barcode",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PyQt5", "PyQt6"],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GIAT",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=os.path.join(proj_dir, "assets", "giat_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="GIAT",
)
