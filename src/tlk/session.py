"""DeviceSession: device operations on top of a PortOwner."""

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from tlk import commands, fmbx
from tlk.cfgfile import backup_path, cfg_from_device, write_cfg
from tlk.errors import (
    ConnectionLost,
    DeviceProtected,
    InvalidValue,
    ProtocolError,
    ReadbackMismatch,
    ResponseTimeout,
    TlkError,
    WriteFailed,
)
from tlk.fmbx import StatusValue, decode_status
from tlk.logparse import LogEvent, parse_line, status_from_events
from tlk.metadata.params import ParamSpec, same_value, validate
from tlk.router import PortOwner
from tlk.status import DeviceStatus
from tlk.textproto import (
    SecStatus,
    chunk_setparam,
    parse_getcfg,
    parse_info,
    parse_save_result,
    parse_secstatus,
    parse_setparam_result,
)

_logger = logging.getLogger(__name__)

CONNECT_TAG = b"<CFG_CONNECT>\r"
# End of the :cfg_getcfg reply (docs/protocollo.md, «Lettura della configurazione»).
GETCFG_END = b"\x17\x1c\x14\x00\r"

INFO_TIMEOUT = 5.0
SECSTATUS_TIMEOUT = 5.0
CONNECT_TIMEOUT = 10.0
DISCONNECT_TIMEOUT = 2.0
GETCFG_TIMEOUT = 30.0
GETCFG_ATTEMPTS = 3
GETCFG_RETRY_DELAY = 1.0  # seconds between getcfg attempts
# Short: a device that ignores FMBX must not hold the status for long.
STATUS_TIMEOUT = 3.0
# Replies to setparam and save are one line "<TAG>:<n>" ended by CR (docs/protocollo.md).
# Not silence: a save writes flash (1.25 s on the GH5200) and stays quiet.
SETPARAM_END = b"\r"
SAVE_END = b"\r"
SETPARAM_TIMEOUT = 10.0
# Generous: the GH5200 answers after about 1.25 s, other models may be slower.
SAVE_TIMEOUT = 30.0

# How many recent log events the session keeps for the log-based status.
LOG_EVENTS_KEPT = 500

_PROTECTED_MESSAGE = (
    "Il dispositivo è protetto da keyword: con tlk sono possibili solo info, stato, diagnosi e log. "
    "Per sbloccarlo usa il Configurator di Teltonika."
)


@dataclass(frozen=True)
class DeviceInfo:
    firmware: str
    cfg_version: str
    hardware: str
    imei: str
    spec_id: str
    fw_revision: str
    sim1: str
    raw: dict[int, str]

    @classmethod
    def from_raw(cls, raw: dict[int, str]) -> "DeviceInfo":
        # Keys as in docs/protocollo.md («Informazioni»); a missing key reads as "".
        return cls(
            firmware=raw.get(0, ""),
            cfg_version=raw.get(1, ""),
            hardware=raw.get(2, ""),
            imei=raw.get(3, ""),
            spec_id=raw.get(11, ""),
            fw_revision=raw.get(13, ""),
            sim1=raw.get(5, ""),
            raw=raw,
        )


@dataclass
class WriteReport:
    """Outcome of ``write_config``.

    ``backup`` is the ``.cfg`` of the configuration before the write (``None``
    when nothing had to change), ``written`` the values the device
    acknowledged, ``uncertain`` the values sent in a block that got no
    (or a short) acknowledgement, so they may or may not be applied, and
    ``verified`` whether each written value reads back equal.

    ``error`` is the Italian message of the failure. It is also set, as a
    warning, on a report that ``write_config`` returns normally: the write was
    saved and verified, but leaving config mode was not confirmed.
    """

    backup: Path | None = None
    written: dict[int, str] = field(default_factory=dict)
    uncertain: dict[int, str] = field(default_factory=dict)
    verified: dict[int, bool] = field(default_factory=dict)
    error: str | None = None


