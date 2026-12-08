# -*- coding: utf-8 -*-
"""
Application path resolution helpers supporting both source execution and
PyInstaller frozen desktop builds (.exe).
"""

import os
import sys


def get_bundle_dir() -> str:
    """Returns the base directory containing bundled read-only assets (assets/, SMR_v5.dz)."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_data_dir() -> str:
    """Returns the writable base directory for persistent history & temporary exports."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
