"""The private Neo4j server that the macOS app runs for itself.

``desktop/prepare-neo4j.sh`` stages Neo4j, Graph Data Science and Java inside
the signed app, which is read-only. Everything the server writes goes to the
user's data folder. Java is started directly instead of through ``bin/neo4j``,
so the process held here is the server itself and stops when it is told to.
"""

import fcntl
import os
import secrets
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from neo4j import GraphDatabase


USER = "neo4j"
START_SECONDS = 120
STOP_SECONDS = 30
_POLL_SECONDS = 0.1
_PORT_ATTEMPTS = 3

# Waits for the backend to exit, however it does, then stops a server it left behind,
# by force if a busy one does not end in time. Its standard input is a pipe only the
# backend holds. The start time tells the server from a later process with the same ID.
_WATCHDOG = """
runs() { [ -n "$started" ] && [ "$(/bin/ps -o lstart= -p "$1")" = "$started" ]; }
started=$(/bin/ps -o lstart= -p "$1")
read -r _
runs "$1" && kill "$1"
waited=0
while runs "$1"; do
    if [ "$waited" -ge "$2" ]; then kill -KILL "$1"; exit; fi
    /bin/sleep 1
    waited=$((waited + 1))
done
"""

# The options Neo4j ships in conf/neo4j.conf, without the diagnostic ones and
# without AlwaysPreTouch, which would claim the whole heap at once.
_JAVA_OPTIONS = (
    "-Xms256m",
    "-Xmx1g",
    "-XX:+UseG1GC",
    "-XX:-OmitStackTraceInFastThrow",
    "-XX:+UnlockExperimentalVMOptions",
    "-XX:+TrustFinalNonStaticFields",
    "-XX:+DisableExplicitGC",
    "-XX:+ExitOnOutOfMemoryError",
    "-Djdk.nio.maxCachedBufferSize=1024",
    "-Dio.netty.tryReflectionSetAccessible=true",
    "-Dio.netty.leakDetection.level=DISABLED",
    # Java's own sockets, so no unsigned library is unpacked and loaded.
    "-Dio.netty.transport.noNative=true",
    "--add-opens=java.base/java.nio=ALL-UNNAMED",
    "--add-opens=java.base/java.io=ALL-UNNAMED",
    "--add-opens=java.base/sun.nio.ch=ALL-UNNAMED",
    "--add-opens=java.base/java.util.concurrent=ALL-UNNAMED",
    "--enable-native-access=ALL-UNNAMED",
    "--sun-misc-unsafe-memory-access=allow",
    "-Dorg.neo4j.shaded.lucene9.vectorization.upperJavaFeatureVersion=25",
    "-Dlog4j2.disable.jmx=true",
    "-Dlog4j.layout.jsonTemplate.maxStringLength=32768",
    "-Dfile.encoding=UTF-8",
    "-Djava.awt.headless=true",
)


class Neo4jError(RuntimeError):
    """The server could not be started. The message never contains the password."""


class _PortTaken(Neo4jError):
    """Another program took the chosen port before Neo4j could."""


@dataclass(eq=False)
class Neo4jServer:
    """A running server. Call ``stop`` before the app exits."""

    uri: str
    user: str
    password: str
    process: subprocess.Popen[bytes]
    _watchdog: subprocess.Popen[bytes]
    _paths: "_Paths"
    _lock: IO[str]

    def __repr__(self) -> str:
        return f"Neo4jServer(uri={self.uri!r}, pid={self.process.pid})"

    def stop(self) -> None:
        """Shut the server down cleanly. Calling this again does nothing."""

        _stop_process(self.process, self._watchdog, self._paths)
        self._lock.close()


def start(resources: Path, data: Path) -> Neo4jServer:
    """Start the bundled server and return once it answers queries.

    ``resources`` holds ``neo4j`` and ``jre``; ``data`` is the app's own folder.
    This blocks for a few seconds, so call it from a thread in async code.
    """

    paths = _Paths(resources.resolve(), data.resolve() / "neo4j")
    if not paths.java.is_file() or not (paths.home / "lib").is_dir():
        raise Neo4jError(f"Neo4j or Java is missing from {resources}")
    paths.create()

    lock = _lock(paths)
    process = watchdog = None
    try:
        _stop_abandoned(paths)
        address = _free_address()
        _write_settings(paths, address)
        password = _prepare_password(paths)
        for attempt in range(1, _PORT_ATTEMPTS + 1):
            process = _launch(paths)
            watchdog = _watch(process)
            try:
                _wait_until_started(process, paths, address)
                break
            except _PortTaken:
                if attempt == _PORT_ATTEMPTS:
                    raise
                _stop_process(process, watchdog, paths)
                process = watchdog = None
                address = _free_address()
                _write_settings(paths, address)
        uri = f"bolt://{address}"
        _check_ready(uri, password)
        return Neo4jServer(uri, USER, password, process, watchdog, paths, lock)
    except BaseException:
        if process is not None:
            _stop_process(process, watchdog, paths)
        lock.close()
        raise