class DeviceSession:
    def __init__(self, owner: PortOwner):
        self._owner = owner
        # Recent log events, for the status fallback (see watch_log).
        self._log_events: deque[LogEvent] = deque(maxlen=LOG_EVENTS_KEPT)
        self._log_lock = threading.Lock()
        self._unwatch: Callable[[], None] | None = None
        self._fmbx_missing = False

    @property
    def port(self) -> str:
        """Name of the serial port this session is on."""
        return self._owner.port

    @property
    def fmbx_missing(self) -> bool:
        """The last FMBX status request got no answer at all (the device ignores FMBX)."""
        return self._fmbx_missing

    def info(self) -> DeviceInfo:
        reply = self._owner.request(commands.CFG_INFO, None, INFO_TIMEOUT)
        return DeviceInfo.from_raw(parse_info(reply))

    def sec_status(self) -> SecStatus:
        reply = self._owner.request(commands.SEC_STATUS, None, SECSTATUS_TIMEOUT)
        return parse_secstatus(reply)

    def status(self, timeout: float = STATUS_TIMEOUT) -> DeviceStatus:
        """Device status over FMBX (status request 0x0002); from the log if FMBX fails.

        Works in and out of config mode. ``ConnectionLost`` is raised. No
        answer within ``timeout`` means FMBX is not available: the log is used.
        Any other protocol error (bad frame, error response, undecodable
        status) is logged at debug level with its reason, then the log is used
        too, so a caller such as the TUI keeps going.

        A timeout sets ``fmbx_missing`` (an answer clears it): a caller can
        then use ``status_from_log`` without holding the port, and the log, for
        the whole timeout at every refresh.
        """
        try:
            frames = self._owner.request_frames(fmbx.GET_STATUS, b"", timeout)
            self._fmbx_missing = False
            values: dict[int, StatusValue] = {}
            for frame in frames:
                if frame.response_id == fmbx.STATUS_DATA:
                    # Each frame carries a whole payload with its own first byte
                    # (verified on the device: 7 frames, no id repeated).
                    values.update(decode_status(frame.payload))
        except ConnectionLost:
            raise
        except ResponseTimeout:
            self._fmbx_missing = True
            return self._status_from_log()
        except ProtocolError as exc:
            _logger.debug("FMBX status unusable, using the log: %s", exc.message)
            return self._status_from_log()
        if not any(frame.response_id == fmbx.STATUS_DATA for frame in frames):
            ids = ", ".join(f"0x{frame.response_id:04X}" for frame in frames) or "none"
            _logger.debug("FMBX status without status data (response ids: %s), using the log", ids)
            return self._status_from_log()
        return DeviceStatus.from_values(values)

    def read_config(self) -> dict[int, str]:
        """The whole configuration as {id: value} (read only)."""
        with self.config_mode():
            return self._getcfg()

    def write_config(
        self, changes: dict[int, str], specs: dict[int, ParamSpec] | None
    ) -> WriteReport:
        """Write ``changes`` ({id: value}): backup, setparam, save, readback.

        Every value is validated (against ``specs`` when given) and every
        command built before any byte reaches the port: ``InvalidValue`` or
        ``ForbiddenCommand`` mean nothing was sent. Then, in one config mode:
        full read, backup ``.cfg`` of that read, ``:cfg_setparam`` in chunks
        (each acknowledged with its number of pairs), ``:cfg_save``, full
        read again and comparison.

        Values already equal on the device are not written; when nothing
        changes no setparam or save is sent and no backup is made (the
        configuration is untouched). An id the device does not have raises
        ``InvalidValue`` before anything is written.

        From the backup on, a failure (cable pulled, timeout, unexpected
        reply) raises ``WriteFailed`` and a readback that differs raises
        ``ReadbackMismatch``; both carry the report in ``report`` and an
        Italian message saying what was written, what may have been applied
        and where the backup is.

        If the write was saved and verified but ``:cfg_disconnect`` fails (or
        Ctrl+C arrives while leaving), the report is returned, not an error:
        the configuration is done, and ``report.error`` carries the warning.
        """
        targets = {
            pid: validate(specs.get(pid) if specs else None, value)
            for pid, value in changes.items()
        }
        chunk_setparam(targets)  # the same checks as the real commands, sent or not
        report = WriteReport()
        if not targets:
            return report
        info = self.info()  # asked outside config mode only (docs/protocollo.md)
        done = False
        try:
            with self.config_mode():
                self._write_in_config_mode(report, info, targets, specs)
                done = bool(report.written)  # saved and verified
        except (ProtocolError, KeyboardInterrupt) as exc:
            if not done:
                raise
            # Only leaving config mode failed: the write itself is complete.
            report.error = _not_left(report, _reason(exc))
        return report

    def _write_in_config_mode(
        self,
        report: WriteReport,
        info: DeviceInfo,
        targets: dict[int, str],
        specs: dict[int, ParamSpec] | None,
    ) -> None:
        """Read, backup, setparam, save, readback; ``report`` is filled in place.

        "Equal" is ``same_value``: the device keeps decimals as "0.700000", so a
        "0.7" is neither written again nor a readback mismatch.
        """

        def spec(pid: int) -> ParamSpec | None:
            return specs.get(pid) if specs else None

        current = self._getcfg()
        unknown = sorted(pid for pid in targets if pid not in current)
        if unknown:
            raise InvalidValue(
                "Il dispositivo non ha i parametri "
                f"{', '.join(map(str, unknown))}: nessun parametro è stato scritto"
            )
        pending = {
            pid: value for pid, value in targets.items() if not same_value(spec(pid), current[pid], value)
        }
        if not pending:
            return
        self._backup(report, info, current)
        saved = False
        try:
            self._setparam(report, pending)
            self._save()
            saved = True
            readback = self._getcfg()
        except (ProtocolError, KeyboardInterrupt) as exc:
            message = _interrupted(report, saved, _reason(exc))
            raise _failure(WriteFailed, report, message) from exc
        report.verified = {
            pid: same_value(spec(pid), readback.get(pid), value) for pid, value in report.written.items()
        }
        different = [pid for pid, ok in report.verified.items() if not ok]
        if different:
            raise _failure(ReadbackMismatch, report, _mismatch(report, different))

    @contextmanager
    def config_mode(self) -> Iterator[None]:
        """Config mode, always closed with ``:cfg_disconnect``.

        A device protected by keyword raises ``DeviceProtected`` before any
        ``:cfg_connect``. The disconnect is sent even if the connect itself
        fails or times out (the device may have entered config mode anyway),
        on any exception and on Ctrl+C. A failing disconnect never hides the
        original error. ``PortOwner.stop()`` is the backstop if the disconnect
        itself is interrupted.
        """
        self._require_unprotected()
        failed = True
        try:
            self._owner.request(commands.CFG_CONNECT, CONNECT_TAG, CONNECT_TIMEOUT)
            yield
            failed = False
        finally:
            try:
                self._disconnect()
            except TlkError:
                if not failed:
                    raise

    # --- internals ----------------------------------------------------------------

    def status_from_log(self) -> DeviceStatus:
        """The status rebuilt from the recent log events only: nothing is sent to the device."""
        return self._status_from_log()

    def _status_from_log(self) -> DeviceStatus:
        """Status when FMBX gives no answer, from the recent log events.

        With no events (nobody asked for the log, see ``watch_log``) every
        field is unknown: the device log is never turned on just for this.
        """
        return status_from_events(self.log_events())

    # --- log events ---------------------------------------------------------------

    def watch_log(self) -> Callable[[], None]:
        """Start keeping the last ``LOG_EVENTS_KEPT`` log events. Returns the stop.

        Subscribing asks the router for the device log (it turns it on if
        needed), so call this only when the log is wanted anyway, e.g. the
        log panel is open. Calling it again returns the same stop.
        """
        if self._unwatch is None:
            self._unwatch = self._owner.subscribe_log(self._on_log_line)

        def stop() -> None:
            unwatch, self._unwatch = self._unwatch, None
            if unwatch is not None:
                unwatch()

        return stop

    def subscribe_log(self, callback: Callable[[str], None]) -> Callable[[], None]:
        """Each raw log line to ``callback`` (on the port reader thread). Returns the unsubscribe.

        The router turns the device log on while someone listens. After the
        unsubscribe the log stays on until the next request (see ``log_off``).
        """
        return self._owner.subscribe_log(callback)

    def log_off(self) -> None:
        """One request with no subscriber left, so the router turns the device log off.

        Best effort: a device that does not answer is left as it is.
        """
        try:
            self.info()
        except TlkError:
            pass

    @property
    def alive(self) -> bool:
        """The port reader is still running (cable in place, session not closed)."""
        return self._owner.reader_alive

    def close(self) -> None:
        """Stop the port owner: pending request interrupted, config mode left, port closed."""
        self._owner.stop()

    def log_events(self) -> list[LogEvent]:
        """The recent log events, oldest first (a copy)."""
        with self._log_lock:
            return list(self._log_events)

    def _on_log_line(self, line: str) -> None:
        event = parse_line(line)
        with self._log_lock:
            self._log_events.append(event)

    def _disconnect(self) -> None:
        # No reply: the request ends after the silence.
        try:
            self._owner.request(commands.CFG_DISCONNECT, None, DISCONNECT_TIMEOUT)
        except ConnectionLost:
            raise
        except ProtocolError:
            # Written, but the port never went quiet (log on): nothing to wait
            # for. If the write itself failed, PortOwner.stop() sends it again.
            pass

    def _require_unprotected(self) -> None:
        status = self.sec_status()
        if status.protected and not status.authorized:
            # Never :sec_login: wrong keywords consume the device's retries.
            raise DeviceProtected(_PROTECTED_MESSAGE)

    def _backup(self, report: WriteReport, info: DeviceInfo, current: dict[int, str]) -> None:
        """Save ``current`` as a ``.cfg`` before the first setparam."""
        try:
            path = backup_path(info, datetime.now())
            write_cfg(path, cfg_from_device(info, current))
        except (OSError, TlkError) as exc:
            reason = exc.message if isinstance(exc, TlkError) else (exc.strerror or str(exc))
            raise _failure(
                WriteFailed,
                report,
                f"Impossibile salvare il backup della configurazione ({reason}): "
                "nessun parametro è stato scritto",
            ) from exc
        report.backup = path

    def _setparam(self, report: WriteReport, pending: dict[int, str]) -> None:
        items = list(pending.items())  # chunk_setparam keeps this order
        for chunk in chunk_setparam(pending):
            count = chunk.count(b";") + 1  # values never hold ";"
            pairs, items = items[:count], items[count:]
            # Uncertain from the moment it may leave the port until its ack.
            report.uncertain = dict(pairs)
            reply = self._owner.request(chunk, SETPARAM_END, SETPARAM_TIMEOUT)
            accepted = parse_setparam_result(reply)
            if accepted != count:
                raise ProtocolError(f"Il dispositivo ha accettato {accepted} parametri su {count}")
            report.written.update(pairs)
            report.uncertain = {}

    def _save(self) -> None:
        reply = self._owner.request(commands.CFG_SAVE, SAVE_END, SAVE_TIMEOUT)
        if not parse_save_result(reply):
            raise ProtocolError("Il dispositivo non ha confermato il salvataggio")

    def _getcfg(self) -> dict[int, str]:
        for attempt in range(1, GETCFG_ATTEMPTS + 1):
            try:
                reply = self._owner.request(commands.CFG_GETCFG, GETCFG_END, GETCFG_TIMEOUT)
                return parse_getcfg(reply)
            except ConnectionLost:
                raise  # retrying a pulled cable is pointless
            except ProtocolError:
                if attempt == GETCFG_ATTEMPTS:
                    raise
            time.sleep(GETCFG_RETRY_DELAY)
        raise AssertionError("unreachable")


