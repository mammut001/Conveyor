"""Web Console startup checks and extra listeners."""
from __future__ import annotations

import ipaddress
import logging
import os
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("conveyor.web")


def validate_web_config(settings: Any) -> None:
    if not settings.conveyor_web_enabled:
        raise RuntimeError("CONVEYOR_WEB_ENABLED is not true")
    token = settings.conveyor_web_token or ""
    if len(token) < 32:
        raise RuntimeError("CONVEYOR_WEB_TOKEN must contain at least 32 characters")
    if not (1 <= int(settings.conveyor_web_port) <= 65535):
        raise RuntimeError("CONVEYOR_WEB_PORT is invalid")
    host = str(getattr(settings, "conveyor_web_host", "") or "").strip()
    if host and not _is_private_bind(host) and not getattr(settings, "conveyor_web_allow_plaintext", False):
        raise RuntimeError(
            f"CONVEYOR_WEB_HOST={host} is not a loopback or private address. The console serves "
            "plain HTTP, so the bearer token would travel unencrypted. Terminate TLS in front of "
            "it, bind a private address, or set CONVEYOR_WEB_ALLOW_PLAINTEXT=true to accept the risk."
        )
    for host in getattr(settings, "conveyor_web_extra_hosts", ()) or ():
        _validate_extra_host(host)


def _is_private_bind(host: str) -> bool:
    """True for an address that cannot be reached from the open internet."""
    if host.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A hostname may resolve anywhere; only literal private addresses qualify.
        return False
    return not (address.is_unspecified or address.is_global or address.is_multicast)


def _validate_extra_host(host: str) -> None:
    """Extra listeners serve plain HTTP, so they may only sit on a private address.

    A VPN interface (WireGuard, Tailscale) encrypts the hop; a wildcard or a
    public address would put the bearer token on the open internet.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise RuntimeError(f"CONVEYOR_WEB_EXTRA_HOSTS entry is not an IP address: {host}") from None
    if address.is_unspecified or address.is_global or address.is_multicast:
        raise RuntimeError(f"CONVEYOR_WEB_EXTRA_HOSTS must be private addresses, not {host}")


def start_extra_listeners(server: "WebConsoleServer", settings: Any) -> list[threading.Thread]:
    """Accept on each extra address and hand connections to the same server.

    One server object keeps one LiveScreen, one rate limiter and one set of
    routine runs no matter which address a request arrived on.
    """
    port = int(settings.conveyor_web_port)
    threads = []
    for host in getattr(settings, "conveyor_web_extra_hosts", ()) or ():
        if host == settings.conveyor_web_host:
            continue
        thread = threading.Thread(
            target=_serve_extra_address, args=(server, host, port),
            name=f"conveyor-web-http-{host}", daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads


def _serve_extra_address(server: "WebConsoleServer", host: str, port: int) -> None:
    listener = None
    announced = False
    while listener is None:
        try:
            listener = socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
        except OSError as exc:
            # The VPN interface may come up after this service; keep trying.
            if not announced:
                logger.warning("Web Console cannot bind %s:%d yet (%s); retrying", host, port, exc)
                announced = True
            time.sleep(5)
    logger.info("Conveyor Web Console also listening on http://%s:%d", host, port)
    with listener:
        while True:
            try:
                request, client_address = listener.accept()
            except OSError:
                return
            # Same steps as BaseServer._handle_request_noblock.
            try:
                if server.verify_request(request, client_address):
                    server.process_request(request, client_address)
                else:
                    server.shutdown_request(request)
            except Exception:
                server.handle_error(request, client_address)
                server.shutdown_request(request)


def validate_codex_bin(settings: Any) -> None:
    backend = os.getenv("CONVEYOR_AGENT_BACKEND", "codex").strip().lower()
    if backend in ("pi", "pi-agent", "pi_agent") and getattr(settings, "codex_bin", "codex") == "codex":
        pi_bin = os.getenv("CONVEYOR_PI_BIN", "pi").strip() or "pi"
        resolved = shutil.which(pi_bin) if os.path.sep not in pi_bin else (pi_bin if Path(pi_bin).is_file() else None)
        if not resolved:
            raise RuntimeError(f"CONVEYOR_PI_BIN not found: {pi_bin}")
        return
    codex_bin = getattr(settings, "codex_bin", "") or ""
    if not codex_bin:
        raise RuntimeError(f"CODEX_BIN not found: {codex_bin}")
    resolved = None
    if os.path.sep in codex_bin or (os.path.altsep and os.path.altsep in codex_bin):
        path = Path(codex_bin).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            resolved = str(path)
    else:
        resolved = shutil.which(codex_bin)
    if not resolved:
        raise RuntimeError(f"CODEX_BIN not found: {codex_bin}")
