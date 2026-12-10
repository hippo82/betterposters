"""Peer-address predicates shared by the HTTP handlers.

``/health`` is loopback-only in both the API (``app/api.py``) and the GUI
(``app/gui.py``): the Docker healthcheck polls it from inside the container and
it must never be reachable from the network. The check was duplicated verbatim
in the two handlers, so one copy drifting would have quietly widened the
exposure of one of the routes - keep it here and nowhere else.
"""

from __future__ import annotations

# IPv4 and IPv6 loopback, as ``client_address[0]`` reports them. A socket bound
# to 127.0.0.1 or ::1 always yields exactly these; the wider 127.0.0.0/8 range
# cannot appear, because nothing binds outside the single address.
_LOOPBACK = ("127.0.0.1", "::1")


def is_loopback(addr: str | None) -> bool:
    """True when ``addr`` is the IPv4 or IPv6 loopback address."""
    return addr in _LOOPBACK
