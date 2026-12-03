import re
from pathlib import Path

import pytest

from tlk import commands
from tlk.errors import ForbiddenCommand, InvalidValue, ProtocolError
from tlk.textproto import (
    DEVICE_INFO_KEYS,
    SecStatus,
    chunk_setparam,
    parse_getcfg,
    parse_info,
    parse_save_result,
    parse_secstatus,
    parse_setparam_result,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_parse_info():
    i = parse_info(fixture("cfg_info.bin"))
    assert i[0] == "55.02.03" and i[2] == "GH52:1" and i[3] == "350000000000001" and i[1] == "7.0.47"


def test_parse_info_keeps_colons_in_value():
    i = parse_info(fixture("cfg_info.bin"))
    assert i[14] == "GH52_MOD2_A0:B1:C1:D0:E0:F0:G14:H2:I0:J1:K0:L0"
    assert i[5] == "WORKING" and i[6] == "ABSENT"
    assert sorted(i) == list(range(16))


def test_parse_info_ignores_log_lines():
    raw = b"Log Disabled for UART[2]\rcfg_info:0:55.02.03\rsome log text 12:3\rcfg_info:5:WORKING\r\r"
    assert parse_info(raw) == {0: "55.02.03", 5: "WORKING"}


def test_parse_info_without_values_is_protocol_error():
    with pytest.raises(ProtocolError):
        parse_info(b"Log Disabled for UART[2]\r")


def test_device_info_keys():
    assert set(DEVICE_INFO_KEYS) == {0, 1, 2, 3, 5, 6, 11, 13}
    assert all(isinstance(v, str) and v for v in DEVICE_INFO_KEYS.values())


def test_parse_secstatus():
    s = parse_secstatus(fixture("secstatus.bin"))
    assert s.ok and not s.protected and s.retries == 5
    assert s == SecStatus(ok=True, protected=False, authorized=False, locked=False, retries=5)


def test_parse_secstatus_protected_locked():
    s = parse_secstatus(b"<SECSTAT>1,1,0,1,0\r")
    assert s.ok and s.protected and not s.authorized and s.locked and s.retries == 0


def test_parse_secstatus_garbage():
    with pytest.raises(ProtocolError):
        parse_secstatus(b"nothing useful\r")


def test_parse_getcfg_count():
    c = parse_getcfg(fixture("getcfg.bin"))
    assert len(c) == 6173 and c[2005] == "5070"


def test_parse_getcfg_values():
    c = parse_getcfg(fixture("getcfg.bin"))
    assert c[138] == "2" and c[2004] == "server.example.com"
    assert c[2001] == "X" and c[2002] == "X" and c[4127] == "X"
    assert all(isinstance(k, int) and isinstance(v, str) for k, v in c.items())


def test_parse_getcfg_bad_count():
    with pytest.raises(ProtocolError):
        parse_getcfg(fixture("getcfg.bin").replace(b"<GET_PARAMS_END>:6173", b"<GET_PARAMS_END>:6172"))


def test_parse_getcfg_missing_markers():
    with pytest.raises(ProtocolError):
        parse_getcfg(b"<GET_PARAMS_START>\r1:2\r")
    with pytest.raises(ProtocolError):
        parse_getcfg(b"1:2\r<GET_PARAMS_END>:1\r")


def test_parse_getcfg_with_log_lines_mixed_in():
    raw = (
        b"Log Enabled for UART[2]\r<GET_PARAMS_START>\r1:a\r"
        b"[12:00:01] GSM: signal 4\r2:b:c\r\r3:\r<GET_PARAMS_END>:3\r\x17\x1c\x14\x00\r"
    )
    assert parse_getcfg(raw) == {1: "a", 2: "b:c", 3: ""}


def test_parse_getcfg_duplicate_id_counts_lines():
    raw = b"<GET_PARAMS_START>\r1:a\r1:b\r<GET_PARAMS_END>:2\r"
    assert parse_getcfg(raw) == {1: "b"}


def test_chunk_under_1024():
    chunks = chunk_setparam({i: "x" * 20 for i in range(20000, 20200)})
    assert all(len(c) < 1024 for c in chunks) and sum(c.count(b";") + 1 for c in chunks) == 200


def test_chunk_every_chunk_is_allowed_and_complete():
    values = {i: f"v{i}" for i in range(1000, 1500)}
    chunks = chunk_setparam(values)
    assert len(chunks) > 1
    seen = {}
    for c in chunks:
        commands.assert_allowed(c)
        assert c.startswith(b":cfg_setparam:") and c.endswith(b"\r") and not c.endswith(b";\r")
        for pair in c[len(b":cfg_setparam:"):-1].decode().split(";"):
            k, v = pair.split(":", 1)
            seen[int(k)] = v
    assert seen == {k: v for k, v in values.items()}


def test_chunk_fills_up_to_the_limit():
    # 4-digit id + ":" + 10 chars = 15, +1 for ";" -> chunks must be nearly full
    chunks = chunk_setparam({i: "y" * 10 for i in range(1000, 1200)})
    assert all(len(c) < 1024 for c in chunks)
    assert all(len(c) > 1024 - 17 for c in chunks[:-1])


def test_chunk_empty():
    assert chunk_setparam({}) == []


def test_chunk_single_long_value_alone():
    chunks = chunk_setparam({1: "a" * 900, 2: "b" * 900})
    assert len(chunks) == 2 and all(len(c) < 1024 for c in chunks)


def test_chunk_value_too_long_for_any_chunk():
    with pytest.raises(InvalidValue):
        chunk_setparam({1: "a" * 2000})


@pytest.mark.parametrize("bad", ["a;b", "a:b", "a\rb", "a\nb", "caffè"])
def test_chunk_rejects_forbidden_values(bad):
    with pytest.raises(InvalidValue):
        chunk_setparam({2002: "ok", 2003: bad})


def test_chunk_rejects_keyword_id():
    with pytest.raises(ForbiddenCommand):
        chunk_setparam({9: "1", 10: "secret"})


def test_setparam_result_real_device_reply():
    # Seen on the GH5200 (FW 55.02.03) on 02/12/2026 after :cfg_setparam:13050:40.
    assert parse_setparam_result(fixture("setparam_result.bin")) == 1


def test_save_result_real_device_reply():
    # Seen on the GH5200 (FW 55.02.03) on 02/12/2026, 1.25 s after :cfg_save.
    assert parse_save_result(fixture("save_result.bin")) is True


def test_setparam_result_with_log_lines_around():
    raw = b"[2026.12.02 10:18:38]-[NETWORK]\tx\r<SETPARAM_RESULT>:17\r\tIO ID[240]: 1\r"
    assert parse_setparam_result(raw) == 17


@pytest.mark.parametrize(
    "raw",
    [b"no tag here\r", b"<WHATEVER>:17\r", b"<SAVE_CFG_RESULT>:1\r", b"<SETPARAM_RESULT>:\r", b""],
)
def test_setparam_result_accepts_only_its_tag(raw):
    with pytest.raises(ProtocolError):
        parse_setparam_result(raw)


def test_save_result_zero_is_false_and_log_lines_are_skipped():
    assert parse_save_result(b"<SAVE_CFG_RESULT>:0\r") is False
    assert parse_save_result(b"[2026.12.02 10:18:38]-[GSM]\tx\r<SAVE_CFG_RESULT>:1\r") is True


@pytest.mark.parametrize(
    "raw", [b"\r", b"<SAVE_RESULT>:1\r", b"<CFG_SAVE>:1\r", b"<SETPARAM_RESULT>:1\r"]
)
def test_save_result_accepts_only_its_tag(raw):
    with pytest.raises(ProtocolError):
        parse_save_result(raw)


def test_cfg_connect_fixture_has_log_line_before_tag():
    raw = fixture("cfg_connect.bin")
    assert raw.endswith(b"<CFG_CONNECT>\r") and raw.index(b"Log Enabled") < raw.index(b"<CFG_CONNECT>")


def test_fixtures_hold_no_personal_data():
    allowed_runs = {b"350000000000001"}
    for path in FIXTURES.glob("*.bin"):
        data = path.read_bytes()
        for run in re.findall(rb"\d{15,20}", data):
            assert run in allowed_runs or set(run) == {ord("0")}, (path.name, run)
        assert b"omnitel" not in data.lower()


def test_getcfg_fixture_keeps_terminator_and_count():
    data = fixture("getcfg.bin")
    assert b"<GET_PARAMS_END>:6173\r" in data and data.endswith(b"\x17\x1c\x14\x00\r")
