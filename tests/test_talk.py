"""Talk (#41): ADTS framing, the CP5/CPD5 inventory and the worker's session loop, without devices."""

from __future__ import annotations

import threading
import time

import pytest

import talk


def test_adts_header_matches_the_library_check() -> None:
    header = talk.adts_header(200, 16000)
    assert len(header) == 7
    a, b, c, d, e, f, g = header
    assert a == 0xFF and b & 0xFE == 0xF0 and b & 1  # MPEG-4 sync, no CRC
    assert c >> 6 == 1 and (c >> 2) & 15 == 8  # AAC-LC, 16 kHz
    assert ((c & 1) << 2) | (d >> 6) == 1  # mono
    assert ((d & 3) << 11) | (e << 3) | (f >> 5) == 207
    assert g & 3 == 0


def test_prune_inventory_keeps_what_talk_uses() -> None:
    # The shape of a CP5 monitor with its CPD5 door station (ids shortened).
    monitor, door = "BE0000001", "BE0000001-BE0000002"
    payload = {
        "meta": {"code": 200},
        "deviceInfos": [{"deviceSerial": monitor}, {"deviceSerial": door}],
        "resourceInfos": [
            {"deviceSerial": monitor, "resourceId": "m0", "localIndex": "0", "resourceType": 0},
            {"deviceSerial": door, "resourceId": "d0", "localIndex": "0", "resourceType": 10},
            {"deviceSerial": door, "resourceId": "d1", "localIndex": "1", "resourceType": 50},
        ],
        "TTS": {monitor: {"domain": "tts"}, door: {"domain": "tts-door"}},
        "VTM": {"d1": {"k": 1}},
    }
    pruned = talk.prune_inventory(payload, door)
    assert pruned["deviceInfos"] == [{"deviceSerial": door}]
    assert [r["resourceId"] for r in pruned["resourceInfos"]] == ["d1"]
    assert pruned["TTS"] == {door: {"domain": "tts-door"}}
    assert pruned["VTM"] == {"d1": {"k": 1}}
    assert len(payload["resourceInfos"]) == 3  # the original is left alone


def test_prune_inventory_leaves_a_plain_one_as_it_is() -> None:
    payload = {
        "deviceInfos": [{"deviceSerial": "S"}],
        "resourceInfos": [
            {"deviceSerial": "S", "resourceId": "d", "localIndex": 0, "resourceType": 0},
            {"deviceSerial": "S", "resourceId": "r1", "localIndex": 1, "resourceType": 1},
        ],
        "TTS": {"S": {}},
        "VTM": {"d": {}, "r1": {}},
    }
    assert talk.prune_inventory(payload, "S") == payload


class FakeCodec:
    codec = "aac"
    sample_rate = 16000
    input_bytes = 4

    def __init__(self) -> None:
        self.encoded: list[bytes] = []

    def encode(self, pcm: bytes) -> None:
        self.encoded.append(pcm)

    def next_unit(self) -> bytes | None:
        return self.encoded[-1] if self.encoded else None

    def decode(self, unit: bytes) -> bytes:
        return b"pcm:" + unit


class FakeSession:
    def __init__(self, incoming: list, *, fail_start: bool = False, start_status: int = 0) -> None:
        self.start_response_header = type("H", (), {"status": start_status})() if start_status else None
        self.incoming = list(incoming)
        self.sent: list[bytes] = []
        self.fail_start = fail_start
        self.audio_format = object()
        self.closed = False
        self.cancelled = False

    def __enter__(self):
        if self.fail_start:
            raise RuntimeError("Legacy relay Talk startup failed")
        return self

    def __exit__(self, *_args) -> None:
        self.closed = True

    def receive_audio(self, *, timeout: float):
        item = self.incoming.pop(0) if self.incoming else None
        if isinstance(item, Exception):
            raise item
        return item

    def send_audio(self, unit: bytes, *, timeout: float) -> None:
        self.sent.append(unit)

    def cancel(self) -> None:
        self.cancelled = True


def run(sessions: list[FakeSession], *, feed: bytes = b"", stop_after: int | None = None):
    states: list[tuple[str, str | None]] = []
    audio: list[bytes] = []
    queue = list(sessions)
    done = threading.Event()

    def opener(_client, _serial, _channel):
        if stop_after is not None and len(sessions) - len(queue) >= stop_after:
            worker.stop()
        return queue.pop(0)

    def on_state(state, detail):
        states.append((state, detail))
        if state in ("ended", "error"):
            done.set()

    worker = talk.TalkSession(
        object(), "S", on_audio=audio.append, on_state=on_state, opener=opener, codec_factory=lambda _p: FakeCodec()
    )
    worker.feed(feed)
    worker.start()
    assert done.wait(5)
    worker.join(5)
    return worker, states, audio


def test_door_sound_goes_to_the_browser_and_the_microphone_to_the_door() -> None:
    first = FakeSession([b"a", b"b", None])
    worker, states, audio = run([first, FakeSession([None])], feed=b"\x01\x02\x03\x04\x05\x06", stop_after=1)
    assert audio == [b"pcm:a", b"pcm:b"]
    assert first.sent == [b"\x01\x02\x03\x04", b"\x05\x06\x00\x00"]  # padded with silence
    assert first.closed
    assert ("talking", "aac 16000 Hz") in states and states[-1] == ("ended", None)


