"""A program running in its own terminal, which a page shows and types into.

Nothing here reads or answers what the program asks. Output waits in memory until
the page collects it and is never logged. While too much waits, the terminal is not
read, so the program pauses instead of losing part of an escape sequence.
"""

import asyncio
import fcntl
import os
import struct
import subprocess
import termios
from collections.abc import Mapping, Sequence
from pathlib import Path

from app.desktop_clients import stop_process
from app.handoff.questions import TooManyRequests


MAX_INPUT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES = 256 * 1024
_READ_BYTES = 64 * 1024
_DEFAULT_SIZE = (80, 24)

# A new session's first process gets the first terminal it opens as its own. The
# shell opens it and then becomes the program. Python could only do this in code
# that runs between fork and exec, which can deadlock a process with threads.
_OPEN_TERMINAL = 'terminal=$1; shift; exec "$@" <>"$terminal" >&0 2>&0'


class Terminal:
    """One program and its pseudo-terminal, used only on the event loop."""

    def __init__(self, process: asyncio.subprocess.Process, page: int, program: int) -> None:
        self.process = process
        self._page = page
        """The side that the page uses."""
        self._program = program
        """The program's side, kept open so that the page's side never reports an end."""
        self._output = bytearray()
        self._input = bytearray()
        self._size = _DEFAULT_SIZE
        self._reading = False
        self._closed = False
        self._read_more()

    @classmethod
    async def start(
        cls, command: Sequence[str], environment: Mapping[str, str], folder: Path
    ) -> "Terminal":
        page, program = os.openpty()
        try:
            os.set_blocking(page, False)
            _set_size(page, *_DEFAULT_SIZE)
            process = await asyncio.create_subprocess_exec(
                "/bin/sh", "-c", _OPEN_TERMINAL, "sh", os.ttyname(program), *command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=folder,
                env={**environment, "TERM": "xterm-256color", "COLORTERM": "truecolor"},
                start_new_session=True,
            )  # fmt: skip
        except BaseException:
            os.close(page)
            os.close(program)
            raise
        return cls(process, page, program)

    def exchange(self, typed: bytes, columns: int, rows: int) -> bytes:
        """Type into the terminal and return everything printed since the last call."""

        if self._closed:
            return b""
        if len(self._input) + len(typed) > MAX_INPUT_BYTES:
            raise TooManyRequests("The client is not reading what is typed")
        if (columns, rows) != self._size:
            self._size = (columns, rows)
            _set_size(self._page, columns, rows)
        self._input += typed
        self._write()
        self._read()
        output = bytes(self._output)
        self._output.clear()
        self._read_more()
        return output

    def has_output(self) -> bool:
        """Report whether anything printed still waits for the page."""

        if not self._closed:
            self._read()
        return bool(self._output)

    async def close(self) -> None:
        """End the program and everything it started, and free the terminal."""

        if self._closed:
            return
        self._closed = True
        self._stop_reading()
        self._output.clear()
        self._input.clear()
        # First, as when a window closes. On macOS a program cannot finish exiting
        # while its open terminal holds output that nobody reads.
        os.close(self._page)
        os.close(self._program)
        await stop_process(self.process)

    def _write(self) -> None:
        # What does not fit now is sent with the page's next request.
        try:
            while self._input:
                del self._input[: os.write(self._page, self._input)]
        except OSError:
            pass

    def _read(self) -> None:
        room = MAX_OUTPUT_BYTES - len(self._output)
        try:
            data = os.read(self._page, min(room, _READ_BYTES)) if room else b""
        except BlockingIOError:
            return
        except OSError:
            data = b""
        self._output += data
        # Nothing read means that it is full, or that the program has ended.
        if not data:
            self._stop_reading()

    def _read_more(self) -> None:
        if not self._reading:
            self._reading = True
            asyncio.get_running_loop().add_reader(self._page, self._read)

    def _stop_reading(self) -> None:
        if self._reading:
            self._reading = False
            asyncio.get_running_loop().remove_reader(self._page)


def _set_size(terminal: int, columns: int, rows: int) -> None:
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
