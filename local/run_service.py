#!/usr/bin/env python3
"""Run Gemini Bridge managed service using the saved relay prefs."""
import signal
import sys
import time
from pathlib import Path

from gemini_bridge.desktop_ui import ServiceController

directory = Path.home() / ".local/state/gemini-bridge"
controller = ServiceController(directory)


def shutdown(_sig, _frame):
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, shutdown)

try:
    res = controller.start()
    print("START", res.get("ok"), res.get("lifecycle"), res.get("origin"), res.get("error"), flush=True)
    deadline = time.time() + 60
    while time.time() < deadline:
        st = controller.status()
        if st.get("lifecycle") == "running" and st.get("origin"):
            print("MCP endpoint:", st.get("mcpEndpoint"), flush=True)
            break
        if st.get("lifecycle") == "error":
            print("ERROR:", st.get("error"), flush=True)
            break
        time.sleep(0.5)
    else:
        print("TIMEOUT waiting for service", controller.status(), flush=True)
    while True:
        time.sleep(1)
        st = controller.status()
        if st.get("lifecycle") in ("error", "stopped"):
            print("STOPPED:", st.get("lifecycle"), st.get("error"), flush=True)
            break
except KeyboardInterrupt:
    pass
finally:
    controller.stop()
