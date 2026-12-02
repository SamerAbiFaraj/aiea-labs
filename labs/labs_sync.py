#!/usr/bin/env python3
"""Kept so older instructions keep working: identical to `aiea sync` (see aiea.py)."""
import sys

from aiea import main

if __name__ == "__main__":
    sys.exit(main(["sync"]))
