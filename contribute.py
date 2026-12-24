"""Participant kit entry point for project work. Run with python -I -B contribute.py --help."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from swarmarium.contribution import main

    raise SystemExit(main())
