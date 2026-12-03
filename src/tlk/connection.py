"""Choosing and opening the device: shared by the headless commands and the TUI."""

import json
from pathlib import Path

from tlk.errors import MissingInput, NoDevice
from tlk.fake import FakeDevice
from tlk.router import SILENCE, PortOwner
from tlk.session import DeviceSession
from tlk.transport import DeviceCandidate, Transport

NO_DEVICE_MESSAGE = (
    "Nessun dispositivo Teltonika trovato. Controlla: il cavo USB (alcuni cavi portano "
    "solo la corrente, non i dati), che il dispositivo sia acceso e, su Windows, che il "
    "driver USB di Teltonika sia installato. Poi riprova."
)


class MultipleDevices(MissingInput):
    """More than one device connected: the caller must say which one."""

    def __init__(self, devices: list[DeviceCandidate]):
        ports = ", ".join(f"{d.port} ({d.description})" if d.description else d.port for d in devices)
        super().__init__(
            f"Sono collegati {len(devices)} dispositivi: {ports}. Indica quale usare con --porta PORTA."
        )
        self.devices = list(devices)
        self.dati = {"dispositivi": self.devices}


def single_device(devices: list[DeviceCandidate]) -> DeviceCandidate:
    """The one device found; ``NoDevice`` with none, ``MultipleDevices`` with more."""
    if not devices:
        raise NoDevice(NO_DEVICE_MESSAGE)
    if len(devices) > 1:
        raise MultipleDevices(devices)
    return devices[0]


def fake_device(folder: Path) -> FakeDevice:
    """The ``--finto`` device: replies from ``folder``, FMBX status if present."""
    if not folder.is_dir():
        raise MissingInput(f"La cartella del dispositivo finto non esiste: {folder}")
    status_file = folder / "status_device.json"
    payloads = None
    if status_file.is_file():
        try:
            payloads = [bytes.fromhex(item) for item in json.loads(status_file.read_text("utf-8"))]
        except (ValueError, TypeError, OSError) as exc:
            raise MissingInput(f"{status_file.name} non è valido: {exc}") from exc
    try:
        return FakeDevice(folder, status_payloads=payloads)
    except OSError as exc:
        raise MissingInput(f"Nella cartella {folder} mancano le risposte del dispositivo finto") from exc


def open_session(transport: Transport, *, silence: float = SILENCE) -> DeviceSession:
    """Open the port and return its session; the caller must ``close()`` it.

    If opening fails the port is already closed again (``PortOwner.start``).
    """
    owner = PortOwner(transport, silence=silence)
    owner.start()
    return DeviceSession(owner)
