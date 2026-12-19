# SPDX-License-Identifier: GPL-3.0-only
"""Top-level launcher for Column OCR (列摘), compatible with PyInstaller --onedir --windowed."""

from src.app import main

if __name__ == "__main__":
    raise SystemExit(main())
