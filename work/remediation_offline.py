"""Run pytest from the project root with its default offline configuration."""
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
raise SystemExit(pytest.main(["-c", str(ROOT / "pytest.ini"), *sys.argv[1:]]))
