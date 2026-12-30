"""The grouped suites for time_machine_bypass, plus the scripted host they share.

The subject modules live in ``src/`` and are imported by bare name, which is not on
``sys.path`` when ``python3 -m unittest discover`` imports this package from the project
root. Inserting it here, the one module every suite imports first, makes each suite
importable on its own, whichever runner or discovery order reaches it.
"""

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))
sys.path.append(str(_ROOT / "stdio_utf8"))
