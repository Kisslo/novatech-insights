import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
VIDEOFY_DIR = ROOT_DIR / "videofy"

for path in (ROOT_DIR, VIDEOFY_DIR):
    path_str = str(path)
    if path_str not in sys.path:
        sys.path.insert(0, path_str)
