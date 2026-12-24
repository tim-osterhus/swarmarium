"""Kit entry point for registering this computer. Run by setup.py with the installed environment."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from swarmarium.registration import main

    raise SystemExit(main())
