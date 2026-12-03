import json
import logging
import struct
import threading
import time
from pathlib import Path

import pytest

from tlk import commands, fmbx
from tlk import router as router_module
from tlk.errors import ConnectionLost, ForbiddenCommand, ProtocolError
from tlk.fake import FakeDevice
from tlk.fmbx import Frame, FrameReader, build_frame, crc16_arc, decode_status
from tlk.router import PortOwner
from tlk.session import DeviceSession, DeviceStatus

FIXTURES = Path(__file__).parent / "fixtures"
SILENCE = 0.05  # shorter than the real 200 ms, to keep the tests fast

NETWORK = "[2026.12.02 10:18:38]-[NETWORK]\tattempting to create pdp params..."


def h(text: str) -> bytes:
    return bytes.fromhex(text)


# --- synthetic status payloads (docs/protocollo.md, «Stato binario») -------------


def item(status_id: int, type_code: int, value: bytes) -> bytes:
    id_bytes = struct.pack(">H", status_id)
    return id_bytes + bytes([type_code]) + value


def string_item(status_id: int, text: str) -> bytes:
    data = text.encode("ascii")
    return item(status_id, 16, bytes([len(data)]) + data)


def status_payload(*items: bytes) -> bytes:
    # The first byte is skipped by the decoder.
    return b"\x00" + b"".join(items)


# GSM view (512-516, 541-547), device block (768-779), GNSS block (256-280).
GSM_PAYLOAD = status_payload(
    item(512, 0, b"\x01"),  # modem
    item(513, 0, b"\x03"),  # SIM
    item(514, 5, struct.pack(">I", 22210)),  # operator code
    item(515, 0, b"\x04"),  # signal
    item(516, 0, b"\x01"),  # GPRS
    item(541, 5, struct.pack(">I", 3338)),  # 0D 0A in the value: records sent
    item(542, 7, struct.pack(">Q", 1796207503)),  # last record (epoch seconds, UTC)
    item(543, 7, struct.pack(">Q", 1796207504)),  # last server response (epoch seconds, UTC)
    item(544, 5, struct.pack(">I", 1000)),
    item(545, 5, struct.pack(">I", 2000)),
    item(546, 3, struct.pack(">H", 1)),
    item(547, 3, struct.pack(">H", 2)),
)
DEVICE_PAYLOAD = status_payload(
    string_item(768, "GH5200"),
    item(769, 7, struct.pack(">Q", 350000000000001)),
    string_item(770, "55.02.03"),
    item(771, 7, struct.pack(">Q", 1796207503)),
    item(772, 5, struct.pack(">I", 86400)),
    item(773, 3, struct.pack(">H", 4123)),  # supply voltage
    item(774, 3, struct.pack(">H", 4000)),
    item(775, 0, b"\x57"),
    item(776, 0, b"\x01"),
    item(777, 0, b"\x00"),
    item(778, 5, struct.pack(">I", 0)),
    item(779, 5, struct.pack(">I", 0)),
    item(256, 0, b"\x01"),
    item(257, 0, b"\x09"),
    item(258, 8, struct.pack(">f", 45.5)),
    item(259, 9, struct.pack(">d", 9.25)),
    item(260, 2, struct.pack(">h", -12)),
    item(261, 1, struct.pack(">b", -1)),
    item(262, 4, struct.pack(">i", -100000)),
    item(263, 6, struct.pack(">q", -5)),
    item(264, 17, struct.pack(">I", 7)),
    item(265, 18, h("0A0B0C0D0E0F")),
    item(266, 19, b"\x02\x0d\x0a"),
    item(267, 20, b"\xab"),
    item(268, 21, b"\x0d\x0a"),
    item(269, 22, b"\x01\x02\x03\x04"),
    item(270, 23, bytes(range(8))),
    item(271, 24, b"\x00\x03" + b"\xaa\xbb\xcc"),
    item(272, 25, b"\x02ok"),
    item(273, 0, b"\x07"),  # satellites in use
    item(280, 32, b"\x03fix"),
)
STATUS_PAYLOADS = [GSM_PAYLOAD, DEVICE_PAYLOAD]


# --- frames: example bytes, CRC checked -----------------------------------------


