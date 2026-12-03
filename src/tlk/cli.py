"""Headless command line: ``tlk <sottocomando> [--json]``; without one, the TUI.

With ``--json`` every invocation prints exactly one envelope on stdout
(``log --segui`` prints one JSON object per event instead)::

    {"ok": bool, "comando": str, "dati": object|null,
     "errore": {"codice": str, "messaggio": str}|null}

and exits with the code of the error (``tlk.errors``). Without ``--json`` the
output is plain Italian text and an error is one line on stderr. Nothing ever
asks for input. The contract is documented in ``docs/headless.md``.

The port is only opened as ``with PortOwner(...)``: its reader stops and
config mode is closed on any error and on Ctrl+C.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.metadata
import json
import math
import queue
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import get_args

from tlk.cfgfile import backup_path, cfg_from_device, read_cfg, write_cfg
from tlk.connection import NO_DEVICE_MESSAGE, single_device
from tlk.connection import fake_device as _fake_device
from tlk.errors import (
    ConnectionLost,
    InvalidValue,
    MissingInput,
    NoDevice,
    ReadbackMismatch,
    TlkError,
    WriteFailed,
)
from tlk.guided import (
    finish_diagnosis,
    mask_changes,
    mask_values,
    model_check,
    plan_restore,
    restore_pending,
    specs_for,
    validated,
)
from tlk.guided import protected as _protected
from tlk.logparse import Category, LogEvent, parse_line
from tlk.metadata.params import ParamSpec
from tlk.metadata.store import ModelKey, data_dir, import_configurator
from tlk.profiles import KEYWORD_ID, diff, italian_names, load_profile
from tlk.redact import safe_message
from tlk.router import PortOwner
from tlk.session import DeviceSession
from tlk.transport import SerialTransport, Transport, find_devices

INTERRUPTED_EXIT = 130
DIAGNOSIS_SECONDS = 60
LOG_SECONDS = 10  # "log" without --segui collects this long
LOG_POLL = 0.2  # seconds between checks of the deadline and of the port while following the log

CATEGORIES: tuple[str, ...] = get_args(Category)

NO_TUI_MESSAGE = (
    "L'interfaccia interattiva non è ancora disponibile: usa i sottocomandi (tlk --help)"
)

@dataclasses.dataclass
class Result:
    """What a subcommand produced: ``dati`` for JSON, ``testo`` and ``avvisi`` for people."""

    dati: object
    testo: list[str] = dataclasses.field(default_factory=list)
    avvisi: list[str] = dataclasses.field(default_factory=list)


# --- JSON ---------------------------------------------------------------------


def to_json(value: object) -> object:
    """Plain JSON data: dataclasses by field name, dict keys as text, paths as text, bytes as hex."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_json(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(key): to_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_json(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _dumps(data: object) -> str:
    return json.dumps(to_json(data), ensure_ascii=False)


def _print(text: str, *, err: bool = False) -> None:
    print(text, file=sys.stderr if err else sys.stdout, flush=True)


def _envelope(command: str, data: object, error: TlkError | None = None) -> str:
    return _dumps(
        {
            "ok": error is None,
            "comando": command,
            "dati": data,
            "errore": None if error is None else {"codice": error.code, "messaggio": error.message},
        }
    )


# --- arguments ----------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    """Never exits on a bad argument: raises ``MissingInput`` (exit 2, envelope)."""

    def error(self, message: str):  # type: ignore[override]
        raise MissingInput(f"Argomenti non validi ({message}): vedi 'tlk --help'")


