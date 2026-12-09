"""Background worker started by the app: runs pipeline commands one after another, independent of the browser.

    python app/worker.py '<json list of argument lists>'
Stops at the first failing command. Output goes to logs/worker.log (set by the app)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get("NOVI_ROOT") or CODE)


def main(argv: list[str]) -> int:
    jobs = json.loads(argv[1])
    env = os.environ | {"PYTHONPATH": str(CODE / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""),
                        "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    for args in jobs:
        print(f"=== python -m bild_service {' '.join(args)}", flush=True)
        rc = subprocess.call([sys.executable, "-m", "bild_service", "--root", str(ROOT), *args], cwd=str(ROOT), env=env)
        if rc != 0:
            print(f"=== gestoppt: Befehl endete mit Exit-Code {rc}", flush=True)
            return rc
    print("=== alle Schritte fertig", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