def test_crc16_arc_check_value():
    assert crc16_arc(b"123456789") == 0xBB3D


def test_build_frame_matches_the_documented_packets():
    assert build_frame(1, 0x0002) == h("464D4258 00000001 0002 0000 009C")
    get_status = build_frame(2, 0x0002)
    assert get_status == h("464D4258 00000002 0002 0000 00D8")
    assert build_frame(1, 0x0001, b"\x07") == h("464D4258 00000001 0001 0001 07 7F40")
    assert type(get_status) is bytes


def test_the_built_status_request_passes_the_allowlist():
    commands.assert_allowed(build_frame(7, fmbx.GET_STATUS))


def test_frame_reader_reads_the_documented_ack():
    frames = FrameReader().feed(h("464D4258 00000002 0001 0001 01 4EC0"))
    assert frames == [Frame(request_id=2, response_id=0x0001, payload=b"\x01")]


def test_frame_reader_handles_split_frames_and_skips_noise():
    ack = h("464D4258 00000002 0001 0001 01 4EC0")
    data = build_frame(2, 0x0003, b"\x00\x0d\x0a\r\n")
    reader = FrameReader()
    stream = b"noise\r" + ack + data
    frames = []
    for i in range(len(stream)):
        frames += reader.feed(stream[i : i + 1])
    assert [f.response_id for f in frames] == [0x0001, 0x0003]
    assert frames[1].payload == b"\x00\x0d\x0a\r\n"


def test_frame_reader_rejects_a_wrong_crc_and_goes_on():
    bad = h("464D4258 00000002 0001 0001 01 4EC1")
    reader = FrameReader()
    with pytest.raises(ProtocolError) as exc:
        reader.feed(bad)
    assert "CRC" in exc.value.message
    # The bad frame was consumed: the next one reads fine.
    assert reader.feed(build_frame(3, 0x0001, b"\x00")) == [Frame(3, 0x0001, b"\x00")]


def test_frame_length_from_the_header():
    frame = build_frame(1, 0x0003, b"\x03\x10")
    assert fmbx.frame_length(frame[:11]) is None
    assert fmbx.frame_length(frame[:12]) == len(frame) == 16


@pytest.mark.parametrize(
    ("payload", "count"), [(b"\x02", 2), (b"\x00\x03", 3), (b"\x00\x00\x01\x00", 256)]
)
def test_ack_count_in_1_2_or_4_bytes(payload, count):
    assert fmbx.ack_count(Frame(1, fmbx.ACK, payload)) == count


def test_ack_count_with_a_bad_length_is_a_protocol_error():
    with pytest.raises(ProtocolError):
        fmbx.ack_count(Frame(1, fmbx.ACK, b"\x00\x00\x01"))


# --- decode_status --------------------------------------------------------------


def test_decode_status_u8_u16_and_string():
    payload = status_payload(
        item(512, 0, b"\x01"), item(773, 3, struct.pack(">H", 4123)), string_item(768, "GH5200")
    )
    assert decode_status(payload) == {512: 1, 773: 4123, 768: "GH5200"}


def test_decode_status_every_type():
    values = decode_status(DEVICE_PAYLOAD)
    assert values[768] == "GH5200" and values[769] == 350000000000001
    assert values[258] == pytest.approx(45.5) and values[259] == 9.25
    assert (values[260], values[261], values[262], values[263]) == (-12, -1, -100000, -5)
    assert values[264] == 7
    assert values[265] == h("0A0B0C0D0E0F")
    assert values[266] == b"\x0d\x0a"
    assert (values[267], values[268], values[269]) == ("AB", "0D0A", "01020304")
    assert values[270] == "0001020304050607"
    assert values[271] == "AABBCC"
    assert (values[272], values[280]) == ("ok", "fix")


def test_decode_status_empty_payload():
    assert decode_status(b"") == {}
    assert decode_status(b"\x00") == {}


@pytest.mark.parametrize(
    "payload",
    [
        status_payload(item(512, 99, b"\x01")),  # unknown type
        status_payload(item(512, 3, b"\x01")),  # truncated u16
        status_payload(item(768, 16, b"\x05ab")),  # truncated string
        b"\x00\x02",  # truncated id
    ],
)
def test_decode_status_malformed_is_a_protocol_error(payload):
    with pytest.raises(ProtocolError):
        decode_status(payload)


