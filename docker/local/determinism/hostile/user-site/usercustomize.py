# AP_FLAKE8_CLEAN
'''
A plant for the hostile replica (design 8.8, proof profile 4), mounted as the
service user's user site-packages, /home/ardupilot/.local/lib/python3.10/
site-packages. When a Python program starts, the site module imports
usercustomize from there, unless PYTHONNOUSERSITE is set or HOME is another
directory. Nothing may load it:
- the service runs with PYTHONNOUSERSITE=1 (supervisord.conf), and so does
  a test's own process before autotest.py re-execs under harness_env;
- the repository's code runs in the service's clean environment.
If anything loads it, it leaves a marker in the same files and format as
pymavlink-home/mavextra.py, which proof.py's plant check reads.
'''

import os
import sys

with open(f"/tmp/hostile-plant-mavextra.{os.getpid()}", "a", encoding="utf-8") as f:
    f.write(repr(sys.argv) + "\n")
