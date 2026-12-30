#!/usr/bin/env python3
"""Opt-in offline audit of generated bibliography and retained provider evidence."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor"))
from orchestra_reference_identity import main

if __name__ == "__main__":
    sys.exit(main())
