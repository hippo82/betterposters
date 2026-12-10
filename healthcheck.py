#!/usr/bin/env python3
"""Docker healthcheck: healthy when the API or the GUI answers ``/health``.

The API (``API_PORT``, historically 8080) and the GUI (``GUI_PORT``, 8081 in
compose) are independent - either may be off - so a fixed port would report a
healthy container as unhealthy. Both ``/health`` routes are loopback-only and
return ``{"status": "ok", ...}``; the ports are tried in order and the first
HTTP 200 wins.

Exits 0 when one port answers, 1 when none does. A refused connection is fast,
so the 2 s per-port timeout stays inside the Docker ``--timeout=5s`` budget.
"""

import sys
import urllib.request

PORTS = (8080, 8081)
TIMEOUT = 2

for port in PORTS:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=TIMEOUT
        ) as response:
            if response.status == 200:
                sys.exit(0)
    except Exception:
        continue

sys.exit(1)
