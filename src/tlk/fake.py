"""FakeDevice: a Transport that answers the allowed commands from fixtures.

It validates every write with ``commands.assert_allowed`` (like the real
transport), records it in ``received``, keeps the parameters written with
``:cfg_setparam`` in ``params`` and can simulate a busy port or a cable
pulled after a given command.

Like the device, it answers ``:cfg_getcfg``, ``:cfg_setparam`` and
``:cfg_save`` only in config mode (between ``:cfg_connect`` and
``:cfg_disconnect``), and follows ``.log:0`` / ``.log:1`` (on at start: a
plugged-in device may already be sending its log). ``emit_log`` sends log lines while the log is on;
``inject_log`` lines are mixed into the replies to ``:cfg_connect`` (before
the tag) and ``:cfg_getcfg`` (in the middle) even with the log off, to
simulate log output racing a reply.

Writes: ``ignore_writes`` acknowledges ``:cfg_setparam`` without applying
it (the readback differs), ``setparam_shortfall`` acknowledges that many
pairs fewer than sent, ``mute_setparam`` never answers it and ``fail_save``
answers ``:cfg_save`` with ``:0``. The replies ``<SETPARAM_RESULT>:n`` and
``<SAVE_CFG_RESULT>:1`` are the ones seen on the GH5200 (FW 55.02.03).

FMBX: with ``status_payloads`` it answers the status request (0x0002), in and
out of config mode, with an Ack announcing one ``0x0003`` frame per payload,
all with the request's RequestId. Without it, FMBX frames get no answer (as a
device whose firmware ignores them).
"""

import re
import struct
import threading
from pathlib import Path

import serial

from tlk import commands, fmbx
from tlk.errors import PortBusy
from tlk.transport import busy_message

_LOG_OFF_REPLY = b"Log Disabled for UART[2]\r"
_LOG_ON_REPLY = b"Log Enabled for UART[2]\r"

_FIXTURE_FILES = {
    commands.CFG_INFO: "cfg_info.bin",
    commands.SEC_STATUS: "secstatus.bin",
    commands.CFG_CONNECT: "cfg_connect.bin",
    commands.CFG_GETCFG: "getcfg.bin",
}
_PROTECTED_SECSTATUS = b"<SECSTAT>1,1,0,0,5\r"
_CONNECT_TAG = b"<CFG_CONNECT>\r"
_SETPARAM_PREFIX = b":cfg_setparam:"
_GETCFG_LINE = re.compile(rb"(\d+):")
# A decimal parameter as the device keeps it: always six decimals ("0.700000").
_DEVICE_FLOAT = re.compile(rb"(\d+):(-?\d+\.\d{6})$")


def _log_bytes(lines: list[str]) -> bytes:
    """Log lines as the device sends them: each ends with CR unless it has CR/LF."""
    return b"".join(
        (line if line.endswith(("\r", "\n")) else line + "\r").encode("latin-1") for line in lines
    )


