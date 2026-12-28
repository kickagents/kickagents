#!/usr/bin/env python3
"""CLI of agentbot/crashguard.py for start.sh, the systemd unit and launchd (see there)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import crashguard

if __name__ == "__main__":
    sys.exit(crashguard.main())
