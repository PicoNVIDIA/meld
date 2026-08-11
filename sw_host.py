#!/usr/bin/env python3
"""Detached host for one native Switchyard TOML deployment (meld).

Usage: sw_host.py <config.toml> <port>

switchyard_rust.server.Server binds in-process and returns immediately —
there is no blocking run() — so this script exists to hold that server open
as its own process, exactly the way meld's start_router expects (own pid,
own log, stopped with SIGTERM). Binds 127.0.0.1 only (the binding hardcodes
loopback) and closes the server on SIGTERM/SIGINT so telemetry is flushed.

Needs a Python whose environment has nemo-switchyard 0.2.0+ installed; the
standalone `switchyard-server` binary is the alternative host and takes
precedence when it exists.
"""
import signal
import sys
import threading


def main():
    if len(sys.argv) != 3:
        print("usage: sw_host.py <config.toml> <port>", file=sys.stderr)
        return 2
    config, port = sys.argv[1], int(sys.argv[2])
    from switchyard_rust.server import Server

    # Raises RuntimeError with the server's own words on a bad config
    # ("invalid server config <path>: …") or a taken port ("Address already
    # in use") — start_router greps the log for both.
    srv = Server(config, port=port)
    print(f"switchyard native server listening on {srv.base_url}", flush=True)
    stop = threading.Event()

    def _shutdown(_signum, _frame):
        try:
            srv.close(timeout_secs=5.0)
        except Exception as exc:                       # noqa: BLE001
            print(f"close failed: {exc}", file=sys.stderr, flush=True)
        stop.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    # Loop on a short wait rather than blocking forever, so the handler is
    # always run promptly on the main thread.
    while not stop.wait(1.0):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
