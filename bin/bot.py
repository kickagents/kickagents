#!/usr/bin/env python3
"""Entry point. Real code lives in the `agentbot` package (see README); this is the same
as `python3 -m agentbot` run from the repo root."""

import os
import runpy
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if __name__ == "__main__":
    runpy.run_module("agentbot", run_name="__main__", alter_sys=True)
