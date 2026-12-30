"""Framed, non-interactive commands on an already available POSIX shell."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import secrets
import select
import shlex
import time
from typing import BinaryIO, Literal

import serial

READ_SIZE = 32768


@dataclass(frozen=True)
class ExecutionResult:
    status: Literal["completed", "timeout", "disconnected", "unknown"]
    exit_code: int | None
    output: bytes
    started: bool
    elapsed: float
    detail: str = ""
    # An incomplete response may be evidence of a partial write or a lost marker.
    diagnostic: bytes = b""


def seconds(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be finite and positive")
    return value


def frame(command: str, timeout: float, max_bytes: int):
    """Send once. The echo contains printable escapes, never the control bytes."""
    if not command.strip() or re.search(r"[\x00-\x1f\x7f]", command):
        raise ValueError("expected one nonempty shell line without control bytes")
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    nonce = secrets.token_hex(16)
    prefix = b"\x1e" + nonce.encode() + b":"
    start = prefix + b"B\x1f"
    end = prefix + b"E:"
    # Keep eval in this shell so cd, export and ordinary assignments persist.
    # A cut-off line should leave the shell waiting for fi, not run a prefix.
    wire = (f"if printf '\\036%s:B\\037' {nonce}; then eval {shlex.quote(command)}; "
            f"printf '\\036%s:E:%d\\037' {nonce} \"$?\"; fi\n").encode()
    if len(wire) > 1024:
        raise ValueError("framed line exceeds 1024 bytes; run a script instead")

    seconds(timeout)
    return wire, prefix, start, end


def execute(port, prepared, timeout: float, sink: BinaryIO | None,
            max_bytes: int, pending: bytearray) -> ExecutionResult:
    wire, prefix, start, end = prepared
    since = time.monotonic()
    deadline = since + timeout
    started = False
    output = bytearray()
    buf = bytearray()
    diagnostic = bytearray()

    def result(status, code=None, detail=""):
        return ExecutionResult(status, code, bytes(output), started,
                               time.monotonic() - since, detail,
                               bytes((diagnostic + buf)[-4096:]) if status != "completed" else b"")

    def emit(n):
        if not n:
            return True
        if sink is not None:
            data = bytes(buf[:n])
            try:
                if sink.write(data) != n:
                    raise OSError("short output write")
            except OSError as exc:
                raise RuntimeError("output sink failed; completion unknown") from exc
        elif len(output) + n <= max_bytes:
            output.extend(buf[:n])
        else:
            output.extend(buf[:max_bytes-len(output)])
            return False
        del buf[:n]
        return True

    try:
        original = port.write_timeout
        try:
            port.write_timeout = min(2.0, timeout)
            count = port.write(wire)
        finally:
            port.write_timeout = original
        if count != len(wire):
            return result("unknown", detail="short serial write")
        while time.monotonic() < deadline:
            # Do not wait for a large fixed-size read to fill on a quiet line.
            left = max(0, deadline - time.monotonic())
            if not select.select([port], [], [], left)[0]:
                break
            data = port.read(min(port.in_waiting or 1, READ_SIZE))
            if time.monotonic() >= deadline:
                buf.extend(data)
                break
            if not data:
                continue
            buf.extend(data)
            if not started:
                i = buf.find(prefix)
                if i == -1:
                    take = max(0, len(buf) - len(prefix) + 1)
                    diagnostic.extend(buf[:take])
                    del diagnostic[:-4096]
                    del buf[:take]
                    continue
                if len(buf) < i + len(start):
                    continue
                if not buf.startswith(start, i):
                    return result("unknown", detail="unexpected start frame")
                del buf[:i+len(start)]
                started = True
            # Only a suffix starting in RS could be a fragmented frame.
            i = buf.find(prefix)
            if i < 0:
                last = buf.rfind(b"\x1e")
                i = last if last >= 0 and prefix.startswith(buf[last:]) else len(buf)
            if not emit(i):
                return result("unknown", detail="output limit exceeded; use sink")
            if len(buf) < len(prefix):
                continue
            if not end.startswith(buf) and not buf.startswith(end):
                return result("unknown", detail="unexpected command frame")
            j = buf.find(b"\x1f")
            if j < 0 and len(buf) <= len(end) + 3:
                continue
            rc = buf[len(end):j]
            if j < 0 or not re.fullmatch(rb"[0-9]{1,3}", rc) or int(rc) > 255:
                return result("unknown", detail="invalid exit status")
            if prefix in buf[j+1:]:
                return result("unknown", detail="duplicate completion frame")
            # A prompt or an asynchronous message can share the final read.
            pending.extend(buf[j+1:])
            return result("completed", int(rc))
        return result("timeout", detail="completion not confirmed")
    except serial.SerialTimeoutException as exc:
        return result("timeout", detail=str(exc))
    except (serial.SerialException, OSError) as exc:
        return result("disconnected", detail=str(exc))


class PassivePort(serial.Serial):
    """POSIX pySerial normally drops queued RX bytes when opening the port."""

    def _reset_input_buffer(self):
        if self.is_open:
            super()._reset_input_buffer()

    def _reconfigure_port(self, *args, **kwargs):
        import termios
        if not self.is_open:
            self._original = termios.tcgetattr(self.fd)
        super()._reconfigure_port(*args, **kwargs)
        if not self.is_open and hasattr(termios, "TIOCEXCL"):
            import fcntl
            fcntl.ioctl(self.fd, termios.TIOCEXCL)

    def close(self):
        if not self.is_open:
            return super().close()
        import termios
        try:
            termios.tcsetattr(self.fd, termios.TCSANOW, self._original)
        finally:
            try:
                if hasattr(termios, "TIOCNXCL"):
                    import fcntl
                    fcntl.ioctl(self.fd, termios.TIOCNXCL)
            finally:
                super().close()