# --- PortOwner and DeviceSession with FMBX ---------------------------------------


class Recorder:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        self.lines.append(line)


@pytest.fixture
def make_owner():
    owners: list[PortOwner] = []

    def make(device: FakeDevice) -> PortOwner:
        owner = PortOwner(device, silence=SILENCE)
        owners.append(owner)
        owner.start()
        return owner

    yield make
    for owner in owners:
        owner.stop()
        assert not owner.reader_alive


def sent_frames(device: FakeDevice) -> list[bytes]:
    return [data for data in device.received if data.startswith(b"FMBX")]


EXPECTED_STATUS = DeviceStatus(
    modem=1,
    sim=3,
    operator=22210,
    signal=4,
    gprs=1,
    records_sent=3338,
    last_record=1796207503,
    last_server_response=1796207504,
    battery_pct=0x57,
    voltage_mv=4123,
    gnss_fix=1,
    satellites=7,
    source="fmbx",
)


@pytest.mark.parametrize("read_size", [1, 7, 4096])
def test_status_over_fmbx_outside_config_mode(make_owner, monkeypatch, read_size):
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    status = DeviceSession(make_owner(device)).status()
    assert status == EXPECTED_STATUS
    assert not device.config_mode
    assert sent_frames(device) == [build_frame(1, 0x0002)]


def test_status_inside_config_mode(make_owner):
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    session = DeviceSession(make_owner(device))
    with session.config_mode():
        assert session.status() == EXPECTED_STATUS
    assert device.received[-1] == commands.CFG_DISCONNECT


@pytest.mark.parametrize("read_size", [1, 7, 4096])
def test_request_ids_count_up_and_survive_cr_lf_in_headers(make_owner, monkeypatch, read_size):
    # RequestId 10 and 13 put 0A and 0D in the header: frames are not lines.
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    owner = make_owner(device)
    session = DeviceSession(owner)
    for _ in range(14):
        assert session.status() == EXPECTED_STATUS
    assert sent_frames(device) == [build_frame(i, 0x0002) for i in range(1, 15)]
    # Text requests still work after binary frames.
    assert session.info().hardware == "GH52:1"


def test_status_with_log_subscriber_wraps_the_frame_in_log_off_and_on(make_owner):
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    assert DeviceSession(owner).status() == EXPECTED_STATUS
    assert device.received[-3:] == [commands.LOG_OFF, build_frame(1, 0x0002), commands.LOG_ON]
    assert log.lines == []


def test_status_falls_back_to_the_log_when_fmbx_is_silent(make_owner):
    device = FakeDevice(FIXTURES)  # does not answer FMBX
    session = DeviceSession(make_owner(device))
    start = time.monotonic()
    status = session.status(timeout=0.1)
    assert time.monotonic() - start < 1
    assert status == DeviceStatus(
        modem=None,
        sim=None,
        operator=None,
        signal=None,
        gprs=None,
        records_sent=None,
        last_record=None,
        last_server_response=None,
        battery_pct=None,
        voltage_mv=None,
        gnss_fix=None,
        satellites=None,
        source="log",
    )
    assert sent_frames(device) == [build_frame(1, 0x0002)]
    assert session.info().hardware == "GH52:1"


class ScriptedFmbx(FakeDevice):
    """Answers each FMBX frame with ``script(request_id)`` raw bytes."""

    def __init__(self, script, **kwargs):
        super().__init__(FIXTURES, **kwargs)
        self.script = script

    def _fmbx_reply(self, data: bytes) -> bytes:
        return self.script(struct.unpack_from(">I", data, 4)[0])

    def push(self, data: bytes) -> None:
        with self._data:
            self._buffer += data
            self._data.notify_all()


def ack(request_id: int, count_bytes: bytes) -> bytes:
    return build_frame(request_id, fmbx.ACK, count_bytes)


def data_frames(request_id: int, payloads=STATUS_PAYLOADS) -> bytes:
    return b"".join(build_frame(request_id, fmbx.STATUS_DATA, p) for p in payloads)


