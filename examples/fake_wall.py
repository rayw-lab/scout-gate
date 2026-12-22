#!/usr/bin/env python3
"""Pretend to hit a verification wall, to show a site being stopped. No network.

    python3 -m scout_gate run --site example -- python3 examples/fake_wall.py
    python3 -m scout_gate status
    python3 -m scout_gate reset example
"""

import json
import sys

print(json.dumps({"ok": False, "error_code": "VERIFY_CHALLENGE", "detail": "simulated wall (demo)"}))
sys.exit(1)
