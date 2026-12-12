"""Shared pytest configuration.

GUI tests run headless: Qt's offscreen platform is selected before any test
module imports PySide6 (pytest-qt creates the QApplication later).
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
