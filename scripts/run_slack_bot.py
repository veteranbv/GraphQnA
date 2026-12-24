#!/usr/bin/env python3
"""Script to run the GraphQnA Slack bot."""

import sys
from pathlib import Path

# Add the project root to the Python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from graphqna.api.slack_bot import start_slack_bot

if __name__ == "__main__":
    start_slack_bot()