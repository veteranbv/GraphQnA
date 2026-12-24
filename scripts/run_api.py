#!/usr/bin/env python3
"""Script to run the GraphQnA API server."""

import sys
from pathlib import Path

# Add the project root to the Python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from graphqna.api.server import start

if __name__ == "__main__":
    start()