"""DeviceStatus: the device state, from FMBX or from the log."""

from dataclasses import dataclass
from typing import Literal

from tlk.fmbx import StatusValue

# Status ids → DeviceStatus fields, as observed in the replies of a GH5200
# (docs/protocollo.md, «ID di stato letti da tlk»).
_STATUS_IDS = {
    "modem": 512,
    "sim": 513,
    "operator": 514,
    "signal": 515,
    "gprs": 516,
    "records_sent": 541,
    "last_record": 542,
    "last_server_response": 543,
    "battery_pct": 775,
    "voltage_mv": 773,  # supply voltage (USB or external), mV
    "gnss_fix": 256,
    "satellites": 273,  # in use (264 is the number visible)
}


@dataclass(frozen=True, kw_only=True)
class DeviceStatus:
    """Device state. Same types and units whatever the ``source``.

    ``None`` means unknown. Contract, identical for ``"fmbx"`` and ``"log"``:

    - ``modem``, ``gprs``: int, 1 working/active, 0 not. ``sim``: int, the
      FMBX SIM state code.
    - ``operator``: int, the numeric operator code (22210), not a string.
    - ``signal``: int, the FMBX level (0-4), not the raw +CSQ 0-31.
    - ``records_sent``: int, the device counter of records sent.
    - ``last_record``, ``last_server_response``: int, epoch seconds (UTC), e.g. 1796215387.
    - ``battery_pct``: int percent; ``voltage_mv``: supply in mV.
    - ``gnss_fix``: int, 0 means no fix; ``satellites``: int, in use.

    FMBX fills every field. The log (``tlk.logparse.status_from_events``)
    fills only what it states clearly, converted to the same representation:
    ``modem``, ``operator``, ``gprs``, ``last_server_response`` and
    ``gnss_fix``; the rest stays ``None``. Log times are read as UTC.
    """

    modem: StatusValue | None = None
    sim: StatusValue | None = None
    operator: StatusValue | None = None
    signal: StatusValue | None = None
    gprs: StatusValue | None = None
    records_sent: StatusValue | None = None
    last_record: StatusValue | None = None
    last_server_response: StatusValue | None = None
    battery_pct: StatusValue | None = None
    voltage_mv: StatusValue | None = None
    gnss_fix: StatusValue | None = None
    satellites: StatusValue | None = None
    source: Literal["fmbx", "log"]

    @classmethod
    def from_values(cls, values: dict[int, StatusValue]) -> "DeviceStatus":
        return cls(
            **{field: values.get(status_id) for field, status_id in _STATUS_IDS.items()},
            source="fmbx",
        )
