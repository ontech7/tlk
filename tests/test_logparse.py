import random
from pathlib import Path

import pytest

from tlk.fake import FakeDevice
from tlk.logparse import HINTS, LogEvent, _epoch_seconds, parse_line, status_from_events
from tlk.router import PortOwner
from tlk.session import DeviceSession

FIXTURES = Path(__file__).parent / "fixtures"
LOG_LINES = (FIXTURES / "log_esempio.txt").read_text(encoding="utf-8").splitlines()


def events() -> list[LogEvent]:
    return [parse_line(line) for line in LOG_LINES]


def find(fragment: str) -> LogEvent:
    return next(e for e in events() if fragment in e.raw)


# --- single lines ---------------------------------------------------------------


def test_pdp_activation_failed_3105_is_an_error_about_the_apn():
    event = find("pdp activation failed")
    assert event.category == "errore"
    assert "APN" in event.message
    assert event.time == "2026.12.02 10:18:22"
    assert "web.omnitel.it" in event.hint
    assert "mobile.vodafone.it" in event.hint  # the one that is refused


def test_other_pdp_failure_causes_still_get_an_apn_hint_without_the_vodafone_one():
    line = "[2026.12.02 10:18:22]-[NETWORK]\tERROR @ network.c(0):pdp activation failed! acc id: 52, error cause: 3001, evt_sending: enabled"
    event = parse_line(line)
    assert event.category == "errore"
    assert event.hint and "APN" in event.hint
    assert "omnitel" not in event.hint


def test_record_ack():
    event = find("Record ACK received")
    assert event.category == "record"
    assert "inviati 2" in event.message
    assert event.hint is None


def test_ntp_failure_hint_is_about_the_time():
    event = find("NTP Failed")
    assert event.category == "rete"
    assert "orario" in event.hint
    assert "sincronizzat" in event.hint


def test_max_error_count_means_modem_restart():
    event = find("Max err cnt reached")
    assert event.category == "modem"
    assert "riavvio del modem" in event.message
    assert "10" in event.hint


def test_sleep_disabled_by_configuration():
    event = find("not allowed")
    assert event.category == "sonno"
    assert "configurazione" in event.message
    assert "batteria" in event.hint


def test_debug_console_unknown_command_is_harmless():
    event = find("Command not found")
    assert event.category == "comando"
    assert "normale" in event.hint


def test_server_command_is_a_command():
    event = parse_line(
        "[2026.12.02 10:40:00]-[SMS.CMD]\tsetparam received from server: 2004:5070"
    )
    assert event.category == "comando"


def test_gprs_closed_and_record_saved():
    assert find("gprs is closed").category == "rete"
    assert find("Periodic low priority record saved").category == "record"


def test_at_traffic_goes_to_modem():
    for fragment in ("<<AT+COPS?", ">>[126] +COPS", "[AT.RSP]", "<<AT+CFUN=0"):
        assert find(fragment).category == "modem", fragment
    creg = find("+CREG: 2,1")
    assert creg.category == "modem"
    assert "registrato" in creg.message.lower()


def test_pdp_credentials_never_appear_in_the_message_but_raw_is_intact():
    line = "[2026.12.02 10:18:22]-[NETWORK]\tattempting to activate pdp with account id: 52, login: u, pass: s3cret"
    event = parse_line(line)
    assert "s3cret" not in event.message
    assert event.raw == line


def test_unknown_line_is_other_with_the_original_text():
    line = "[2026.12.02 10:18:24]-[AXL.CLBR]\tWaiting... (Fix:0 Ign:1)"
    event = parse_line(line)
    assert event.category == "altro"
    assert "Waiting... (Fix:0 Ign:1)" in event.message
    assert event.hint is None
    assert event.raw == line


def test_text_without_a_log_prefix_is_other_and_kept():
    for line in ("Log Enabled for UART[2]", "DUMP DATA START:", "00 00 00 02 "):
        event = parse_line(line)
        assert event.category == "altro"
        assert event.raw == line
        assert event.time == ""


def test_record_dump_continuation_lines_have_no_hints():
    dump = [e for e in events() if e.raw.startswith("\t")]
    assert len(dump) >= 4
    assert all(e.category == "record" and e.hint is None for e in dump)


def test_raw_is_intact_for_every_sample_line():
    assert [e.raw for e in events()] == LOG_LINES


def test_every_event_has_a_valid_category():
    allowed = {"rete", "record", "modem", "gps", "comando", "sonno", "errore", "altro"}
    assert {e.category for e in events()} <= allowed


def test_hints_is_a_list_of_pattern_and_text():
    assert HINTS
    for pattern, hint in HINTS:
        assert hasattr(pattern, "search") and isinstance(hint, str) and hint


# --- robustness -----------------------------------------------------------------


def test_parse_line_never_raises():
    rng = random.Random(7)
    samples = [
        "",
        "\t",
        "[",
        "[]-[]",
        "[2026.12.02 10:18:22]-[",
        "[2026.12.02 10:18:22]-[NETWORK]",
        "[2026.12.02 10:18:22]-[NETWORK]\tpdp activation failed! error cause: ",
        "[2026.12.02 10:18:22]-[NETWORK]\tMax err cnt reached x/y",
        "+CREG: \"",
        "[2026.12.02 10:18:22]-[ATCMD]\t>>[1] +CREG: ",
        "\x00\xff�" * 50,
    ]
    for _ in range(300):
        samples.append("".join(chr(rng.randrange(0, 0x250)) for _ in range(rng.randrange(0, 80))))
        samples.append(bytes(rng.randrange(256) for _ in range(rng.randrange(0, 60))).decode("latin-1"))
    for line in samples:
        event = parse_line(line)
        assert event.raw == line
    status_from_events([parse_line(line) for line in samples])


