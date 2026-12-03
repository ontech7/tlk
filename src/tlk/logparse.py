"""Device log lines turned into Italian events with hints.

The device log has lines ``[YYYY.MM.DD hh:mm:ss]-[TAG]<TAB>text`` and
continuation lines that start with a tab (record dumps). ``parse_line`` is
stateless and never raises; ``status_from_events`` rebuilds the last known
device state from a list of events.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from tlk.status import DeviceStatus

Category = Literal["rete", "record", "modem", "gps", "comando", "sonno", "errore", "altro"]


@dataclass(frozen=True)
class LogEvent:
    time: str  # "YYYY.MM.DD hh:mm:ss", or "" when the line has none
    category: Category
    message: str  # plain Italian for a non-expert (or the original text)
    hint: str | None
    raw: str  # the line exactly as received


_LINE = re.compile(r"^\[(\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2})\]-\[([^\]]*)\]\t?(.*)$", re.DOTALL)
# "ERROR @ file.c(123):" / "WARNING @ 359:" prefix of the device's own log.
_LEVEL_PREFIX = re.compile(r"^(ERROR|WARNING) @ [^:]*:\s*")

# Hints: first match wins. Texts are what to tell a person standing at the device.
HINTS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"pdp activation failed.*error cause: 3105"),
        "La rete rifiuta la connessione dati con questo APN. Con Vodafone in 2G usa "
        "web.omnitel.it (mobile.vodafone.it viene rifiutato).",
    ),
    (
        re.compile(r"pdp activation failed"),
        "La rete non ha attivato la connessione dati: controlla l'APN e che la SIM "
        "abbia il traffico dati attivo.",
    ),
    (
        re.compile(r"NTP Failed"),
        "L'orario non è ancora sincronizzato: succede finché non c'è una connessione dati.",
    ),
    (
        re.compile(r"Max err cnt reached"),
        "Dopo 10 tentativi falliti il modem si riavvia da solo: di solito la causa "
        "è la connessione dati (APN, SIM o copertura).",
    ),
    (
        re.compile(r"Sleep:\d+, not allowed! Reason:Disabled by CFG"),
        "Il dispositivo non va mai in sospensione perché la configurazione lo vieta: "
        "la batteria si scarica più in fretta.",
    ),
    (
        re.compile(r"Command not found! From:2"),
        "La console di debug non conosce quel comando: è normale e innocuo.",
    ),
]

# Registration state of the modem (3GPP 27.007 +CREG <stat>).
_REGISTRATION = {
    0: "non registrato",
    1: "registrato alla rete di casa",
    2: "non registrato, cerca un operatore",
    3: "registrazione rifiutata",
    4: "stato sconosciuto",
    5: "registrato in roaming",
}


def _registration_text(stat: int) -> str:
    return _REGISTRATION.get(stat, f"stato {stat}")


def _creg_status(text: str) -> int | None:
    match = re.search(r"\+CREG:\s*([^\r\n]*)", text)
    if not match:
        return None
    fields = [f.strip() for f in match.group(1).split(",")]
    try:
        # "+CREG: <n>,<stat>,..." answers a query; "+CREG: <stat>,<lac>,..." is
        # unsolicited, told apart by the quoted area code in the second field.
        if len(fields) >= 2 and not fields[1].startswith('"'):
            return int(fields[1])
        return int(fields[0])
    except ValueError:
        return None


def _at_status(text: str) -> int | None:
    match = re.match(r"Status:\s*(\d+)\s*/", text)
    return int(match.group(1)) if match else None


def _hint(text: str) -> str | None:
    for pattern, hint in HINTS:
        if pattern.search(text):
            return hint
    return None


# Specific rules, tried in order on the text of a bracketed line:
# (pattern, category, message builder). Everything else falls to the tag mapping.
def _rules() -> list[tuple[re.Pattern, Category, Callable[[re.Match, str], str]]]:
    def r(pattern: str) -> re.Pattern:
        return re.compile(pattern)

    return [
        (
            r(r"pdp activation failed.*error cause: (\d+)"),
            "errore",
            lambda m, t: f"La rete ha rifiutato la connessione dati (APN), causa {m.group(1)}",
        ),
        (
            r(r"attempting to activate pdp"),
            "rete",
            lambda m, t: "Provo ad attivare la connessione dati",
        ),
        (
            r(r"attempting to create pdp params"),
            "rete",
            lambda m, t: "Preparo i parametri della connessione dati (APN)",
        ),
        (
            r(r"NTP Failed"),
            "rete",
            lambda m, t: "Sincronizzazione dell'orario (NTP) non riuscita",
        ),
        (
            r(r"Max err cnt reached (\d+)/(\d+)"),
            "modem",
            lambda m, t: (
                f"Troppi tentativi falliti ({m.group(1)} su {m.group(2)}): "
                "riavvio del modem"
            ),
        ),
        (
            r(r"Modem restart handler begin"),
            "modem",
            lambda m, t: "Riavvio del modem in corso",
        ),
        (
            r(r"Changing Modem State from:(\d+) to:(\d+)"),
            "modem",
            lambda m, t: f"Stato del modem cambiato da {m.group(1)} a {m.group(2)}",
        ),
        (
            r(r"Sleep:\d+, not allowed! Reason:Disabled by CFG"),
            "sonno",
            lambda m, t: "Sospensione non consentita: è disattivata dalla configurazione",
        ),
        (
            r(r"Sleep:\d+, not allowed! Reason:(.*)"),
            "sonno",
            lambda m, t: f"Sospensione non consentita: {m.group(1).strip()}",
        ),
        (
            r(r"Command not found! From:(\d+)"),
            "comando",
            lambda m, t: "Comando non riconosciuto dalla console di debug",
        ),
        (
            r(r"(?i)(setparam|command).{0,40}(from server|received)"
              r"|(from server|received).{0,40}(setparam|command)"),
            "comando",
            lambda m, t: f"Comando ricevuto dal server: {t}",
        ),
        (
            r(r"Record ACK received: (\d+), expected (\d+)"),
            "record",
            lambda m, t: (
                f"Il server ha confermato i record: inviati {m.group(1)} "
                f"(attesi {m.group(2)})"
            ),
        ),
        (
            r(r"Periodic low priority record saved"),
            "record",
            lambda m, t: "Record periodico salvato in memoria",
        ),
        (
            r(r"gprs is closed, try to open"),
            "rete",
            lambda m, t: "La connessione dati è chiusa: provo ad aprirla",
        ),
        (
            r(r"data send to socket: .*successfull"),
            "rete",
            lambda m, t: "Dati inviati al server",
        ),
        (
            r(r"\+COPS:\s*\d+,\d+,\"(\d+)\""),
            "modem",
            lambda m, t: f"Operatore di rete: {m.group(1)}",
        ),
        (
            r(r"^>>\[\d+\] OK$"),
            "modem",
            lambda m, t: "Il modem ha risposto: OK",
        ),
        (
            r(r"\+CREG:"),
            "modem",
            lambda m, t: _creg_message(t),
        ),
        (
            r(r"^Status: (\d+) /"),
            "modem",
            lambda m, t: f"Registrazione alla rete: {_registration_text(int(m.group(1)))}",
        ),
        (
            r(r"^<<(AT.*)$"),
            "modem",
            lambda m, t: f"Comando al modem: {m.group(1).strip()}",
        ),
        (
            r(r"^>>\[\d+\] (.*)$"),
            "modem",
            lambda m, t: f"Risposta del modem: {m.group(1).strip()}",
        ),
    ]


def _creg_message(text: str) -> str:
    stat = _creg_status(text)
    if stat is None:
        return f"Risposta del modem: {text}"
    return f"Registrazione alla rete: {_registration_text(stat)}"


_RULES = _rules()

# Tag fallback when no rule matched (first prefix that matches).
_TAGS: list[tuple[tuple[str, ...], Category]] = [
    (("NETWORK", "GPRS", "TSYNC", "SOCKET"), "rete"),
    (("REC", "CODEC"), "record"),
    (("ATCMD", "AT.", "MODEM"), "modem"),
    (("GPS", "GNSS", "PWR.SAVE"), "gps"),
    (("CMD", "SMS"), "comando"),
    (("SLEEP",), "sonno"),
]


def _tag_category(tag: str) -> Category | None:
    upper = tag.upper()
    for prefixes, category in _TAGS:
        if upper.startswith(prefixes):
            return category
    return None


def parse_line(line: str) -> LogEvent:
    """One log line as an event. Never raises, whatever the input."""
    try:
        return _parse(line)
    except Exception:  # pragma: no cover - defensive: the log must never break a caller
        return LogEvent("", "altro", str(line), None, str(line))


def _parse(line: str) -> LogEvent:
    if line.startswith("\t"):
        # Inside a multi-line record dump: nothing to explain.
        return LogEvent("", "record", line.strip(), None, line)
    match = _LINE.match(line)
    if not match:
        return LogEvent("", "altro", line.strip(), None, line)
    time, tag, text = match.group(1), match.group(2), match.group(3)
    text = text.strip()
    hint = _hint(text)
    for pattern, category, build in _RULES:
        found = pattern.search(text)
        if found:
            return LogEvent(time, category, build(found, text), hint, line)
    stripped = _LEVEL_PREFIX.sub("", text)
    level = _LEVEL_PREFIX.match(text)
    if level and level.group(1) == "ERROR":
        return LogEvent(time, "errore", f"Errore del dispositivo: {stripped}", hint, line)
    category = _tag_category(tag) or "altro"
    message = f"Avviso: {stripped}" if level else stripped
    return LogEvent(time, category, message, hint, line)


# --- status from events -----------------------------------------------------------

_GPRS_UP = re.compile(r"data send to socket: .*successfull|Record ACK received")
_GPRS_DOWN = re.compile(
    r"pdp activation failed|gprs is closed|Max err cnt reached|Disconnect from network"
)
_COPS = re.compile(r"\+COPS:\s*\d+,\d+,\"(\d+)\"")
_MODEM_STATE = re.compile(r"Changing Modem State from:\d+ to:(\d+)")
_FIX = re.compile(r"GPS Fix\s*:\s*(\d+)|\(Fix:(\d+)")


def epoch_seconds(stamp: str) -> int | None:
    """Log time as epoch seconds (UTC), the way FMBX gives ids 542 and 543.

    The device log is in UTC: in the 02/12/2026 capture the line stamped
    ``10:31:43`` carries the record ``Timestamp: 1796207503000`` (that field is
    in milliseconds), which is 10:31:43 UTC. Naive stamps are therefore read as UTC.
    """
    try:
        parsed = datetime.strptime(stamp, "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None
    return int(parsed.replace(tzinfo=timezone.utc).timestamp())


_epoch_seconds = epoch_seconds  # old name, kept for the tests


def _body(raw: str) -> str:
    match = _LINE.match(raw)
    return match.group(3).strip() if match else raw.strip()


def status_from_events(events: list[LogEvent]) -> DeviceStatus:
    """Last known state from log events, oldest first (``source="log"``).

    Values use the same types and units as the FMBX status (see
    ``tlk.status``). Each field keeps the most recent evidence; a field the
    log does not state clearly stays ``None``. Never filled from the log:
    ``sim``, ``signal`` (scales not verified), ``records_sent`` (the log has
    no device counter), ``last_record`` (the log tells when a record was
    saved, not when the last one was sent), battery, voltage, satellites.
    """
    fields: dict[str, int] = {}
    for event in events:
        text = _body(event.raw)

        if _GPRS_DOWN.search(text):
            fields["gprs"] = 0
        elif _GPRS_UP.search(text):
            fields["gprs"] = 1

        if "Record ACK received" in text:
            stamp = epoch_seconds(event.time)
            if stamp is not None:
                fields["last_server_response"] = stamp

        if "Modem restart handler begin" in text:
            fields["modem"] = 0
        state = _MODEM_STATE.search(text)
        if state:
            # 1 is the working state (it follows every restart in the capture).
            fields["modem"] = 1 if state.group(1) == "1" else 0

        cops = _COPS.search(text)
        if cops:
            fields["operator"] = int(cops.group(1))

        fix = _FIX.search(text)
        if fix:
            fields["gnss_fix"] = int(fix.group(1) or fix.group(2))
    return DeviceStatus(source="log", **fields)