# --- write messages (ids only: values may be secrets) --------------------------


def _failure(cls: type[WriteFailed | ReadbackMismatch], report: WriteReport, message: str):
    report.error = message
    error = cls(message)
    error.report = report
    return error


def _ids(params: dict[int, str] | list[int]) -> str:
    return ", ".join(str(pid) for pid in params)


def _reason(exc: BaseException) -> str:
    if isinstance(exc, TlkError):
        return exc.message.rstrip(".")
    return "richiesta dell'utente (Ctrl+C)"


def _interrupted(report: WriteReport, saved: bool, reason: str) -> str:
    parts = [f"Scrittura interrotta: {reason}."]
    if report.written:
        parts.append(f"Parametri scritti e confermati dal dispositivo: {_ids(report.written)}.")
    if report.uncertain:
        parts.append(
            "Parametri inviati senza conferma, potrebbero essere stati applicati: "
            f"{_ids(report.uncertain)}."
        )
    if not report.written and not report.uncertain:
        parts.append("Nessun parametro è stato inviato.")
    if saved:
        parts.append("Il salvataggio è stato confermato, la rilettura di controllo no.")
    else:
        parts.append("Il salvataggio non è stato confermato.")
    parts.append(f"Backup della configurazione precedente: {report.backup}")
    return " ".join(parts)


def _not_left(report: WriteReport, reason: str) -> str:
    return (
        f"Parametri scritti, salvati e riletti uguali: {_ids(report.written)}. "
        f"L'uscita dalla modalità configurazione non è stata confermata ({reason}): "
        "se il dispositivo non torna online, scollegalo e ricollegalo. "
        f"Backup della configurazione precedente: {report.backup}"
    )


def _mismatch(report: WriteReport, different: list[int]) -> str:
    return (
        "La configurazione riletta è diversa da quella scritta "
        f"per i parametri {_ids(different)}, "
        "anche se il dispositivo ha confermato scrittura e salvataggio. "
        f"Backup della configurazione precedente: {report.backup}"
    )
