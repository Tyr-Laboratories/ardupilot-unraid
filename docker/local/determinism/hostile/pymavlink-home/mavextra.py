# AP_FLAKE8_CLEAN
'''
A plant for the hostile replica (design 8.8, proof profile 4), mounted at
/home/ardupilot/.pymavlink, the service's HOME. pymavlink 2.4.49's
mavexpression, which mavutil imports, loads $HOME/.pymavlink/mavextra.py and
imports * from it. A hermetic harness runs with another HOME, so this never
runs under it; if it does, it leaves a marker naming the program, which
proof.py reads after a hostile run. The service runs the repository's code
for itself, its builds and suite listings, with another HOME too (_clean_env
in docker/autotest/app.py), so nothing may load it. Markers are appended, so
a later process that reuses a pid adds a line rather than replacing one.
'''

import os
import sys

__all__ = []

with open(f"/tmp/hostile-plant-mavextra.{os.getpid()}", "a", encoding="utf-8") as f:
    f.write(repr(sys.argv) + "\n")