class FakeDevice:
    port = "finto"  # what the TUI shows as the port name

    def __init__(
        self,
        fixtures_dir: Path,
        *,
        disconnect_after: str | None = None,
        busy: bool = False,
        protected: bool = False,
        inject_log: list[str] | None = None,
        status_payloads: list[bytes] | None = None,
        ignore_writes: bool = False,
        fail_save: bool = False,
        setparam_shortfall: int = 0,
        mute_setparam: bool = False,
    ):
        self._replies = {
            command: (Path(fixtures_dir) / name).read_bytes()
            for command, name in _FIXTURE_FILES.items()
        }
        # Decimal parameters: a setparam "0.7" reads back "0.700000", as on the device.
        self._float_ids = {
            int(m.group(1))
            for line in self._replies[commands.CFG_GETCFG].split(b"\r")
            if (m := _DEVICE_FLOAT.match(line))
        }
        if protected:
            self._replies[commands.SEC_STATUS] = _PROTECTED_SECSTATUS
        self.disconnect_after = disconnect_after
        self.busy = busy
        self.inject_log = list(inject_log or [])
        self.status_payloads = None if status_payloads is None else list(status_payloads)
        self.ignore_writes = ignore_writes
        self.fail_save = fail_save
        self.setparam_shortfall = setparam_shortfall
        self.mute_setparam = mute_setparam
        self.received: list[bytes] = []
        self.params: dict[int, str] = {}
        self.log_enabled = True
        self.config_mode = False
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._data = threading.Condition(self._lock)
        self._is_open = False
        self._disconnected = False

    # --- Transport -------------------------------------------------------

    def open(self) -> None:
        if self.busy:
            raise PortBusy(busy_message("finta"))
        self._is_open = True

    def close(self) -> None:
        self._is_open = False

    def write(self, data: bytes) -> None:
        commands.assert_allowed(data)
        with self._lock:
            self._check_usable()
            self.received.append(data)
            self._buffer += self._reply(data)
            if self._matches_disconnect(data):
                self._disconnected = True
            self._data.notify_all()

    def read(self, n: int, timeout: float) -> bytes:
        if n <= 0:
            return b""
        with self._data:
            self._check_usable()
            if not self._buffer:
                # Wakes up as soon as a reply or a log line is queued.
                self._data.wait(timeout)
                self._check_usable()
            chunk = bytes(self._buffer[:n])
            del self._buffer[:n]
            return chunk

    # --- test helpers ----------------------------------------------------

    def emit_log(self, lines: list[str]) -> None:
        """Send log lines, as the device does on its own while the log is on."""
        with self._data:
            if self.log_enabled:
                self._buffer += _log_bytes(lines)
                self._data.notify_all()

    # --- internals -------------------------------------------------------

    def _check_usable(self) -> None:
        if not self._is_open:
            raise serial.SerialException("Porta non aperta")
        if self._disconnected:
            # What pyserial raises when the cable is pulled.
            raise serial.SerialException("device disconnected or multiple access on port?")

    def _matches_disconnect(self, data: bytes) -> bool:
        if self.disconnect_after is None:
            return False
        text = data.decode("latin-1").rstrip("\r")
        return text == self.disconnect_after or text.startswith(self.disconnect_after + ":")

    def _reply(self, data: bytes) -> bytes:
        if data == commands.LOG_OFF:
            self.log_enabled = False
            return _LOG_OFF_REPLY
        if data == commands.LOG_ON:
            self.log_enabled = True
            return _LOG_ON_REPLY
        if data == commands.CFG_CONNECT:
            self.config_mode = True
            reply = self._replies[data]
            return reply.replace(_CONNECT_TAG, _log_bytes(self.inject_log) + _CONNECT_TAG, 1)
        if data == commands.CFG_DISCONNECT:
            # No reply, as on the device.
            self.config_mode = False
            return b""
        if data in (commands.CFG_INFO, commands.SEC_STATUS):
            return self._replies[data]
        if data.startswith(fmbx.MAGIC):
            return self._fmbx_reply(data)
        if not self.config_mode:
            # The device ignores config commands outside config mode.
            return b""
        if data == commands.CFG_GETCFG:
            return self._getcfg_reply()
        if data.startswith(_SETPARAM_PREFIX):
            if self.mute_setparam:
                return b""
            pairs = data[len(_SETPARAM_PREFIX) : -1].decode("ascii").split(";")
            if not self.ignore_writes:
                for pair in pairs:
                    param_id, value = pair.split(":", 1)
                    self.params[int(param_id)] = self._stored(int(param_id), value)
            return b"<SETPARAM_RESULT>:%d\r" % (len(pairs) - self.setparam_shortfall)
        if data == commands.CFG_SAVE:
            return b"<SAVE_CFG_RESULT>:%d\r" % (0 if self.fail_save else 1)
        return b""

    def _stored(self, param_id: int, value: str) -> str:
        """The value as the device keeps it: decimals with six digits after the point."""
        if param_id in self._float_ids:
            try:
                return f"{float(value):.6f}"
            except ValueError:
                pass
        return value

    def _fmbx_reply(self, data: bytes) -> bytes:
        request_id, command_id = struct.unpack_from(">IH", data, len(fmbx.MAGIC))
        if self.status_payloads is None or command_id != fmbx.GET_STATUS:
            return b""
        count = len(self.status_payloads)
        reply = fmbx.build_frame(request_id, fmbx.ACK, bytes([count]))
        for payload in self.status_payloads:
            reply += fmbx.build_frame(request_id, fmbx.STATUS_DATA, payload)
        return reply

    def _getcfg_reply(self) -> bytes:
        """The fixture configuration with the written parameters applied."""
        lines = self._replies[commands.CFG_GETCFG].split(b"\r")
        for i, line in enumerate(lines):
            m = _GETCFG_LINE.match(line)
            if m and int(m.group(1)) in self.params:
                lines[i] = b"%s:%s" % (m.group(1), self.params[int(m.group(1))].encode("ascii"))
        reply = b"\r".join(lines)
        if not self.inject_log:
            return reply
        # Log lines in the middle of the parameter block, at a line boundary.
        middle = reply.index(b"\r", len(reply) // 2) + 1
        return reply[:middle] + _log_bytes(self.inject_log) + reply[middle:]