def test_a_silent_device_turns_the_next_session_send_only() -> None:
    silent = FakeSession([TimeoutError("no record")])
    worker, states, _audio = run([silent, FakeSession([])], stop_after=1)
    assert worker.receive is False
    assert states[-1] == ("ended", None)


def test_two_failed_starts_end_with_an_error() -> None:
    _worker, states, _audio = run([FakeSession([], fail_start=True), FakeSession([], fail_start=True)])
    assert states[-1] == ("error", "Legacy relay Talk startup failed")
    assert [s for s, _ in states].count("ended") == 0


def test_the_microphone_backlog_is_capped() -> None:
    worker = talk.TalkSession(object(), "S", on_audio=print, on_state=print)
    worker.feed(bytes(talk.MAX_BACKLOG + 101))  # odd: the half sample is dropped
    assert len(worker._mic) == talk.MAX_BACKLOG  # noqa: SLF001
    worker.muted = True
    worker.feed(b"\x01\x02")
    assert len(worker._mic) == talk.MAX_BACKLOG  # noqa: SLF001


def test_codec_round_trip() -> None:
    pytest.importorskip("av")
    import math
    import struct

    for codec, rate, samples, bitrate in (("aac", 16000, 1024, 32000), ("pcm_mulaw", 8000, 160, 64000)):
        coder = talk.AudioCodec(codec, rate, samples, bitrate)
        tone = b"".join(struct.pack("<h", int(8000 * math.sin(i / 5))) for i in range(16000))
        units = []
        for start in range(0, len(tone) - coder.input_bytes + 1, coder.input_bytes):
            coder.encode(tone[start : start + coder.input_bytes])
            while (unit := coder.next_unit()) is not None:
                units.append(unit)
        assert len(units) >= 16000 // (samples * 16000 // rate) - 1
        if codec == "aac":
            assert all(u[:2] == b"\xff\xf1" for u in units)
        pcm = b"".join(coder.decode(u) for u in units)
        assert len(pcm) > 16000  # about a second of 16 kHz PCM16 back
    with pytest.raises(talk.TalkError):
        talk.AudioCodec("opus", 16000, 320, 16000)


def test_a_refused_start_says_another_device_has_the_line() -> None:
    _worker, states, _audio = run([FakeSession([], fail_start=True, start_status=talk.START_BUSY)])
    assert states[-1][0] == "error" and "another device" in states[-1][1]
    assert [s for s, _ in states].count("connecting") == 1  # no retry against the other device


class TakenSession(FakeSession):
    """The relay's empty "line taken" record, which pyezvizapi 3.1.0 fails on."""

    def receive_audio(self, *, timeout: float):
        if not self.incoming:
            talk._watch.header = talk.LINE_TAKEN  # noqa: SLF001 - what the header watch records
            raise RuntimeError("Ordinary Talk receive failed")
        return super().receive_audio(timeout=timeout)


def test_a_taken_line_is_reopened_at_once() -> None:
    reopened = FakeSession([b"b", None])
    worker, states, audio = run([TakenSession([b"a"]), reopened, FakeSession([None])], stop_after=2)
    assert audio == [b"pcm:a", b"pcm:b"]
    names = [s for s, _ in states]
    assert names[:4] == ["connecting", "talking", "renewing", "talking"] and names[-1] == "ended"
    assert "error" not in names
    assert worker.receive is True  # not mistaken for a device that sends no sound


def test_a_line_taken_again_and_again_ends_the_call_with_a_reason() -> None:
    _worker, states, _audio = run([TakenSession([b"a"]) for _ in range(talk.MAX_TAKEOVERS)])
    assert states[-1][0] == "error" and "took over" in states[-1][1]


def test_hang_up_leaves_the_session_so_it_can_send_stop() -> None:
    stopped = threading.Event()

    class Endless(FakeSession):
        def receive_audio(self, *, timeout: float):
            time.sleep(0.01)
            return b"x"

        def __exit__(self, *args) -> None:
            super().__exit__(*args)
            stopped.set()

    session = Endless([])
    states = []
    worker = talk.TalkSession(
        object(), "S", on_audio=lambda _p: None, on_state=lambda s, d: states.append(s),
        opener=lambda *_a: session, codec_factory=lambda _p: FakeCodec(),
    )
    worker.start()
    time.sleep(0.1)
    worker.stop()
    assert stopped.wait(1)
    assert not session.cancelled  # left normally: the library sends STOP
    worker.join(1)
    assert states[-1] == "ended"


def test_a_new_call_waits_for_the_previous_one_to_hang_up() -> None:
    order = []
    release = threading.Event()

    class Slow(FakeSession):
        def __exit__(self, *args) -> None:
            release.wait(1)
            order.append("old stopped")

    old = talk.TalkSession(object(), "S", on_audio=lambda _p: None, on_state=lambda *_: None,
                           opener=lambda *_a: Slow([b"x"] * 1000), codec_factory=lambda _p: FakeCodec())
    old.start()
    time.sleep(0.05)
    old.stop()

    def opener(*_a):
        order.append("new opened")
        new.stop()
        return FakeSession([])

    new = talk.TalkSession(object(), "S", on_audio=lambda _p: None, on_state=lambda *_: None,
                           opener=opener, codec_factory=lambda _p: FakeCodec(), after=old)
    new.start()
    time.sleep(0.1)
    release.set()
    new.join(3)
    assert order == ["old stopped", "new opened"]