class _Paths:
    """The read-only program and the private folders it may write to."""

    def __init__(self, resources: Path, root: Path) -> None:
        self.java = resources / "jre" / "bin" / "java"
        self.home = resources / "neo4j"
        self.root = root
        self.config = root / "conf"
        self.data = root / "data"
        self.logs = root / "logs"
        self.run = root / "run"
        self.temporary = root / "tmp"
        self.imports = root / "import"
        self.password = root / "password"
        self.console = root / "logs" / "console.log"
        self.pid = root / "run" / "server.pid"

    def create(self) -> None:
        self.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder in (
            self.root,
            self.config,
            self.data,
            self.logs,
            self.run,
            self.temporary,
            self.imports,
        ):
            folder.mkdir(mode=0o700, exist_ok=True)
            folder.chmod(0o700)

    @property
    def config_argument(self) -> str:
        """The argument that tells this server from any other Java process."""

        return f"--config-dir={self.config}"


def _lock(paths: _Paths) -> IO[str]:
    """Claim the data folder for as long as the returned file stays open."""

    file = (paths.root / "lock").open("w")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        file.close()
        raise Neo4jError("CodeGraph is already running with this data folder") from None
    return file


def _write_private(path: Path, content: str) -> None:
    """Replace a file at once, readable only by this user."""

    # mkstemp creates the file with mode 0600.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _free_address() -> str:
    # Neo4j can pick a port itself but does not say which one it took.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{probe.getsockname()[1]}"


def _write_settings(paths: _Paths, address: str) -> None:
    """Write the settings on every start, since the app may have been moved."""

    settings = {
        "server.directories.data": paths.data,
        "server.directories.logs": paths.logs,
        "server.directories.run": paths.run,
        "server.directories.import": paths.imports,
        "server.directories.plugins": paths.home / "plugins",
        "server.directories.licenses": paths.home / "licenses",
        "server.default_listen_address": "127.0.0.1",
        "server.bolt.enabled": "true",
        "server.bolt.listen_address": address,
        "server.bolt.advertised_address": address,
        # Otherwise every stop waits ten idle seconds for late connections.
        "internal.dbms.bolt.netty_server_shutdown_quiet_period_duration": "0s",
        "server.http.enabled": "false",
        "server.https.enabled": "false",
        "server.memory.pagecache.size": "256m",
        "db.query.default_language": "CYPHER_25",
        "dbms.security.auth_enabled": "true",
        "dbms.security.procedures.allowlist": "gds.*",
        "dbms.security.procedures.unrestricted": "gds.*",
        "dbms.security.allow_csv_import_from_file_urls": "false",
        # On by default: this one announces the server to the local network over
        # UDP, and the next ones offer Neo4j's online services or report usage.
        "server.fleet_discovery.enabled": "false",
        "dbms.fleet_manager.enabled": "false",
        "dbms.usage_report.enabled": "false",
        "client.allow_telemetry": "false",
    }
    if any("\n" in str(value) for value in settings.values()):
        raise Neo4jError("The app's folders must not contain line breaks")
    lines = [f"{name}={value}\n" for name, value in settings.items()]
    _write_private(paths.config / "neo4j.conf", "".join(lines))


def _java_command(paths: _Paths, *options: str) -> list[str]:
    classpath = f"{paths.home}/plugins/*:{paths.home}/lib/*"
    return [str(paths.java), "-cp", classpath, f"-Djava.io.tmpdir={paths.temporary}", *options]


def _environment(paths: _Paths) -> dict[str, str]:
    # Nothing is inherited: JAVA_TOOL_OPTIONS or NEO4J_CONF would change the server.
    return {"HOME": str(paths.root), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}


def _prepare_password(paths: _Paths) -> str:
    """Return this installation's password, creating it before the first start."""

    is_initialized = (paths.data / "databases" / "system").exists()
    try:
        password = paths.password.read_text(encoding="utf-8")
        paths.password.chmod(0o600)
    except FileNotFoundError:
        if is_initialized:
            raise Neo4jError(f"The database password is missing from {paths.password}") from None
        password = secrets.token_hex(32)
        _write_private(paths.password, password)
    if not is_initialized:
        _set_initial_password(paths, password)
    return password


