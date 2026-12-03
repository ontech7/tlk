import struct

import pytest

from tlk.commands import (
    CFG_CONNECT,
    CFG_DISCONNECT,
    CFG_GETCFG,
    CFG_INFO,
    CFG_SAVE,
    LOG_OFF,
    LOG_ON,
    SEC_STATUS,
    assert_allowed,
    setparam,
)
from tlk.errors import (
    DeviceProtected,
    ForbiddenCommand,
    InvalidValue,
    MetadataMissing,
    MissingInput,
    NoDevice,
    PortBusy,
    ProtocolError,
    ReadbackMismatch,
    TlkError,
    WriteFailed,
)


def fmbx(command_id: int, payload: bytes = b"", request_id: int = 1) -> bytes:
    """Hand-built FMBX frame; the CRC is a dummy (assert_allowed ignores it)."""
    return (
        b"FMBX"
        + struct.pack(">IHH", request_id, command_id, len(payload))
        + payload
        + b"\x00\x00"
    )


@pytest.mark.parametrize(
    "raw",
    [
        b".run_uart_boot_mode\r\n",
        b".run_uart_boot_mode?\r\n",
        b":cfg_default\r",
        b":cfg_pin_op:0,1234,\r",
        b":sec_login:abc\r",
        b":sec_removekey\r",
        b"@asset_transp\r",
        b".reset\r",
        b"getver\r",
    ],
)
def test_forbidden(raw):
    with pytest.raises(ForbiddenCommand):
        assert_allowed(raw)


def test_allowed_constants():
    for c in (LOG_OFF, LOG_ON, CFG_INFO, SEC_STATUS, CFG_CONNECT, CFG_GETCFG, CFG_SAVE, CFG_DISCONNECT):
        assert_allowed(c)


def test_constant_values():
    assert LOG_OFF == b".log:0\r"
    assert LOG_ON == b".log:1\r"
    assert CFG_INFO == b":cfg_info:?\r"
    assert SEC_STATUS == b":sec_status\r"
    assert CFG_CONNECT == b":cfg_connect\r"
    assert CFG_GETCFG == b":cfg_getcfg\r"
    assert CFG_SAVE == b":cfg_save\r"
    assert CFG_DISCONNECT == b":cfg_disconnect\r"


def test_setparam_bytes():
    assert setparam([(13050, "40"), (14195, "500")]) == b":cfg_setparam:13050:40;14195:500\r"


def test_setparam_output_is_allowed():
    assert_allowed(setparam([(2003, "web.omnitel.it")]))


def test_setparam_rejects_keyword_and_separators():
    for pairs in ([(10, "x")], [(2003, "a;b")], [(2003, "a:b")], [(2001, "a\rb")]):
        with pytest.raises((ForbiddenCommand, InvalidValue)):
            setparam(pairs)


def test_setparam_rejects_newline_value():
    with pytest.raises(InvalidValue):
        setparam([(2001, "a\nb")])


def test_setparam_rejects_empty_list():
    with pytest.raises(InvalidValue):
        setparam([])


def test_setparam_length_limit():
    # 1023 characters in total is fine, 1024 is not.
    prefix = len(b":cfg_setparam:") + len(b"2003:") + len(b"\r")
    ok = setparam([(2003, "a" * (1023 - prefix))])
    assert len(ok) == 1023
    with pytest.raises(InvalidValue):
        setparam([(2003, "a" * (1024 - prefix))])


def test_assert_allowed_setparam_rules():
    assert_allowed(b":cfg_setparam:1:2\r")
    for bad in (
        b":cfg_setparam:10:1\r",  # keyword id
        b":cfg_setparam:010:1\r",  # keyword id, padded
        b":cfg_setparam:1:2;10:3\r",  # keyword id in a later pair
        b":cfg_setparam:1:2;\r",  # trailing separator
        b":cfg_setparam:\r",  # no pairs
        b":cfg_setparam:1:a:b\r",  # colon in value
        b":cfg_setparam:1:2",  # no terminator
        b":cfg_setparam:1:2\r\n",  # wrong terminator
        b":cfg_setparam:x:2\r",  # non numeric id
        b":cfg_setparam:1:2\r:cfg_default\r",  # smuggled second command
        b":cfg_setparam:2003:" + b"a" * 1100 + b"\r",  # over the length limit
    ):
        with pytest.raises(ForbiddenCommand):
            assert_allowed(bad)


@pytest.mark.parametrize("frame", [fmbx(0x0002), fmbx(0x0002, b"\x03\x10")])
def test_fmbx_status_request_allowed(frame):
    assert_allowed(frame)


@pytest.mark.parametrize(
    "frame",
    [
        fmbx(0x000C),  # a command outside the allowlist
        fmbx(0x0102, struct.pack(">Q", 0xFFFF)),
        fmbx(0x0038, b"\x03\x10"),
        fmbx(0x0003),  # a response id is not a request
    ],
)
def test_fmbx_any_other_command_forbidden(frame):
    with pytest.raises(ForbiddenCommand):
        assert_allowed(frame)


def test_fmbx_malformed_forbidden():
    good = fmbx(0x0002)
    for bad in (b"FMBX", good[:-1], good + b"\x00", b"FMBX" + b"\x00" * 5):
        with pytest.raises(ForbiddenCommand):
            assert_allowed(bad)


def test_empty_and_non_bytes_forbidden():
    with pytest.raises(ForbiddenCommand):
        assert_allowed(b"")
    with pytest.raises(ForbiddenCommand):
        assert_allowed(".log:0\r")  # type: ignore[arg-type]


def test_error_exit_codes():
    table = {
        MissingInput: 2,
        InvalidValue: 20,
        NoDevice: 10,
        PortBusy: 11,
        DeviceProtected: 12,
        WriteFailed: 30,
        ReadbackMismatch: 31,
        MetadataMissing: 40,
        ForbiddenCommand: 2,
        ProtocolError: 30,
    }
    for cls, code in table.items():
        err = cls()
        assert isinstance(err, TlkError)
        assert err.exit_code == code
        assert isinstance(err.code, str) and err.code
        assert err.message and str(err) == err.message


def test_error_custom_message():
    err = PortBusy("Porta occupata da un altro programma")
    assert err.message == "Porta occupata da un altro programma"
    assert str(err) == err.message


@pytest.mark.parametrize("ch", [b"\x00", b"\x1f", b"\x7f", b"\x80", b"\xff", b"\t"])
def test_assert_allowed_setparam_value_must_be_printable_ascii(ch):
    with pytest.raises(ForbiddenCommand):
        assert_allowed(b":cfg_setparam:2003:a" + ch + b"b\r")


def test_assert_allowed_setparam_accepts_printable_ascii_values():
    assert_allowed(b":cfg_setparam:2003:web.omnitel.it\r")
    assert_allowed(b":cfg_setparam:2003:a b~!#$%&'()*+,-./<=>?@[\\]^_`{|}\r")
    assert_allowed(b":cfg_setparam:2003:\r")


@pytest.mark.parametrize("value", ["a\x00b", "a\tb", "a\x7fb", "a\x1fb"])
def test_setparam_rejects_control_characters(value):
    with pytest.raises(InvalidValue):
        setparam([(2003, value)])


@pytest.mark.parametrize(
    "data", [bytearray(CFG_INFO), memoryview(CFG_INFO), CFG_INFO.decode(), None, 5]
)
def test_assert_allowed_accepts_only_bytes(data):
    with pytest.raises(ForbiddenCommand):
        assert_allowed(data)
