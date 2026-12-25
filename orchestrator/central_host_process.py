"""Persistent Windows Central Host process.

Start it with: python -m orchestrator.central_host_process
The process owns the only V4Session and listens on two secure per-user Named
Pipes: the ordinary request pipe and a dedicated high-priority Stop channel.
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading

from .app import build_v4_session
from .central_host import CentralHostError, SkyfallCentralHost
from .host_ipc import HostIPCError, windows_pipe_name
from .locking import InstanceAlreadyRunning
from .windows_named_pipe import WindowsNamedPipeClient, WindowsNamedPipeServer


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Skyfall V4 persistent Central Host.")
    parser.add_argument("--pipe-name", default=None, help="Optional per-user Named Pipe path override.")
    parser.add_argument("--request-timeout", type=float, default=30.0)
    parser.add_argument("--shutdown", action="store_true", help="Request graceful shutdown of the running Host.")
    parser.add_argument("--reason", default="operator_shutdown", help="Non-sensitive shutdown reason.")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        sys.stderr.write("The persistent Skyfall Central Host requires Windows 10/11.\\n")
        return 2
    if args.shutdown:
        try:
            client = WindowsNamedPipeClient(pipe_name=args.pipe_name, timeout_seconds=5.0)
            response = client.call("host_shutdown", {"reason": args.reason})
            if response.status != "ok":
                sys.stderr.write(
                    f"Central Host did not accept shutdown ({response.error_code or 'E_HOST_ERROR'}).\\n"
                )
                return 1
            sys.stderr.write("Central Host accepted graceful shutdown.\\n")
            return 0
        except Exception as exc:
            sys.stderr.write(f"Central Host is unavailable or rejected shutdown ({type(exc).__name__}).\\n")
            return 1

    shutdown_signal = threading.Event()
    host = None
    pipe_server = None

    def request_shutdown(_signum, _frame):
        # Signal handlers only set an event. Teardown and UI cancellation happen
        # on the normal main thread, not inside a Windows signal callback.
        shutdown_signal.set()

    for signum in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if signum is not None:
            try:
                signal.signal(signum, request_shutdown)
            except (ValueError, OSError):
                pass

    try:
        host = SkyfallCentralHost(session_factory=build_v4_session)
        host.start()  # Named per-user mutex is owned before V4Session creation.
        pipe_server = WindowsNamedPipeServer(
            host.handle_ipc_frame,
            pipe_name=args.pipe_name or windows_pipe_name(),
            request_timeout_seconds=args.request_timeout,
        )
        pipe_server.start()
        sys.stderr.write(f"Skyfall Central Host ready on {pipe_server.pipe_name}\\n")
        while not host.shutdown_requested and not shutdown_signal.is_set():
            listener_failure = pipe_server.failure
            if listener_failure is not None:
                host.request_stop("ipc_listener_failure")
                raise HostIPCError(
                    "E_IPC_PIPE_LISTENER",
                    f"Central Host Named Pipe listener failed ({type(listener_failure).__name__}).",
                ) from None
            shutdown_signal.wait(0.1)
        # Let the priority-pipe worker flush the shutdown acknowledgement before
        # the listener is torn down. The grace is bounded and does not gate Stop.
        if host.shutdown_requested:
            shutdown_signal.wait(0.2)
        if shutdown_signal.is_set() and not host.shutdown_requested:
            host.request_shutdown("windows_process_signal")
        return 0
    except InstanceAlreadyRunning:
        sys.stderr.write("A Skyfall Central Host already owns this Windows user session.\\n")
        return 3
    except (CentralHostError, Exception) as exc:
        sys.stderr.write(f"Skyfall Central Host failed closed ({type(exc).__name__}): {exc}\\n")
        return 1
    finally:
        if pipe_server is not None:
            try:
                pipe_server.stop()
            except Exception:
                pass
        if host is not None:
            try:
                host.stop()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