def _set_initial_password(paths: _Paths, password: str) -> None:
    # Any user can list process arguments, so the password goes through a file.
    arguments = paths.temporary / "initial-password"
    _write_private(arguments, f"dbms\nset-initial-password\n{password}\n")
    try:
        result = subprocess.run(
            _java_command(
                paths,
                "-Xmx128m",
                "--sun-misc-unsafe-memory-access=allow",
                "org.neo4j.cli.AdminTool",
                f"@{arguments}",
            ),
            cwd=paths.root,
            env=_environment(paths)
            | {"NEO4J_HOME": str(paths.home), "NEO4J_CONF": str(paths.config)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=START_SECONDS,
            umask=0o077,
        )
    except subprocess.TimeoutExpired:
        raise Neo4jError("Setting the database password took too long") from None
    finally:
        arguments.unlink(missing_ok=True)
    if result.returncode != 0:
        raise Neo4jError("The database password could not be set")


def _launch(paths: _Paths) -> subprocess.Popen[bytes]:
    with paths.console.open("wb") as console:
        process = subprocess.Popen(
            [
                *_java_command(paths, *_JAVA_OPTIONS),
                f"-XX:ErrorFile={paths.logs}/java_error_%p.log",
                "org.neo4j.server.Neo4jCommunity",
                f"--home-dir={paths.home}",
                paths.config_argument,
                "--console-mode",
            ],
            cwd=paths.root,
            env=_environment(paths),
            stdin=subprocess.DEVNULL,
            stdout=console,
            stderr=subprocess.STDOUT,
            # Ctrl-C in a terminal must not stop the database before the app.
            start_new_session=True,
            umask=0o077,
        )
    paths.pid.write_text(str(process.pid), encoding="ascii")
    return process


def _watch(process: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["/bin/sh", "-c", _WATCHDOG, "sh", str(process.pid), str(STOP_SECONDS)],
        # A fixed zone, so that travelling does not change how a start time reads.
        env={"TZ": "UTC"},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Outlives a signal sent to the backend's process group.
        start_new_session=True,
    )


def _wait_until_started(process: subprocess.Popen[bytes], paths: _Paths, address: str) -> None:
    """Wait for the server's own word that it holds the port, so no other gets the password."""

    host, port = address.split(":")
    # Neo4j prints the loopback address by its name.
    claims = [f"Bolt enabled on {name}:{port}." for name in (host, "localhost")]
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        has_exited = process.poll() is not None
        output = paths.console.read_text(encoding="utf-8", errors="replace")
        if has_exited:
            error = _PortTaken if "PortBindException" in output else Neo4jError
            raise error(f"Neo4j stopped while starting. See {paths.console}")
        # The last line comes once the databases are available.
        if "Started." in output and any(claim in output for claim in claims):
            return
        time.sleep(_POLL_SECONDS)
    raise Neo4jError(f"Neo4j did not start in time. See {paths.console}")


def _check_ready(uri: str, password: str) -> None:
    try:
        with GraphDatabase.driver(uri, auth=(USER, password)) as driver:
            driver.execute_query("RETURN gds.version()", database_="neo4j")
    except Exception as exc:
        raise Neo4jError(f"Neo4j started but cannot be used: {type(exc).__name__}") from exc


def _stop_process(
    process: subprocess.Popen[bytes],
    watchdog: subprocess.Popen[bytes] | None,
    paths: _Paths,
) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    # Last, so that the server also ends if the backend is killed during this wait.
    if watchdog is not None:
        watchdog.kill()
        watchdog.wait()
        watchdog.stdin.close()
    paths.pid.unlink(missing_ok=True)


def _stop_abandoned(paths: _Paths) -> None:
    """Stop a server left by an app that was killed; it would lock the data.

    Its watchdog does the same, but may still be waiting for it or be gone as well.
    """

    try:
        pid = int(paths.pid.read_text(encoding="ascii"))
    except (FileNotFoundError, ValueError):
        return
    for signal_number, seconds in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 5)):
        if not _is_our_server(pid, paths):
            break
        try:
            os.kill(pid, signal_number)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and _is_our_server(pid, paths):
            time.sleep(_POLL_SECONDS)
    paths.pid.unlink(missing_ok=True)


def _is_our_server(pid: int, paths: _Paths) -> bool:
    """Check the command, since the number may belong to another process now."""

    result = subprocess.run(
        ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        errors="replace",
    )
    return paths.config_argument in result.stdout
