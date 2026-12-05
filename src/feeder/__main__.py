"""Module entry point: ``python -m feeder``."""

from __future__ import annotations

import logging
import os
import socket

import uvicorn

from .config import load_config
from .logging_setup import configure_logging, default_log_path

logger = logging.getLogger(__name__)


def _dual_stack_sockets(port: int) -> list[socket.socket]:
    """Bind IPv4 and IPv6 listeners for the wildcard host.

    A bare ``0.0.0.0`` listener only serves IPv4. On Linux, browsers resolve
    ``localhost`` to ``::1`` first; without an IPv6 listener they rely on a
    fallback, which some clients and rootless Podman/pasta setups do not
    perform reliably. Binding both families keeps ``localhost`` working
    regardless of the client's address-family preference.
    """
    ipv4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ipv4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        ipv4.bind(("0.0.0.0", port))
    except OSError:
        ipv4.close()
        raise

    sockets = [ipv4]
    ipv6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    ipv6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        # A separate IPv6 socket must not also claim IPv4, or it collides with
        # the listener above.
        ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        ipv6.bind(("::", port))
    except OSError as error:
        ipv6.close()
        logger.warning("IPv6 listener unavailable on port %d: %s", port, error)
    else:
        sockets.append(ipv6)
    return sockets


def main() -> None:
    config = load_config()

    # The app factory reads these values when uvicorn imports it below. The
    # file is what the console's log viewer tails; the restart mode lets the
    # control endpoint re-exec this same command.
    log_path = os.environ.get("FEEDER_LOG_PATH") or str(
        default_log_path(config.database.path)
    )
    os.environ["FEEDER_LOG_PATH"] = log_path
    os.environ["FEEDER_RESTART_MODE"] = "exec"
    configure_logging(
        log_path,
        secrets=(config.bandcamp.identity_token, config.subsonic.password),
    )

    if config.server.host == "0.0.0.0":
        sockets = _dual_stack_sockets(config.server.port)
        server = uvicorn.Server(
            uvicorn.Config(
                "feeder.main:app",
                host=config.server.host,
                port=config.server.port,
                log_level="info",
                log_config=None,
            )
        )
        server.run(sockets=sockets)
        return

    uvicorn.run(
        "feeder.main:app",
        host=config.server.host,
        port=config.server.port,
        log_level="info",
        log_config=None,
    )


if __name__ == "__main__":
    main()
