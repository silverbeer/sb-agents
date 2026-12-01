import sys
from pathlib import Path

# Tests import their doubles as `motd_fakes` (pytest runs with --import-mode=importlib).
sys.path.insert(0, str(Path(__file__).parent))