# --- status ---------------------------------------------------------------------


def test_status_from_the_sample_has_gprs_active_after_the_last_ack():
    status = status_from_events(events())
    assert status.source == "log"
    assert status.gprs == 1
    assert status.operator == 22210
    assert status.modem == 1  # back to state 1 after the restart
    assert status.gnss_fix == 0
    # the ACK line is stamped 10:31:47 (UTC), in epoch seconds
    assert status.last_server_response == 1796207507


def test_status_leaves_unknown_what_the_log_cannot_state_clearly():
    status = status_from_events(events())
    for name in ("sim", "signal", "records_sent", "last_record"):
        assert getattr(status, name) is None, name
    for name in ("battery_pct", "voltage_mv", "satellites"):
        assert getattr(status, name) is None, name


def test_log_time_matches_the_record_timestamp_of_the_same_line():
    # The dump says "Timestamp: 1796207503000" at 10:31:43: the log time is UTC.
    # (the dump field is in milliseconds, the status ids 542/543 in seconds)
    assert _epoch_seconds("2026.12.02 10:31:43") == 1796207503000 // 1000
    assert _epoch_seconds("not a time") is None


def test_status_before_the_first_send_has_gprs_not_active():
    cut = next(i for i, line in enumerate(LOG_LINES) if "data send to socket" in line)
    status = status_from_events([parse_line(line) for line in LOG_LINES[:cut]])
    assert status.gprs == 0  # the last evidence is the failed attempts
    assert status.modem == 1
    assert status.last_server_response is None


def test_modem_is_not_working_during_a_restart():
    cut = next(i for i, line in enumerate(LOG_LINES) if "Modem restart handler" in line)
    status = status_from_events([parse_line(line) for line in LOG_LINES[: cut + 1]])
    assert status.modem == 0


def test_log_and_fmbx_status_have_the_same_python_types():
    from tlk.status import DeviceStatus

    from_log = status_from_events(events())
    from_fmbx = DeviceStatus.from_values(
        {512: 1, 514: 22210, 516: 1, 543: 1796207507, 256: 1}
    )
    fields = ("modem", "operator", "gprs", "last_server_response", "gnss_fix")
    for name in fields:
        assert type(getattr(from_log, name)) is type(getattr(from_fmbx, name)), name
    assert from_log.operator == from_fmbx.operator == 22210
    # Same moment (10:31:47 UTC): the two sources agree to the second. A unit
    # mismatch (seconds vs milliseconds) would be off by a factor 1000.
    assert from_log.last_server_response == from_fmbx.last_server_response
    assert len(str(from_log.last_server_response)) == 10
    # A real capture gave 1796215387 (10 digits): same order of magnitude.
    assert abs(from_log.last_server_response - 1796215387) < 24 * 3600
    assert bool(from_log.gprs) is bool(from_fmbx.gprs) is True
    assert not status_from_events([parse_line(LOG_LINES[1])]).gprs  # inactive is falsy


def test_status_without_events_is_all_unknown():
    status = status_from_events([])
    assert status.source == "log"
    assert status.gprs is None and status.modem is None and status.operator is None


# --- session --------------------------------------------------------------------


def test_session_status_is_unknown_without_log_events():
    session = DeviceSession(PortOwner(FakeDevice(FIXTURES)))  # not started: no I/O
    status = session._status_from_log()
    assert status.source == "log" and status.gprs is None


def test_session_buffer_is_bounded_and_feeds_the_status():
    session = DeviceSession(PortOwner(FakeDevice(FIXTURES)))
    for line in LOG_LINES:
        session._on_log_line(line)
    assert session._status_from_log().gprs == 1
    for _ in range(1000):
        session._on_log_line("[2026.12.02 11:00:00]-[X]\tfiller")
    assert len(session.log_events()) == 500
    assert session._status_from_log().gprs is None  # old events fell out


def test_watch_log_subscribes_and_unsubscribes():
    from tlk.session import DeviceSession as S

    owner = PortOwner(FakeDevice(FIXTURES))
    session = S(owner)
    assert owner._subscribers == ()  # nothing asked for the log: not subscribed
    stop = session.watch_log()
    stop2 = session.watch_log()  # idempotent
    assert len(owner._subscribers) == 1
    stop()
    stop2()
    assert owner._subscribers == ()


@pytest.mark.parametrize(
    "message, secret",
    [
        ("attempting to activate pdp with account id: 52, login: utente, pass: due parole", "parole"),
        ("login: mario rossi, pass: x", "rossi"),
        ("user=a b c; pwd=segreto con spazi", "spazi"),
        ("password: segreto con spazi", "spazi"),
    ],
)
def test_safe_message_masks_the_whole_credential_value(message, secret):
    from tlk.redact import safe_message

    masked = safe_message(message)
    assert secret not in masked and "…" in masked


def test_safe_message_keeps_the_other_fields():
    from tlk.redact import safe_message

    masked = safe_message("account id: 52, login: utente, pass: due parole, apn: web.omnitel.it")
    assert masked == "account id: 52, login: …, pass: …, apn: web.omnitel.it"