@pytest.mark.parametrize("count_bytes", [b"\x02", b"\x00\x02", b"\x00\x00\x00\x02"])
def test_ack_count_sizes_through_the_router(make_owner, count_bytes):
    device = ScriptedFmbx(lambda rid: ack(rid, count_bytes) + data_frames(rid))
    owner = make_owner(device)
    frames = owner.request_frames(fmbx.GET_STATUS, b"", 1)
    assert [f.payload for f in frames] == STATUS_PAYLOADS
    assert all(f.request_id == 1 and f.response_id == fmbx.STATUS_DATA for f in frames)


def test_ack_zero_returns_no_frames(make_owner):
    owner = make_owner(ScriptedFmbx(lambda rid: ack(rid, b"\x00")))
    assert owner.request_frames(fmbx.GET_STATUS, b"", 1) == []


def test_single_frame_reply_without_ack(make_owner):
    device = ScriptedFmbx(lambda rid: build_frame(rid, fmbx.ERROR_RESPONSE, b"\x01"))
    owner = make_owner(device)
    frames = owner.request_frames(fmbx.GET_STATUS, b"", 1)
    assert frames == [Frame(1, fmbx.ERROR_RESPONSE, b"\x01")]


@pytest.mark.parametrize("read_size", [1, 4096])
def test_stale_frames_and_text_before_the_frame(make_owner, monkeypatch, read_size):
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)

    def script(rid):
        if rid == 1:
            return ack(rid, b"\x00")
        # Frames of request 1 (already sent) arrive again: stale, dropped.
        stale = ack(1, b"\x01") + build_frame(1, fmbx.STATUS_DATA, b"\x00")
        # Unterminated text right before the frame goes to the log.
        return b"stray\r" + stale + b"Log text" + ack(rid, b"\x02") + data_frames(rid)

    device = ScriptedFmbx(script)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    assert owner.request_frames(fmbx.GET_STATUS, b"", 1) == []
    frames = owner.request_frames(fmbx.GET_STATUS, b"", 1)
    assert [f.payload for f in frames] == STATUS_PAYLOADS
    assert all(f.request_id == 2 for f in frames)
    assert log.lines == ["stray", "Log text"]


def test_wrong_crc_fails_the_request_and_the_reader_survives(make_owner):
    def script(rid):
        bad = bytearray(ack(rid, b"\x02") + data_frames(rid))
        bad[-1] ^= 0xFF
        return bytes(bad)

    device = ScriptedFmbx(script)
    owner = make_owner(device)
    with pytest.raises(ProtocolError) as exc:
        owner.request_frames(fmbx.GET_STATUS, b"", 1)
    assert "CRC" in exc.value.message
    assert owner.reader_alive
    session = DeviceSession(owner)
    assert session.info().hardware == "GH52:1"
    # status() turns the same error into the log fallback.
    assert session.status(timeout=0.5).source == "log"


def test_error_response_falls_back_to_the_log(make_owner):
    device = ScriptedFmbx(lambda rid: build_frame(rid, fmbx.ERROR_RESPONSE, b"\x01"))
    assert DeviceSession(make_owner(device)).status(timeout=0.5).source == "log"


def test_gaps_longer_than_the_silence_and_the_timeout_restarting_at_each_frame(make_owner):
    # Each gap exceeds the silence; together they exceed the timeout, which
    # restarts at each frame of the reply.
    timeout = 0.3
    device = ScriptedFmbx(lambda rid: ack(rid, b"\x02"))
    owner = make_owner(device)
    first, second = (build_frame(1, fmbx.STATUS_DATA, p) for p in STATUS_PAYLOADS)
    result: list = []
    thread = threading.Thread(
        target=lambda: result.append(owner.request_frames(fmbx.GET_STATUS, b"", timeout))
    )
    thread.start()
    time.sleep(0.2)
    device.push(first[:20])
    time.sleep(0.05)
    device.push(first[20:])
    time.sleep(0.2)
    device.push(second)
    thread.join(2)
    assert [f.payload for f in result[0]] == STATUS_PAYLOADS


def test_partial_frame_left_by_a_timeout_does_not_spoil_the_next_reply(make_owner):
    device = ScriptedFmbx(lambda rid: ack(rid, b"\x01") + data_frames(rid)[:15])
    owner = make_owner(device)
    with pytest.raises(ProtocolError):
        owner.request_frames(fmbx.GET_STATUS, b"", 0.1)
    reply = owner.request(commands.CFG_INFO, None, 1)
    assert reply == (FIXTURES / "cfg_info.bin").read_bytes()


