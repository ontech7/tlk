"""Serial transport, device discovery and the port-busy mapping.

Only bytes accepted by ``commands.assert_allowed`` ever reach the port.
"""

import errno
import os
import re
import time
from dataclasses import dataclass
from typing import Protocol

import serial
from serial.tools import list_ports

from tlk import commands
from tlk.errors import NoDevice, PortBusy, PortPermission, TlkError

# USB ids the supported devices present (0x0E8D is the MediaTek vendor id).
USB_VID = 0x0E8D
USB_PID = 0x0023
# Commands and log travel on USB interface 0 (MI_00); see docs/protocollo.md.
CONFIG_INTERFACE = 0

BAUDRATE = 115200
OPEN_ATTEMPTS = 4
OPEN_RETRY_DELAY = 0.3  # seconds between open attempts
WRITE_TIMEOUT = 2  # seconds: a device that stops reading must not block a write

# Markers of a port held by another program (pyserial message text, lowercased).
# On Windows pyserial raises a single string whose text is localized
# ("Accesso negato."); "permissionerror(13" is the stable part of its repr.
_BUSY_MARKERS = ("busy", "access is denied", "exclusively lock", "permissionerror(13")
_BUSY_ERRNOS = (errno.EBUSY, errno.EACCES, errno.EAGAIN)
# A port that does not exist on Windows: a single string again, no errno
# ("could not open port 'COM9': FileNotFoundError(2, ...)").
_MISSING_MARKERS = ("filenotfounderror(",)
_OPEN_FAILED = "could not open port"
# On POSIX, EACCES is a permission problem on the device file (Linux: the user
# is not in the dialout group), not a busy port. Patched by the tests.
POSIX = os.name == "posix"

# Windows "MI_00" in the hardware id, or Windows/Linux location "1-2:x.0" / "1-2:1.0".
_INTERFACE_FROM_ID = re.compile(r"MI_(\d+)|[:x]\d*\.(\d+)$", re.IGNORECASE)
# macOS exposes no interface number: it is the last digit of "usbmodem<location><if>".
_INTERFACE_FROM_PATH = re.compile(r"usbmodem\d*(\d)$")


class Transport(Protocol):
    """What the rest of tlk needs from a port (real or fake)."""

    def open(self) -> None: ...

    def close(self) -> None: ...

    def write(self, data: bytes) -> None: ...

    def read(self, n: int, timeout: float) -> bytes:
        """Up to ``n`` bytes; waits at most ``timeout`` s for the first one."""
        ...


@dataclass(frozen=True)
class DeviceCandidate:
    port: str
    description: str
    vid: int
    pid: int
    interface: int | None


def _interface_of(info) -> int | None:
    for text in (info.hwid, info.location):
        m = _INTERFACE_FROM_ID.search(text or "")
        if m:
            return int(m.group(1) or m.group(2))
    m = _INTERFACE_FROM_PATH.search(info.device or "")
    return int(m.group(1)) if m else None


def find_devices() -> list[DeviceCandidate]:
    """Teltonika ports on interface 0, sorted by port name.

    A port whose interface cannot be determined is kept only if it is the
    sole port with these VID/PID.
    """
    ours = [
        (info, _interface_of(info))
        for info in list_ports.comports()
        if info.vid == USB_VID and info.pid == USB_PID
    ]
    found = []
    for info, interface in ours:
        if interface == CONFIG_INTERFACE or (interface is None and len(ours) == 1):
            found.append(
                DeviceCandidate(
                    port=info.device,
                    description=info.description or "",
                    vid=info.vid,
                    pid=info.pid,
                    interface=interface,
                )
            )
    return sorted(found, key=lambda c: c.port)


def busy_message(port: str) -> str:
    return (
        f"La porta {port} è occupata: la sta usando un altro programma, "
        "per esempio il Configurator di Teltonika, un altro tlk o screen. "
        "Chiudilo e riprova."
    )


def permission_message(port: str) -> str:
    return (
        f"Non hai i permessi per aprire la porta {port}. Su Linux aggiungi il tuo utente al gruppo "
        "dialout (su Arch e Fedora può essere uucp), per esempio con "
        "«sudo usermod -aG dialout $USER», poi esci dalla sessione e rientra. "
        "Su macOS succede di rado: controlla i permessi della porta."
    )


def _is_busy(exc: OSError) -> bool:
    text = str(exc).lower()
    return any(m in text for m in _BUSY_MARKERS) or getattr(exc, "errno", None) in _BUSY_ERRNOS


class SerialTransport:
    def __init__(self, port: str):
        self.port = port
        self._ser: serial.Serial | None = None

    def open(self) -> None:
        if self._ser is not None:
            return
        last: serial.SerialException | None = None
        for attempt in range(OPEN_ATTEMPTS):
            if attempt:
                time.sleep(OPEN_RETRY_DELAY)
            ser = serial.Serial(
                baudrate=BAUDRATE,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                dsrdtr=False,
                rtscts=False,
                # Exclusive lock (POSIX): a second tlk or screen gets "busy".
                exclusive=True,
                timeout=0,
                write_timeout=WRITE_TIMEOUT,
            )
            ser.port = self.port
            try:
                ser.open()
            except serial.SerialException as exc:
                last = exc
                continue
            try:
                ser.dtr = True
                ser.rts = True
            except OSError as exc:  # SerialException is an OSError
                # Never leave a half-configured port open.
                ser.close()
                raise self._open_error(exc) from exc
            self._ser = ser
            return
        assert last is not None
        raise self._open_error(last) from last

    def _open_error(self, exc: OSError) -> TlkError:
        code = getattr(exc, "errno", None)
        if POSIX and code == errno.EACCES:
            return PortPermission(permission_message(self.port))
        if _is_busy(exc):
            return PortBusy(busy_message(self.port))
        text = str(exc).lower()
        if (
            code == errno.ENOENT
            or any(m in text for m in _MISSING_MARKERS)
            or (code is None and text.startswith(_OPEN_FAILED))
        ):
            return NoDevice(
                f"La porta {self.port} non esiste: controlla il cavo USB e, su Windows, il driver"
            )
        return TlkError(f"Impossibile aprire la porta {self.port}: {exc}")

    def close(self) -> None:
        ser, self._ser = self._ser, None
        if ser is not None:
            ser.close()

    def _port(self) -> serial.Serial:
        if self._ser is None:
            raise serial.SerialException("Porta non aperta")
        return self._ser

    def write(self, data: bytes) -> None:
        # Validated first: a forbidden command never touches the port.
        commands.assert_allowed(data)
        ser = self._port()
        ser.write(data)
        ser.flush()

    def read(self, n: int, timeout: float) -> bytes:
        if n <= 0:
            return b""
        ser = self._port()
        if ser.timeout != timeout:
            # Only when it changes: on Windows pyserial reconfigures the port at
            # every assignment, and the reader calls this ~20 times a second.
            ser.timeout = timeout
        first = ser.read(1)
        if not first or n <= 1:
            return first
        # Take what has already arrived, without waiting for n bytes.
        rest = min(n - 1, ser.in_waiting)
        return first + ser.read(rest) if rest else first
