from dataclasses import replace

from tlk.diagnosis import STALE_RESPONSE_MINUTES, Finding, diagnose
from tlk.logparse import parse_line
from tlk.session import DeviceInfo
from tlk.status import DeviceStatus

INFO = DeviceInfo.from_raw({0: "55.02.03", 1: "7.0.47", 2: "GH52:1", 3: "350000000000001", 5: "WORKING"})
GOOD_CONFIG = {2001: "web.omnitel.it", 2004: "server.example.com", 2005: "5070", 102: "0", 107: "1"}
# 1796215387 = 2026-12-02 12:43:07 UTC
NOW = 1796215387
HEALTHY = DeviceStatus(source="fmbx", modem=1, sim=0, operator=22210, signal=3, gprs=1,
                       last_record=NOW - 30, last_server_response=NOW - 20)

PDP_3105 = (
    "[2026.12.02 10:18:22]-[NETWORK]\tERROR @ network.c(0):pdp activation failed! "
    "acc id: 52, error cause: 3105, evt_sending: enabled"
)
NTP_FAIL = "[2026.12.02 10:18:23]-[TSYNC]\tERROR @ time.c(0):NTP Failed! Result:-6 Retry:30s Fails:1"


def events(*lines):
    return [parse_line(line) for line in lines]


def run(status=HEALTHY, lines=(), config=GOOD_CONFIG, info=INFO):
    return diagnose(info, status, events(*lines), config)


def severities(findings):
    return [f.severity for f in findings]


def test_all_fine_gives_a_single_ok():
    findings = run()
    assert severities(findings) == ["ok"]
    assert isinstance(findings[0], Finding)


def test_rejected_pdp_names_the_apn_the_cause_and_the_vodafone_one():
    status = replace(HEALTHY, gprs=0)
    findings = run(status, [PDP_3105], {**GOOD_CONFIG, 2001: "mobile.vodafone.it"})
    problems = [f for f in findings if f.severity == "problema"]
    assert len(problems) == 1
    text = problems[0].title + problems[0].detail
    assert "mobile.vodafone.it" in text
    assert "3105" in text
    assert "web.omnitel.it" in text
    assert "ok" not in severities(findings)


def test_pdp_failure_is_forgotten_when_data_is_active_now():
    assert severities(run(HEALTHY, [PDP_3105])) == ["ok"]


def test_pdp_with_empty_apn_says_so():
    findings = run(replace(HEALTHY, gprs=0), [PDP_3105], {**GOOD_CONFIG, 2001: ""})
    problem = next(f for f in findings if f.severity == "problema")
    assert "APN" in problem.title + problem.detail and "vuoto" in problem.detail


def test_pdp_other_operator_does_not_suggest_vodafone():
    findings = run(replace(HEALTHY, gprs=0, operator=22201), [PDP_3105], {**GOOD_CONFIG, 2001: "internet.tim"})
    problem = next(f for f in findings if f.severity == "problema")
    assert "web.omnitel.it" not in problem.detail
    assert "internet.tim" in problem.detail


def test_findings_never_leak_raw_log_lines():
    line = PDP_3105 + " login: segreto pass: segretissima"
    findings = run(replace(HEALTHY, gprs=0), [line])
    assert all("segret" not in f.title + f.detail for f in findings)


def test_empty_server_is_a_problem():
    findings = run(config={**GOOD_CONFIG, 2004: ""})
    assert findings[0].severity == "problema"
    assert "nessun server configurato" in findings[0].title.lower()


def test_port_zero_is_a_problem():
    findings = run(config={**GOOD_CONFIG, 2005: "0"})
    assert findings[0].severity == "problema"
    assert "nessun server configurato" in findings[0].title.lower()


def test_config_not_read_does_not_claim_a_missing_server():
    assert severities(run(config={})) == ["ok"]


def test_sim_not_ready():
    info = DeviceInfo.from_raw({**INFO.raw, 5: "ABSENT"})
    findings = run(info=info)
    assert findings[0].severity == "problema"
    assert "SIM" in findings[0].title


def test_sim_state_unknown_is_not_a_problem():
    info = DeviceInfo.from_raw({k: v for k, v in INFO.raw.items() if k != 5})
    assert severities(run(info=info)) == ["ok"]


def test_not_registered_on_the_network():
    findings = run(replace(HEALTHY, operator=0, gprs=0))
    assert findings[0].severity == "problema"
    assert "rete" in findings[0].title.lower()


def test_unknown_operator_is_not_a_claim():
    assert severities(run(replace(HEALTHY, operator=None))) == ["ok"]


def test_gprs_active_but_server_silent_for_too_long():
    stale = NOW - (STALE_RESPONSE_MINUTES + 5) * 60
    findings = run(replace(HEALTHY, last_server_response=stale))
    assert severities(findings) == ["attenzione"]
    assert "server" in findings[0].title.lower()


def test_server_response_within_the_window_is_fine():
    recent = NOW - (STALE_RESPONSE_MINUTES - 1) * 60
    assert severities(run(replace(HEALTHY, last_server_response=recent))) == ["ok"]


def test_unknown_response_time_is_not_a_claim():
    assert severities(run(replace(HEALTHY, last_server_response=None))) == ["ok"]


def test_stale_response_is_measured_against_the_newest_event():
    # Log source: the response is the last ACK; events keep going for 30 minutes after.
    status = DeviceStatus(source="log", gprs=1, last_server_response=1796205600)  # 10:00:00 UTC
    line = "[2026.12.02 10:30:00]-[REC.SEND.1]\tHave enough records to send!"
    assert severities(run(status, [line])) == ["attenzione"]
    line = "[2026.12.02 10:05:00]-[REC.SEND.1]\tHave enough records to send!"
    assert severities(run(status, [line])) == ["ok"]