def _non_negative(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError(f"'{text}' non è un numero intero di secondi (0 o più)")
    return number


def _add_global_options(parser: argparse.ArgumentParser, *, sub: bool) -> None:
    # In the subparsers the defaults are SUPPRESS, so an option given before the
    # subcommand is not overwritten (tlk --json info == tlk info --json).
    def default(value):
        return argparse.SUPPRESS if sub else value

    parser.add_argument("--porta", default=default(None), help="porta seriale del dispositivo")
    parser.add_argument("--json", action="store_true", default=default(False), help="uscita JSON")
    parser.add_argument(
        "--finto", metavar="DIR", default=default(None), help="dispositivo finto con le risposte in DIR"
    )
    parser.add_argument(
        "--esperto", action="store_true", default=default(False), help="TUI in modalità esperto"
    )
    parser.add_argument(
        "--senza-animazione",
        action="store_true",
        default=default(False),
        help="TUI senza l'animazione d'avvio (anche con TLK_SENZA_ANIMAZIONE=1)",
    )


def _version() -> str:
    try:
        return importlib.metadata.version("tlk")
    except importlib.metadata.PackageNotFoundError:
        return "sconosciuta"


def build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False: "--conf" must never count as "--conferma".
    parser = _Parser(
        prog="tlk",
        description="Configura e diagnostica i dispositivi Teltonika via USB.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"tlk {_version()}")
    _add_global_options(parser, sub=False)
    subs = parser.add_subparsers(dest="comando", parser_class=_Parser, metavar="SOTTOCOMANDO")

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        p = subs.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        _add_global_options(p, sub=True)
        return p

    def confirm(p: argparse.ArgumentParser) -> None:
        p.add_argument("--conferma", action="store_true", help="scrive davvero (senza: solo anteprima)")

    add("rileva", "elenca i dispositivi collegati")
    add("info", "modello, firmware, IMEI, SIM")
    add("stato", "stato attuale (rete, dati, GPS, batteria)")
    p = add("leggi", "legge la configurazione (tutta o solo gli ID dati)")
    p.add_argument("ids", nargs="*", metavar="ID")
    p = add("scrivi", "scrive uno o più parametri")
    p.add_argument("valori", nargs="+", metavar="ID=VALORE")
    confirm(p)
    p = add("confronta", "confronta il dispositivo con un profilo o un file .cfg")
    p.add_argument("origine", metavar="PROFILO|FILE.cfg")
    p = add("applica", "applica un profilo")
    p.add_argument("profilo", metavar="PROFILO")
    confirm(p)
    p = add("backup", "salva la configurazione in un file .cfg")
    p.add_argument("file", nargs="?", metavar="FILE")
    p = add("ripristina", "riporta il dispositivo a un file .cfg")
    p.add_argument("file", metavar="FILE.cfg")
    confirm(p)
    p.add_argument(
        "--imei-diverso",
        action="store_true",
        help="il file è di un altro dispositivo o di origine ignota",
    )
    p = add("diagnosi", "cerca i problemi guardando stato e log")
    p.add_argument("--secondi", type=_non_negative, default=DIAGNOSIS_SECONDS, metavar="N")
    p.add_argument(
        "--senza-configurazione",
        action="store_true",
        help="non legge la configurazione (non entra in modalità configurazione)",
    )
    p = add("log", "eventi del log del dispositivo")
    p.add_argument("--segui", action="store_true", help="un evento per riga finché non premi Ctrl+C")
    p.add_argument("--secondi", type=_non_negative, default=None, metavar="N")
    p.add_argument("--categorie", default=None, metavar="c1,c2")
    p.add_argument(
        "--grezzo", action="store_true", help="aggiunge la riga originale (può contenere password)"
    )
    add("modelli", "modelli importati dal Configurator")
    p = add("importa-configurator", "importa i modelli dal Configurator di Teltonika (zip o exe)")
    p.add_argument("file", metavar="FILE")
    return parser


# --- device -------------------------------------------------------------------


def _transport(args: argparse.Namespace) -> Transport:
    if args.finto:
        return _fake_device(Path(args.finto))
    if args.porta:
        return SerialTransport(args.porta)
    return SerialTransport(single_device(find_devices()).port)


@contextmanager
def _device(args: argparse.Namespace) -> Iterator[tuple[PortOwner, DeviceSession]]:
    # The only way the port is opened: stop() always runs (reader, config mode).
    with PortOwner(_transport(args)) as owner:
        yield owner, DeviceSession(owner)


def _ids_text(ids) -> str:
    return ", ".join(str(pid) for pid in ids)


# --- subcommands: device information --------------------------------------------


def cmd_rileva(args) -> Result:
    if args.finto:
        devices = [{"port": "finto", "description": f"Dispositivo finto ({args.finto})"}]
        return Result({"dispositivi": devices}, [f"finto: dispositivo finto ({args.finto})"])
    devices = find_devices()
    if not devices:
        raise NoDevice(NO_DEVICE_MESSAGE)
    lines = [f"{d.port}: {d.description or 'dispositivo Teltonika'}" for d in devices]
    if len(devices) > 1:
        lines.append("Più dispositivi collegati: indica quale usare con --porta PORTA.")
    return Result({"dispositivi": devices}, lines)


def cmd_info(args) -> Result:
    with _device(args) as (_, session):
        info = session.info()
        protected = _protected(session)
    lines = [
        f"Modello: {info.hardware}",
        f"Firmware: {info.firmware} (revisione {info.fw_revision})",
        f"Versione della configurazione: {info.cfg_version}",
        f"IMEI: {info.imei}",
        f"SIM: {info.sim1 or 'sconosciuto'}",
    ]
    if protected:
        lines.append("Protetto da keyword: con tlk sono possibili solo info, stato, diagnosi e log.")
    return Result({**to_json(info), "protetto": protected}, lines)


_STATUS_LABELS = {
    "modem": "Modem (1 acceso)",
    "sim": "Stato della SIM (codice)",
    "operator": "Operatore",
    "signal": "Segnale (0-4)",
    "gprs": "Connessione dati (1 attiva)",
    "records_sent": "Record inviati",
    "last_record": "Ultimo record",
    "last_server_response": "Ultima risposta del server",
    "battery_pct": "Batteria (%)",
    "voltage_mv": "Alimentazione (mV)",
    "gnss_fix": "Fix GPS (0 nessuno)",
    "satellites": "Satelliti in uso",
}
_STATUS_TIMES = ("last_record", "last_server_response")


def _status_value(name: str, value: object) -> str:
    if value is None:
        return "sconosciuto"
    if name in _STATUS_TIMES and isinstance(value, int) and value > 0:
        try:
            return datetime.fromtimestamp(value, timezone.utc).strftime("%d/%m/%Y %H:%M:%S UTC")
        except (OverflowError, OSError, ValueError):
            pass
    return str(value)


def cmd_stato(args) -> Result:
    with _device(args) as (_, session):
        status = session.status()
    source = "stato del dispositivo" if status.source == "fmbx" else "log del dispositivo"
    lines = [f"Fonte: {source}"]
    lines += [
        f"{label}: {_status_value(name, getattr(status, name))}"
        for name, label in _STATUS_LABELS.items()
    ]
    return Result(status, lines)


def _parse_ids(texts: list[str]) -> list[int]:
    ids = []
    for text in texts:
        if not (text.isascii() and text.isdigit()):
            raise MissingInput(f"'{text}' non è un ID di parametro (serve un numero intero)")
        ids.append(int(text))
    return ids


def cmd_leggi(args) -> Result:
    ids = _parse_ids(args.ids)
    if KEYWORD_ID in ids:
        raise MissingInput("Il parametro 10 è la keyword del dispositivo: tlk non la legge mai")
    with _device(args) as (_, session):
        config = session.read_config()
    config.pop(KEYWORD_ID, None)  # never shown, as in the expert screen
    if ids:
        values = {pid: config[pid] for pid in ids if pid in config}
        missing = [pid for pid in ids if pid not in config]
    else:
        values, missing = dict(sorted(config.items())), []
    values = mask_values(values, set(ids))  # secrets only when asked by id
    names = italian_names()
    lines = [f"{pid}{f' ({names[pid]})' if pid in names else ''}: {value}" for pid, value in values.items()]
    warnings = [f"Il dispositivo non ha i parametri {_ids_text(missing)}."] if missing else []
    return Result({"parametri": values, "mancanti": missing}, lines, warnings)


# --- subcommands: writing -----------------------------------------------------


def _parse_pairs(texts: list[str]) -> dict[int, str]:
    values: dict[int, str] = {}
    for position, text in enumerate(texts, 1):
        key, sep, value = text.partition("=")  # the first "=": a value may hold more
        # The argument is never echoed: its value may be a password.
        if not sep:
            raise MissingInput(
                f"L'argomento {position} non è nella forma ID=VALORE (per esempio 2005=5027)"
            )
        if not (key.isascii() and key.isdigit()):
            raise MissingInput(
                f"Nell'argomento {position} prima di «=» non c'è il numero di un parametro "
                "(forma ID=VALORE, per esempio 2005=5027)"
            )
        pid = int(key)
        if pid == KEYWORD_ID:
            raise MissingInput("Il parametro 10 è la keyword del dispositivo: tlk non la scrive mai")
        if pid in values:
            raise MissingInput(f"Il parametro {pid} compare più di una volta")
        values[pid] = value
    return values


def _metadata_info(targets: dict[int, str], specs: dict[int, ParamSpec] | None) -> dict:
    return {
        "metadati": specs is not None,
        "senza_metadati": sorted(pid for pid in targets if not specs or pid not in specs),
    }


def _metadata_warnings(meta: dict) -> list[str]:
    if not meta["metadati"]:
        return [
            "Metadati del modello mancanti: ho controllato solo i caratteri dei valori, "
            "non tipi e limiti ('tlk importa-configurator' li aggiunge)."
        ]
    if meta["senza_metadati"]:
        return [
            "Parametri senza metadati, controllati solo nei caratteri: "
            + _ids_text(meta["senza_metadati"])
        ]
    return []


def _preview(
    session: DeviceSession,
    targets: dict[int, str],
    specs: dict[int, ParamSpec] | None,
    extra: dict,
    warnings: list[str],
    shown: set[int],
) -> Result:
    """What would change, without writing (no ``--conferma``)."""
    config = session.read_config()
    unknown = sorted(pid for pid in targets if pid not in config)
    if unknown:
        # The same refusal as write_config, so the preview never promises more.
        raise InvalidValue(
            f"Il dispositivo non ha i parametri {_ids_text(unknown)}: nessun parametro è stato scritto"
        )
    changes = mask_changes(diff(config, targets, italian_names(), specs), shown)
    lines = [f"{c.id} ({c.label}): {c.current} → {c.target}" for c in changes]
    if changes:
        lines.append("Anteprima: niente è stato scritto. Aggiungi --conferma per scrivere.")
    else:
        lines.append("Nessuna modifica: i valori sono già quelli richiesti.")
    return Result({"modifiche": changes, "scritto": False, **extra}, lines, warnings)


def _write(
    session: DeviceSession,
    targets: dict[int, str],
    specs: dict[int, ParamSpec] | None,
    extra: dict,
    warnings: list[str],
    shown: set[int],
) -> Result:
    try:
        report = session.write_config(targets, specs)
    except (WriteFailed, ReadbackMismatch) as exc:
        # The report goes into the error envelope: secrets masked there too.
        if exc.report is not None:
            exc.report = dataclasses.replace(
                exc.report,
                written=mask_values(exc.report.written, shown),
                uncertain=mask_values(exc.report.uncertain, shown),
            )
        raise
    lines = []
    if report.written:
        lines.append(f"Scritti, salvati e riletti uguali: {_ids_text(report.written)}")
    else:
        lines.append("Nessuna modifica: i valori sono già quelli richiesti.")
    if report.backup:
        lines.append(f"Backup della configurazione precedente: {report.backup}")
    warnings = list(warnings)
    if report.uncertain:
        warnings.append(
            "Parametri inviati senza conferma, potrebbero essere stati applicati: "
            + _ids_text(report.uncertain)
        )
    if report.error:
        # Returned, not raised: written and verified, but leaving config mode was not confirmed.
        warnings.append(report.error)
    data = to_json(report)
    data["written"] = to_json(mask_values(report.written, shown))
    data["uncertain"] = to_json(mask_values(report.uncertain, shown))
    return Result({**data, **extra}, lines, warnings)


def cmd_scrivi(args) -> Result:
    values = _parse_pairs(args.valori)
    with _device(args) as (_, session):
        info = session.info()
        specs = specs_for(info)
        targets = validated(values, specs)
        meta = _metadata_info(targets, specs)
        warnings = _metadata_warnings(meta)
        shown = set(values)  # every id was named on the command line
        if not args.conferma:
            return _preview(session, targets, specs, meta, warnings, shown)
        return _write(session, targets, specs, meta, warnings, shown)


def cmd_confronta(args) -> Result:
    path = Path(args.origine)
    if path.suffix.lower() == ".cfg":
        cfg = read_cfg(path)
        target = {pid: v for pid, v in cfg.params.items() if pid != KEYWORD_ID}
        model = cfg.header.get("HwVersion")
    else:
        profile = load_profile(path)
        target, model = dict(profile.parametri), profile.modello
    with _device(args) as (_, session):
        info = session.info()
        warnings = model_check(model, info) if model else []
        config = session.read_config()
        specs = specs_for(info)
    changes = mask_changes(diff(config, target, italian_names(), specs), set())
    same = len(target) - len(changes)
    lines = [f"{c.id} ({c.label}): dispositivo {c.current}, {path.name} {c.target}" for c in changes]
    lines.append(f"{len(changes)} diversi, {same} uguali.")
    return Result({"modifiche": changes, "uguali": same, "origine": path}, lines, warnings)


def cmd_applica(args) -> Result:
    profile = load_profile(Path(args.profilo))  # device and SIM ids are refused here
    with _device(args) as (_, session):
        info = session.info()
        warnings = model_check(profile.modello, info)
        specs = specs_for(info)
        targets = validated(profile.parametri, specs)
        meta = _metadata_info(targets, specs)
        warnings += _metadata_warnings(meta)
        if not args.conferma:
            return _preview(session, targets, specs, meta, warnings, set())
        return _write(session, targets, specs, meta, warnings, set())


def cmd_backup(args) -> Result:
    if args.file and Path(args.file).exists():
        raise MissingInput(f"Il file {args.file} esiste già: scegline un altro (tlk non sovrascrive)")
    with _device(args) as (_, session):
        info = session.info()
        config = session.read_config()
    path = Path(args.file) if args.file else backup_path(info, datetime.now())
    try:
        write_cfg(path, cfg_from_device(info, config))
    except OSError as exc:
        raise MissingInput(f"Impossibile scrivere {path}: {exc.strerror or exc}") from exc
    return Result(
        {"file": path, "parametri": len(config)},
        [f"Backup salvato in {path} ({len(config)} parametri)"],
    )


_DIFFERENT_DEVICE_HOW = (
    "Per ripristinarlo lo stesso aggiungi --imei-diverso: i parametri della SIM e "
    "del singolo dispositivo (APN, Bluetooth, numeri di telefono) non verranno scritti."
)


def cmd_ripristina(args) -> Result:
    path = Path(args.file)
    cfg = read_cfg(path)
    with _device(args) as (_, session):
        info = session.info()
        plan = plan_restore(path, cfg, info)  # another model is refused here
        if not plan.same_device and not args.imei_diverso:
            raise MissingInput(f"{plan.imei_reason} {_DIFFERENT_DEVICE_HOW}")
        config = session.read_config()
        specs = specs_for(info)
        # Only what differs: unchanged values are neither validated nor sent.
        pending, ignored = restore_pending(plan, config, specs)
        targets = validated(pending, specs)
        meta = _metadata_info(targets, specs)
        extra = {
            **meta,
            "imei_file": plan.file_imei,
            "stesso_dispositivo": plan.same_device,
            "esclusi": plan.excluded,
            "ignorati": ignored,
        }
        warnings = _metadata_warnings(meta)
        if plan.excluded:
            warnings.append(
                "Non scritti perché della SIM o del singolo dispositivo: " + _ids_text(plan.excluded)
            )
        if ignored:
            warnings.append("Nel file ma non nel dispositivo, ignorati: " + _ids_text(ignored))
        if not args.conferma:
            return _preview(session, targets, specs, extra, warnings, set())
        return _write(session, targets, specs, extra, warnings, set())


# --- subcommands: diagnosis and log -------------------------------------------


def cmd_diagnosi(args) -> Result:
    with _device(args) as (_, session):
        info = session.info()
        protected = _protected(session)
        stop = session.watch_log()  # the router turns the device log on
        try:
            time.sleep(args.secondi)
        except BaseException:
            stop()
            _log_off(session)  # also on Ctrl+C: never leave the log on
            raise
        stop()
        # The first request without subscribers turns the log off again; the
        # events stay in the session for the log-based status.
        outcome = finish_diagnosis(session, info, protected, not args.senza_configurazione)
    findings = outcome.findings
    marks = {"problema": "PROBLEMA", "attenzione": "ATTENZIONE", "ok": "OK"}
    lines = [f"[{marks[f.severity]}] {f.title}: {f.detail}" for f in findings]
    status, events, config, warnings = outcome.status, outcome.events, outcome.config, outcome.warnings
    data = {
        "risultati": findings,
        "stato": status,
        "eventi_letti": len(events),
        "configurazione_letta": bool(config),
        "protetto": protected,
    }
    return Result(data, lines, warnings)


def _event_message(event: LogEvent, raw: bool) -> str:
    return event.message if raw else safe_message(event.message)


def _event_json(event: LogEvent, raw: bool) -> dict:
    data = {
        "ora": event.time,
        "categoria": event.category,
        "messaggio": _event_message(event, raw),
        "suggerimento": event.hint,
    }
    if raw:
        data["grezzo"] = event.raw  # may hold credentials: only on request
    return data


def _event_text(event: LogEvent, raw: bool) -> str:
    text = f"[{event.time or '-'}] {event.category}: {_event_message(event, raw)}"
    if event.hint:
        text += f"\n    → {event.hint}"
    if raw:
        text += f"\n    {event.raw}"
    return text


def _categories(text: str | None) -> set[str] | None:
    if not text:
        return None
    wanted = {c.strip() for c in text.split(",") if c.strip()}
    unknown = sorted(wanted - set(CATEGORIES))
    if unknown:
        raise MissingInput(
            f"Categorie sconosciute: {', '.join(unknown)}. Quelle possibili: {', '.join(CATEGORIES)}"
        )
    return wanted or None


def _follow_log(
    owner: PortOwner,
    seconds: float | None,
    keep: Callable[[LogEvent], bool],
    on_event: Callable[[LogEvent], None],
) -> None:
    """Pass each log event to ``on_event`` for ``seconds`` (None: until Ctrl+C).

    Log callbacks run on the reader thread: they only queue the line, events
    are handled here on the main thread.
    """
    lines: queue.Queue[str] = queue.Queue()
    unsubscribe = owner.subscribe_log(lines.put)
    deadline = None if seconds is None else time.monotonic() + seconds

    def handle(line: str) -> None:
        event = parse_line(line)
        if keep(event):
            on_event(event)

    try:
        while deadline is None or time.monotonic() < deadline:
            wait = LOG_POLL if deadline is None else min(LOG_POLL, max(0.0, deadline - time.monotonic()))
            try:
                handle(lines.get(timeout=wait))
            except queue.Empty:
                if not owner.reader_alive:
                    raise ConnectionLost() from None
    finally:
        unsubscribe()
    while not lines.empty():  # what arrived before the unsubscribe
        handle(lines.get_nowait())


def _log_off(session: DeviceSession) -> None:
    """One request with no subscriber left: the router turns the device log off."""
    session.log_off()


def cmd_log(args, as_json: bool) -> Result | None:
    wanted = _categories(args.categorie)

    def keep(event: LogEvent) -> bool:
        return wanted is None or event.category in wanted

    if args.segui:

        def emit(event: LogEvent) -> None:
            if as_json:
                _print(json.dumps(_event_json(event, args.grezzo), ensure_ascii=False))
            else:
                _print(_event_text(event, args.grezzo))

        with _device(args) as (owner, session):
            try:
                _follow_log(owner, args.secondi, keep, emit)
            except KeyboardInterrupt:
                pass  # Ctrl+C is how following ends
            finally:
                _log_off(session)
        return None

    events: list[LogEvent] = []
    seconds = LOG_SECONDS if args.secondi is None else args.secondi
    with _device(args) as (owner, session):
        try:
            _follow_log(owner, seconds, keep, events.append)
        finally:
            _log_off(session)  # also on Ctrl+C
    lines = [_event_text(event, args.grezzo) for event in events] or ["Nessun evento nel log."]
    return Result(
        {"eventi": [_event_json(event, args.grezzo) for event in events], "secondi": seconds},
        lines,
    )


# --- subcommands: models ------------------------------------------------------


def cmd_modelli(args) -> Result:
    models = []
    folder = data_dir() / "modelli"
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                models.append(
                    ModelKey(hw=data["modello"], cfg_version=data["versione_cfg"], fm_type=data["fm_type"])
                )
            except (OSError, ValueError, KeyError, TypeError):
                continue  # a damaged file: load_table explains it when it is needed
    lines = [f"{m.fm_type} ({m.hw}), configurazione {m.cfg_version}" for m in models]
    return Result({"modelli": models}, lines or ["Nessun modello importato: usa 'tlk importa-configurator'."])


def cmd_importa_configurator(args) -> Result:
    keys = import_configurator(Path(args.file))
    lines = [f"Importato {k.fm_type} ({k.hw}), configurazione {k.cfg_version}" for k in keys]
    return Result({"modelli": keys}, lines or ["Nessun modello trovato nel Configurator."])


COMMANDS: dict[str, Callable[[argparse.Namespace], Result]] = {
    "rileva": cmd_rileva,
    "info": cmd_info,
    "stato": cmd_stato,
    "leggi": cmd_leggi,
    "scrivi": cmd_scrivi,
    "confronta": cmd_confronta,
    "applica": cmd_applica,
    "backup": cmd_backup,
    "ripristina": cmd_ripristina,
    "diagnosi": cmd_diagnosi,
    "modelli": cmd_modelli,
    "importa-configurator": cmd_importa_configurator,
}


# --- TUI ------------------------------------------------------------------------


def _load_tui():
    """The TUI module, or None while it does not exist yet."""
    try:
        from tlk.tui import app  # noqa: PLC0415 - lazy: headless never loads Textual
    except ModuleNotFoundError as exc:
        if exc.name and (exc.name == "tlk.tui" or exc.name.startswith("tlk.tui.")):
            return None
        raise
    return app


def _start_tui(args: argparse.Namespace) -> int:
    app = _load_tui()
    if app is None:
        raise MissingInput(NO_TUI_MESSAGE)
    return app.run(
        porta=args.porta, finto=args.finto, esperto=args.esperto, animazione=not args.senza_animazione
    )


# --- entry point ----------------------------------------------------------------


def _report(command: str, as_json: bool, result: Result) -> None:
    if as_json:
        data = to_json(result.dati)
        if isinstance(data, dict):
            data = {**data, "avvisi": list(result.avvisi)}
        _print(_envelope(command, data))
        return
    for line in result.testo:
        _print(line)
    for warning in result.avvisi:
        _print(f"Attenzione: {warning}")


def _report_error(command: str, as_json: bool, error: TlkError) -> None:
    if as_json:
        # A failed write carries its report: what was written, where the backup is.
        data = getattr(error, "report", None) or getattr(error, "dati", None)
        _print(_envelope(command, data, error))
    else:
        _print(f"Errore: {error.message}", err=True)


class _Interrupted(TlkError):
    code = "interrotto"
    exit_code = INTERRUPTED_EXIT
    default_message = "Interrotto dall'utente (Ctrl+C): la porta è stata chiusa"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv  # also for errors in the arguments themselves
    _prepare_streams(as_json)
    # Best effort, for the envelope of an argument error.
    command = next((arg for arg in argv if arg in COMMANDS or arg == "log"), "")
    try:
        args = build_parser().parse_args(argv)
        as_json = args.json
        command = args.comando or ""
        if not command:
            if as_json:
                # An agent must never be left waiting on an interactive screen.
                raise MissingInput(
                    "Manca il sottocomando: con --json indica cosa fare, per esempio 'tlk info --json' "
                    "(elenco con 'tlk --help')"
                )
            return _start_tui(args)
        if command == "log":
            result = cmd_log(args, as_json)
        else:
            result = COMMANDS[command](args)
        if result is not None:
            _report(command, as_json, result)
        return 0
    except TlkError as exc:
        _report_error(command, as_json, exc)
        return exc.exit_code
    except KeyboardInterrupt:
        # The context managers have already closed config mode and the port.
        _report_error(command, as_json, _Interrupted())
        return INTERRUPTED_EXIT
    except OSError as exc:
        _report_error(command, as_json, TlkError(f"Errore del sistema: {exc.strerror or exc}"))
        return TlkError.exit_code
    except Exception as exc:  # a bug: still one envelope, the details on stderr
        traceback.print_exc()
        error = TlkError(f"Errore interno di tlk ({type(exc).__name__}): {exc}")
        error.code = "errore_interno"
        _report_error(command, as_json, error)
        return TlkError.exit_code


def _prepare_streams(as_json: bool) -> None:
    """JSON is UTF-8 (RFC 8259); plain text never fails on a console that lacks a character."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if as_json and stream is sys.stdout:
                stream.reconfigure(encoding="utf-8")
            else:
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass  # not a TextIOWrapper (tests, embedding): leave it alone
