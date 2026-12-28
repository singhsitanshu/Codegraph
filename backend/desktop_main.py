"""Entry point of the backend bundled in CodeGraph.app.

    codegraph-backend serve --resources DIR --data DIR --port PORT
    codegraph-backend pairing ...

``serve`` holds the port, says so on stdout, and only then reads the app's session
secret from the first line of stdin. It starts the bundled database and embedding
model, and serves the dashboard and API on 127.0.0.1. It stops them all on SIGTERM, or when stdin closes because the app
quit or crashed. ``pairing`` is the command line of ``app.pairing``, run by the
user in Terminal; it needs none of that and loads no settings.
"""

import argparse
import logging
import os
import signal
import sys
import threading
import traceback
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any


GRACEFUL_SHUTDOWN_SECONDS = 5
WATCH_SECONDS = 0.2


# Read by ``app.embeddings.local`` on every use.
_MODEL_VARIABLES = ("CODEGRAPH_LLAMA_URL", "CODEGRAPH_LLAMA_TOKEN", "CODEGRAPH_LLAMA_DIGEST")


class _Stopped(BaseException):
    """Raised by the first stop signal while there is no server to stop yet."""


class _Supervisor:
    """Starts the sidecars, serves until told to stop, and stops everything."""

    def __init__(self) -> None:
        self._sidecars: list[tuple[str, Any]] = []
        self._server: Any = None
        self._stopping = False
        self._database_died = False
        self._finished = threading.Event()

    def handle_signal(self, *_: object) -> None:
        # Later signals change nothing, so they cannot interrupt the cleanup.
        if self._stopping:
            return
        self._stopping = True
        if self._server is None:
            raise _Stopped
        self._server.should_exit = True

    def run(self, resources: Path, data: Path, port: int) -> int:
        lock = listener = None
        try:
            import desktop_runtime as runtime

            lock = runtime.lock_data(data)
            listener = runtime.reserve_port(port)
            # The app keeps its secret until no other program can hold the port.
            runtime.announce_port()
            session, pipe = runtime.read_session()
            runtime.stop_when_closed(pipe)
            runtime.check_resources(resources)

            environment = runtime.base_environment(os.environ, resources, data, port)
            os.environ.clear()
            os.environ.update(environment)
            self._start_sidecars(resources, data)
            threading.Thread(target=self._watch_sidecars, name="sidecars", daemon=True).start()
            return self._serve(session, listener, resources / "web", port)
        except _Stopped:
            return 0
        except Exception as exc:
            _report(_describe(exc))
            return 1
        finally:
            self._stopping = True
            self._finished.set()
            if listener is not None:
                listener.close()
            self._stop_sidecars()
            # Last: another instance may start once the data is no longer in use.
            if lock is not None:
                os.close(lock)

    def _start_sidecars(self, resources: Path, data: Path) -> None:
        import desktop_llama
        import desktop_neo4j

        _report("Starting the database.")
        database = desktop_neo4j.start(resources, data)
        self._sidecars.append(("database", database))
        _report("Starting the embedding model.")
        model = desktop_llama.start(resources, data)
        self._sidecars.append(("embedding model", model))
        os.environ.update(
            NEO4J_URI=database.uri,
            NEO4J_USER=database.user,
            NEO4J_PASSWORD=database.password,
            CODEGRAPH_LLAMA_URL=model.url,
            CODEGRAPH_LLAMA_TOKEN=model.token,
            CODEGRAPH_LLAMA_DIGEST=model.digest,
        )

    def _serve(self, session: str, listener: Any, web: Path, port: int) -> int:
        import uvicorn
        from fastapi.staticfiles import StaticFiles

        import desktop_runtime as runtime

        # Imported only now, because the settings load from the environment.
        from app.main import app

        # Mounted after every route, so the API is matched first.
        app.mount("/", StaticFiles(directory=web, html=True), name="web")

        class Server(uvicorn.Server):
            @contextmanager
            def capture_signals(self) -> Iterator[None]:
                yield  # The supervisor handles them.

        server = Server(
            uvicorn.Config(
                runtime.DesktopGuard(app, session, port),
                access_log=False,
                log_config=None,
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
            )
        )
        # Neo4j's notifications quote queries, which can contain source code.
        logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
        self._server = server
        server.run(sockets=[listener])
        if self._database_died:
            return 1
        if not server.started and not self._stopping:
            _report("The server could not start.")
            return 1
        return 0

    def _watch_sidecars(self) -> None:
        running = list(self._sidecars)
        while running and not self._finished.wait(WATCH_SECONDS):
            for name, sidecar in list(running):
                if self._stopping or sidecar.process.poll() is None:
                    continue
                running.remove((name, sidecar))
                if name == "database":
                    self._database_died = True
                    _report("The database stopped unexpectedly.")
                    os.kill(os.getpid(), signal.SIGTERM)
                    continue
                # Another program could take over the port, so nothing may be
                # sent there. Search still works by text and structure.
                for variable in _MODEL_VARIABLES:
                    os.environ.pop(variable, None)
                _report("The embedding model stopped unexpectedly.")

    def _stop_sidecars(self) -> None:
        import desktop_runtime as runtime

        for name, sidecar in reversed(self._sidecars):
            try:
                sidecar.stop()
            except Exception as exc:
                _report(f"The {name} did not stop cleanly. {_describe(exc)}")
        runtime.stop_remaining_children()


def _report(message: str) -> None:
    # Stderr is a pipe that breaks if the app crashes, and cleanup must go on.
    with suppress(OSError):
        print(f"codegraph-backend: {message}", file=sys.stderr, flush=True)


def _describe(exc: Exception) -> str:
    """Describe an error by its type and place.

    Its message is left out because it may quote a password or a command line.
    """

    import desktop_runtime as runtime

    if isinstance(exc, runtime.StartupError):
        return str(exc)
    detail = type(exc).__name__
    if isinstance(exc, OSError) and exc.strerror:
        detail += f": {exc.strerror}"
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        detail += f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}"
    return f"Unexpected error ({detail})."


def _absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("must be an absolute path")
    return path


def _port(value: str) -> int:
    port = int(value)
    if not 1024 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be between 1024 and 65535")
    return port


def main(arguments: Sequence[str]) -> int:
    if arguments and arguments[0] == "pairing":
        from app import pairing

        return pairing.main(list(arguments[1:]))

    parser = argparse.ArgumentParser(prog="codegraph-backend")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the backend for CodeGraph.app")
    serve.add_argument("--resources", type=_absolute, required=True)
    serve.add_argument("--data", type=_absolute, required=True)
    serve.add_argument("--port", type=_port, required=True)
    commands.add_parser("pairing", help="pair a coding client with CodeGraph")
    options = parser.parse_args(arguments)

    # Everything the backend and its sidecars create is private to the user.
    os.umask(0o077)
    supervisor = _Supervisor()
    try:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, supervisor.handle_signal)
        return supervisor.run(options.resources, options.data, options.port)
    except _Stopped:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