def test_cable_pulled_during_status_is_connection_lost(make_owner):
    class Pulled(FakeDevice):
        def _fmbx_reply(self, data):
            self._disconnected = True
            return b""

    owner = make_owner(Pulled(FIXTURES))
    with pytest.raises(ConnectionLost):
        DeviceSession(owner).status(timeout=0.5)


def test_fmbx_request_from_a_log_callback_is_refused(make_owner):
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    owner = make_owner(device)
    errors: list[BaseException] = []

    def callback(line):
        try:
            owner.request_frames(fmbx.GET_STATUS, b"", 1)
        except ProtocolError as exc:
            errors.append(exc)

    owner.subscribe_log(callback)
    device.emit_log([NETWORK])
    deadline = time.monotonic() + 2
    while not errors and time.monotonic() < deadline:
        time.sleep(0.005)
    assert errors and not sent_frames(device)


def test_forbidden_fmbx_command_sends_nothing(make_owner):
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    owner = make_owner(device)
    before = list(device.received)
    with pytest.raises(ForbiddenCommand):
        owner.request_frames(0x000C, b"", 1)  # a command outside the allowlist
    assert device.received == before
    # The refused command did not take a RequestId.
    owner.request_frames(fmbx.GET_STATUS, b"", 1)
    assert sent_frames(device) == [build_frame(1, 0x0002)]


# --- late frames and stale bytes (review fix round 1) -----------------------------


class LateStatus(FakeDevice):
    """Answers the status request only after ``delay`` seconds (after the timeout)."""

    def __init__(self, delay: float, **kwargs):
        super().__init__(FIXTURES, status_payloads=[GSM_PAYLOAD], **kwargs)
        self.delay = delay
        self.answered = threading.Event()

    def _fmbx_reply(self, data: bytes) -> bytes:
        reply = super()._fmbx_reply(data)

        def later():
            time.sleep(self.delay)
            with self._data:
                self._buffer += reply
                self._data.notify_all()
            self.answered.set()

        threading.Thread(target=later, daemon=True).start()
        return b""


@pytest.mark.parametrize("read_size", [1, 4096])
def test_late_status_reply_does_not_spoil_the_next_text_reply(make_owner, monkeypatch, read_size):
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    device = LateStatus(0.3)
    owner = make_owner(device)
    session = DeviceSession(owner)
    assert session.status(timeout=0.1).source == "log"
    assert device.answered.wait(2)
    time.sleep(0.1)  # let the reader take the late frames
    assert owner.request(commands.CFG_INFO, None, 1) == (FIXTURES / "cfg_info.bin").read_bytes()
    assert session.info().firmware == "55.02.03"