def test_gprs_down_does_not_claim_server_silence():
    assert "attenzione" not in severities(run(replace(HEALTHY, gprs=0, last_server_response=None)))


STILL = "[2026.12.02 10:18:38]-[REC.SEND.1]\tMode: 0/Home on Stop. Period: 30. Starting periodic data sending"
MOVING = "[2026.12.02 10:19:38]-[REC.SEND.1]\tMode: 1/Home on Moving. Time for next periodic data sending: 70 / 120"


def test_sleep_enabled_and_still_warns_about_hourly_records():
    findings = run(lines=[STILL], config={**GOOD_CONFIG, 102: "3"})
    assert severities(findings) == ["attenzione"]
    assert "ora" in findings[0].detail


def test_sleep_enabled_but_moving_is_fine():
    assert severities(run(lines=[STILL, MOVING], config={**GOOD_CONFIG, 102: "3"})) == ["ok"]


def test_sleep_disabled_and_still_is_fine():
    assert severities(run(lines=[STILL])) == ["ok"]


def test_after_time_sync_with_ntp_failures_warns():
    findings = run(replace(HEALTHY, gprs=0), [NTP_FAIL], {**GOOD_CONFIG, 107: "2"})
    assert severities(findings) == ["attenzione"]
    assert "orario" in findings[0].detail


def test_after_time_sync_with_ntp_failures_but_data_up_now_is_fine():
    assert severities(run(HEALTHY, [NTP_FAIL], {**GOOD_CONFIG, 107: "2"})) == ["ok"]


def test_after_time_sync_without_ntp_failures_is_fine():
    assert severities(run(config={**GOOD_CONFIG, 107: "2"})) == ["ok"]


def test_after_position_fix_without_fix_warns():
    findings = run(replace(HEALTHY, gnss_fix=0), config={**GOOD_CONFIG, 107: "0"})
    assert severities(findings) == ["attenzione"]
    assert "GPS" in findings[0].detail


def test_after_position_fix_with_fix_or_unknown_fix_is_fine():
    assert severities(run(replace(HEALTHY, gnss_fix=1), config={**GOOD_CONFIG, 107: "0"})) == ["ok"]
    assert severities(run(replace(HEALTHY, gnss_fix=None), config={**GOOD_CONFIG, 107: "0"})) == ["ok"]


def test_always_mode_never_warns_even_with_ntp_failures_and_no_fix():
    status = replace(HEALTHY, gprs=0, gnss_fix=0)
    assert severities(run(status, [NTP_FAIL], {**GOOD_CONFIG, 107: "1"})) == ["ok"]


def test_ntp_failures_with_a_mode_that_does_not_wait_for_time_are_fine():
    assert severities(run(replace(HEALTHY, gprs=0), [NTP_FAIL], {**GOOD_CONFIG, 107: "0"})) == ["ok"]


def test_missing_keys_in_a_non_empty_config_are_unknown():
    config = {13050: "40"}
    assert severities(run(config=config)) == ["ok"]


def test_pdp_with_apn_not_read_reports_the_rejection_without_an_apn_claim():
    findings = run(replace(HEALTHY, gprs=0), [PDP_3105], {13050: "40"})
    problem = next(f for f in findings if f.severity == "problema")
    assert "3105" in problem.detail and "vuoto" not in problem.detail
    findings = run(replace(HEALTHY, gprs=0), [PDP_3105], {})
    problem = next(f for f in findings if f.severity == "problema")
    assert "vuoto" not in problem.detail


def test_pdp_with_unknown_gprs_is_at_most_a_warning():
    findings = run(replace(HEALTHY, gprs=None), [PDP_3105], {**GOOD_CONFIG, 2001: "mobile.vodafone.it"})
    assert "problema" not in severities(findings)
    warning = next(f for f in findings if f.severity == "attenzione")
    assert "passato" in warning.detail


def test_pdp_does_not_suggest_the_apn_already_set():
    findings = run(replace(HEALTHY, gprs=0), [PDP_3105])
    problem = next(f for f in findings if f.severity == "problema")
    assert "già" in problem.detail
    assert "prova" not in problem.detail


def test_pdp_vodafone_suggestion_does_not_assert_the_network_generation():
    findings = run(replace(HEALTHY, gprs=0), [PDP_3105], {**GOOD_CONFIG, 2001: "mobile.vodafone.it"})
    detail = next(f for f in findings if f.severity == "problema").detail
    assert "Per la rete 2G Vodafone" in detail and "in 2G" not in detail


def test_registration_needs_a_known_working_modem():
    assert severities(run(replace(HEALTHY, operator=0, modem=None))) == ["ok"]
    assert severities(run(replace(HEALTHY, operator=0, modem=0))) == ["ok"]


def test_unusual_sim_state_is_a_warning_not_a_problem():
    info = DeviceInfo.from_raw({**INFO.raw, 5: "PIN_REQUIRED"})
    findings = run(info=info)
    assert severities(findings) == ["attenzione"]


def test_ok_says_what_it_could_not_check():
    status = DeviceStatus(source="log")
    info = DeviceInfo.from_raw({})
    findings = run(status, config={}, info=info)
    assert severities(findings) == ["ok"]
    assert "Tutto a posto" not in findings[0].title
    for what in ("SIM", "rete", "connessione dati", "configurazione"):
        assert what in findings[0].detail


def test_ok_is_plain_when_everything_was_checked():
    assert run()[0].title == "Tutto a posto"


def test_problems_come_before_warnings():
    findings = run(
        replace(HEALTHY, last_server_response=NOW - 3600, gprs=1),
        [STILL],
        {**GOOD_CONFIG, 2004: "", 102: "3"},
    )
    assert severities(findings) == ["problema", "attenzione", "attenzione"]
