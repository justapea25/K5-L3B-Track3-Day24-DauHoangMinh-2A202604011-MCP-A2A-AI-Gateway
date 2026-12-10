"""Cho phép `pytest advanced` import các package trong advanced/ (case_review, agui_app)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