class FrameInsideInfo(FakeDevice):
    """Pushes a late frame of request 1 in the middle of a :cfg_info line."""

    def _reply(self, data: bytes) -> bytes:
        reply = super()._reply(data)
        if data == commands.CFG_INFO:
            late = ack(1, b"\x01") + build_frame(1, fmbx.STATUS_DATA, b"\x00\x0d\x0a\r\n")
            middle = reply.index(b"\r", len(reply) // 2) - 3
            return reply[:middle] + late + reply[middle:]
        return reply


@pytest.mark.parametrize("read_size", [1, 7, 4096])
def test_late_frame_in_the_middle_of_a_text_reply_leaves_it_intact(
    make_owner, monkeypatch, read_size
):
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    device = FrameInsideInfo(FIXTURES, status_payloads=STATUS_PAYLOADS)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    assert DeviceSession(owner).status() == EXPECTED_STATUS
    assert owner.request(commands.CFG_INFO, None, 1) == (FIXTURES / "cfg_info.bin").read_bytes()
    assert log.lines == []


class TailAfterLogOff(FakeDevice):
    """The .log:0 reply is followed by an unterminated tail."""

    def _reply(self, data: bytes) -> bytes:
        reply = super()._reply(data)
        return reply + b"tail" if data == commands.LOG_OFF else reply


def test_bytes_buffered_before_a_command_go_to_the_log_not_to_its_reply(make_owner):
    device = TailAfterLogOff(FIXTURES)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    reply = owner.request(commands.CFG_INFO, None, 1)
    assert reply == (FIXTURES / "cfg_info.bin").read_bytes()
    deadline = time.monotonic() + 2
    while "tail" not in log.lines and time.monotonic() < deadline:
        time.sleep(0.005)
    assert "tail" in log.lines


def test_partial_frame_that_stopped_does_not_swallow_the_next_fmbx_reply(make_owner):
    def script(rid):
        if rid == 1:
            return ack(rid, b"\x01") + data_frames(rid)[:15]
        return ack(rid, b"\x02") + data_frames(rid)

    owner = make_owner(ScriptedFmbx(script))
    with pytest.raises(ProtocolError):
        owner.request_frames(fmbx.GET_STATUS, b"", 0.1)
    frames = owner.request_frames(fmbx.GET_STATUS, b"", 1)
    assert [f.payload for f in frames] == STATUS_PAYLOADS


@pytest.mark.parametrize("read_size", [1, 4096])
def test_fmbx_in_log_text_is_not_taken_for_a_frame(make_owner, monkeypatch, read_size):
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    device = FakeDevice(FIXTURES, status_payloads=STATUS_PAYLOADS)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    DeviceSession(owner).status()  # frames recognized from now on
    lines = ["[2026.12.02 10:18:38]-[FMBX]\tframe sent", "\tlast word FMBX"]
    device.emit_log(lines)
    deadline = time.monotonic() + 2
    while log.lines != lines and time.monotonic() < deadline:
        time.sleep(0.005)
    assert log.lines == lines


# --- fallback reasons --------------------------------------------------------------


def test_status_logs_why_a_bad_fmbx_reply_falls_back(make_owner, caplog):
    bad = status_payload(item(512, 99, b"\x01"))
    device = FakeDevice(FIXTURES, status_payloads=[bad])
    with caplog.at_level(logging.DEBUG, logger="tlk.session"):
        status = DeviceSession(make_owner(device)).status(timeout=0.5)
    assert status.source == "log"
    assert any("tipo 99" in record.getMessage() for record in caplog.records)


def test_status_timeout_falls_back_without_a_log_record(make_owner, caplog):
    with caplog.at_level(logging.DEBUG, logger="tlk.session"):
        status = DeviceSession(make_owner(FakeDevice(FIXTURES))).status(timeout=0.1)
    assert status.source == "log"
    assert not [r for r in caplog.records if r.name == "tlk.session"]


def test_error_response_is_logged(make_owner, caplog):
    device = ScriptedFmbx(lambda rid: build_frame(rid, fmbx.ERROR_RESPONSE, b"\x01"))
    with caplog.at_level(logging.DEBUG, logger="tlk.session"):
        assert DeviceSession(make_owner(device)).status(timeout=0.5).source == "log"
    assert any("0x0014" in record.getMessage() for record in caplog.records)


# --- real device capture (sanitized) ------------------------------------------------

DEVICE_PAYLOADS = [
    bytes.fromhex(p) for p in json.loads((FIXTURES / "status_device.json").read_text())
]


def test_device_capture_decodes_frame_by_frame():
    values: dict = {}
    for payload in DEVICE_PAYLOADS:
        decoded = decode_status(payload)
        assert not set(decoded) & set(values)  # each frame has its own ids
        values.update(decoded)
    assert len(DEVICE_PAYLOADS) == 7 and len(values) == 596
    assert values[768] == "GH5200"
    assert values[769] == "0" * 15  # IMEI, sanitized
    assert (values[265], values[266]) == (0.0, 0.0)  # position, sanitized


def test_status_from_the_device_capture(make_owner):
    device = FakeDevice(FIXTURES, status_payloads=DEVICE_PAYLOADS)
    status = DeviceSession(make_owner(device)).status()
    assert status.source == "fmbx"
    assert (status.operator, status.gprs, status.records_sent) == (22210, 1, 391)
    assert (status.modem, status.sim, status.signal) == (1, 0, 4)
    assert (status.battery_pct, status.voltage_mv) == (99, 5115)
    assert (status.gnss_fix, status.satellites) == (1, 6)
