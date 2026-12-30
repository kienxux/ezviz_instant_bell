"""Two-way talk with a door station through the EZVIZ talk relay (#15, #41).

The browser sends the microphone as 16 kHz mono PCM16; this module encodes it
into the codec the device negotiated (AAC-LC on the HP7/CP5 family, G.711 on
some others), sends it with the relay talk session of pyezvizapi 3.1+, and
decodes the device's own talk audio back to 16 kHz PCM16 for the browser.

Nothing here imports Home Assistant. PyAV (which Home Assistant ships for its
stream component) does the audio coding and is loaded lazily.

The library's session is single-owner: sending and receiving must happen from
one thread, and a receive that runs into its timeout ends the session. So one
worker thread interleaves them: read one unit from the device, send one unit
(paced by the library to the unit length). When the device sends nothing, the
next session is send-only. A relay session lasts at most 60 seconds, so the
worker opens a new one shortly before that.
"""

from __future__ import annotations

from array import array
from collections import deque
from collections.abc import Callable
from fractions import Fraction
from importlib import import_module
from importlib.util import find_spec
import logging
import threading
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

RATE = 16000  # the browser side: PCM16 mono at 16 kHz
BYTES_PER_SECOND = RATE * 2
SESSION_SECONDS = 60.0  # the library's maximum
RENEW_AFTER = 55.0  # a new session before the relay's limit
OPEN_TIMEOUT = 8.0
RECEIVE_TIMEOUT = 2.0
MAX_BACKLOG = BYTES_PER_SECOND // 2  # older microphone audio is dropped (latency)
MAX_FAILURES = 2  # sessions in a row that fail to start before giving up
STOP_GRACE = 2.0  # seconds a hang-up may take to send STOP before the session is cut
# Relay replies that mean another device holds the talk line. Measured on a
# CP5 + CPD5: a second START is refused with status 28, and the running call
# then gets an empty record (kind 8, selector 3, status 1003), which
# pyezvizapi 3.1.0 reads as a broken record and fails on.
# The empty record also comes when nothing else talks, mostly on the first
# call after a quiet minute (4 of 13 calls on a CP5 + CPD5, 1.7-7.5 s in);
# a call opened right after it held every time. So it is reopened at once,
# and given up only when it keeps coming or the reopen is refused (busy).
START_BUSY = 28
LINE_TAKEN = (8, 3, 1003)
STATS_EVERY = 2.0  # seconds between "stats" states for the card
MAX_TAKEOVERS = 3  # line-taken records within TAKEOVER_WINDOW before the call is given up
TAKEOVER_WINDOW = 60.0
_ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


def library_has_talk() -> bool:
    """True when the installed pyezvizapi has the relay talk session (3.1 and later)."""
    try:
        return find_spec("pyezvizapi.streaming.talk") is not None
    except (ImportError, ValueError):
        return False


def available() -> bool:
    """Talk can work here: the library has it and PyAV is installed."""
    if not library_has_talk():
        return False
    try:
        return find_spec("av") is not None
    except (ImportError, ValueError):
        return False


def _peak(pcm: bytes) -> int:
    """The loudest sample of PCM16 (0 for silence)."""
    if len(pcm) < 2:
        return 0
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    return max(max(samples), -min(samples))


class TalkError(Exception):
    """Talk could not start or broke off; the message is safe to show."""


class LineBusy(TalkError):
    """Another device (the EZVIZ app, the indoor monitor) holds the talk line."""


_watch = threading.local()  # the last relay record header seen by this thread


def last_record() -> tuple[int, int, int] | None:
    """(kind, selector, status) of the last relay record this thread read."""
    return getattr(_watch, "header", None)


def _watch_headers() -> None:
    """Keep the header of each relay record, so a failure can be explained.

    pyezvizapi turns every reader error into "Ordinary Talk receive failed";
    the header says whether another device took the line.
    """
    try:
        talk = import_module("pyezvizapi.streaming.talk")
        legacy = import_module("pyezvizapi.streaming.cloud._tts_legacy_io")
        base, header = legacy.LegacyTtsIO, legacy._HEADER  # noqa: SLF001
    except (ImportError, AttributeError):
        return
    if getattr(talk.LegacyTtsIO, "_ezviz_watch", False):
        return

    class _Watched(base):  # type: ignore[misc, valid-type]
        _ezviz_watch = True

        def _read_exact(self, size: int, deadline: float, cancelled: Any) -> bytes:
            data = super()._read_exact(size, deadline, cancelled)
            if size == header.size:
                kind, selector, status, _length = header.unpack(data)
                _watch.header = (kind, selector, status)
            return data

    talk.LegacyTtsIO = _Watched


def adts_header(payload_size: int, sample_rate: int, channels: int = 1) -> bytes:
    """A 7-byte ADTS header (AAC-LC, no CRC) for one raw AAC frame."""
    index = _ADTS_RATES.index(sample_rate)
    size = payload_size + 7
    return bytes(
        (
            0xFF,
            0xF1,  # MPEG-4, layer 0, no CRC
            (1 << 6) | (index << 2) | (channels >> 2),  # profile LC (2 - 1)
            ((channels & 3) << 6) | (size >> 11),
            (size >> 3) & 0xFF,
            ((size & 7) << 5) | 0x1F,  # buffer fullness 0x7FF (VBR)
            0xFC,  # one raw data block
        )
    )


class AudioCodec:
    """PCM16 16 kHz <-> the negotiated talk codec, one unit at a time."""

    def __init__(self, codec: str, sample_rate: int, samples_per_unit: int, bitrate: int) -> None:
        if codec not in ("aac", "pcm_mulaw", "pcm_alaw"):
            raise TalkError(f"The device asked for {codec} audio, which is not supported yet")
        self._av = import_module("av")
        self.codec = codec
        self.sample_rate = sample_rate
        self.samples_per_unit = samples_per_unit
        # Browser bytes that make one device unit (at the device's rate).
        self.input_bytes = samples_per_unit * RATE // sample_rate * 2
        self._encoder = self._av.CodecContext.create(codec, "w")
        self._encoder.sample_rate = sample_rate
        self._encoder.layout = "mono"
        self._encoder.format = "fltp" if codec == "aac" else "s16"
        self._encoder.bit_rate = bitrate
        self._encoder.time_base = Fraction(1, sample_rate)
        self._encoder.open()
        self._to_device = self._av.AudioResampler(
            format=self._encoder.format.name, layout="mono", rate=sample_rate
        )
        self._decoder = self._av.CodecContext.create(codec, "r")
        if codec != "aac":
            self._decoder.sample_rate = sample_rate
            self._decoder.layout = "mono"
        self._to_browser = self._av.AudioResampler(format="s16", layout="mono", rate=RATE)
        self._width = 4 if codec == "aac" else 2  # bytes a sample: fltp or s16, mono
        self._pending = b""
        self._pts = 0
        self._units: deque[bytes] = deque()

    @classmethod
    def for_preset(cls, preset: Any) -> AudioCodec:
        return cls(preset.codec, preset.sample_rate, preset.samples_per_unit, preset.bitrate)

    def _frame(self, pcm: bytes, rate: int) -> Any:
        frame = self._av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
        frame.sample_rate = rate
        frame.planes[0].update(pcm)
        return frame

    def encode(self, pcm: bytes) -> None:
        """Encode ``input_bytes`` of browser PCM; finished units go to ``next_unit``."""
        frames = self._to_device.resample(self._frame(pcm, RATE))
        self._pending += b"".join(bytes(f.planes[0])[: f.samples * self._width] for f in frames)
        size = self.samples_per_unit * self._width
        while len(self._pending) >= size:
            chunk, self._pending = self._pending[:size], self._pending[size:]
            frame = self._av.AudioFrame(format=self._encoder.format.name, layout="mono", samples=self.samples_per_unit)
            frame.sample_rate = self.sample_rate
            frame.time_base = Fraction(1, self.sample_rate)
            frame.pts = self._pts
            self._pts += self.samples_per_unit
            frame.planes[0].update(chunk)
            for packet in self._encoder.encode(frame):
                payload = bytes(packet)
                if self.codec == "aac":
                    payload = adts_header(len(payload), self.sample_rate) + payload
                self._units.append(payload)

    def next_unit(self) -> bytes | None:
        return self._units.popleft() if self._units else None

    def decode(self, unit: bytes) -> bytes:
        """One unit from the device as browser PCM (empty when it holds no sound)."""
        try:
            packets = self._decoder.parse(unit) if self.codec == "aac" else [self._av.Packet(unit)]
            out = []
            for packet in packets:
                for frame in self._decoder.decode(packet):
                    for resampled in self._to_browser.resample(frame):
                        out.append(bytes(resampled.planes[0])[: resampled.samples * 2])
            return b"".join(out)
        except Exception:  # noqa: BLE001 - one broken unit must not end the call
            _LOGGER.debug("EZVIZ talk: could not decode a unit of %s bytes", len(unit))
            return b""


def _open_session(client: Any, serial: str, channel: int) -> Any:
    """The library's relay talk session, with the CP5/CPD5 inventory accepted."""
    talk = import_module("pyezvizapi.streaming.talk")
    _watch_headers()
    _watch.header = None
    session = talk.open_talk(
        client,
        route="relay",
        serial=serial,
        channel=channel,
        timeout=OPEN_TIMEOUT,
        duration_seconds=SESSION_SECONDS,
        allow_legacy_relay=True,
    )
    source = _tolerant_source(client)
    if source is not None and hasattr(session, "_source"):
        session._source = source  # noqa: SLF001
    return session


def prune_inventory(payload: dict[str, Any], serial: str) -> dict[str, Any]:
    """Narrow a talk inventory to the one device pyezvizapi 3.1.0 expects (pyEzvizApi#562).

    An indoor monitor with a door station (CP5 + CPD5, HP7) answers with both
    devices: the monitor's own row, the door station's device-level row at
    index 0 (resourceType 10, the library only accepts 0 there), its video
    row at index 1, and a TTS row for each serial. The library wants exactly
    one device. The talk key comes from the chosen channel's VTM row and the
    relay from TTS[serial], so the other rows can go.
    """
    def mine(row: Any) -> bool:
        return isinstance(row, dict) and row.get("deviceSerial") == serial

    pruned = dict(payload)
    devices = payload.get("deviceInfos")
    if isinstance(devices, list) and any(mine(row) for row in devices):
        pruned["deviceInfos"] = [row for row in devices if mine(row)]
    resources = payload.get("resourceInfos")
    if isinstance(resources, list):
        kept = [
            row
            for row in resources
            if mine(row) and not (str(row.get("localIndex")) == "0" and str(row.get("resourceType")) != "0")
        ]
        if kept:
            pruned["resourceInfos"] = kept
    tts = payload.get("TTS")
    if isinstance(tts, dict) and serial in tts:
        pruned["TTS"] = {serial: tts[serial]}
    vtm = payload.get("VTM")
    if isinstance(vtm, dict) and isinstance(pruned.get("resourceInfos"), list):
        ids = {row.get("resourceId") for row in pruned["resourceInfos"] if isinstance(row, dict)}
        pruned["VTM"] = {key: value for key, value in vtm.items() if key in ids} or vtm
    return pruned


def _tolerant_source(client: Any) -> Any | None:
    try:
        metadata = import_module("pyezvizapi.streaming.cloud._tts_metadata")
        base = metadata.TtsMetadataSource
    except (ImportError, AttributeError):
        return None

    class _Source(base):  # type: ignore[misc, valid-type]
        @staticmethod
        def _fetch_inventory(login: dict[str, Any], serial: str) -> dict[str, Any]:
            return prune_inventory(base._fetch_inventory(login, serial), serial)  # noqa: SLF001

    try:
        return _Source(client)
    except Exception:  # noqa: BLE001 - library internals changed: use its own
        return None


class TalkSession:
    """One call with a door station, run by its own thread until ``stop``.

    ``on_audio(pcm)`` gets the device's sound (16 kHz PCM16) and
    ``on_state(state, detail)`` reports "connecting", "talking" (detail: the
    codec), "renewing", "ended" or "error" (detail: a message). Both are called
    from the worker thread.
    """

    def __init__(
        self,
        client: Any,
        serial: str,
        *,
        channel: int = 1,
        on_audio: Callable[[bytes], None],
        on_state: Callable[[str, str | None], None],
        opener: Callable[[Any, str, int], Any] = _open_session,
        codec_factory: Callable[[Any], AudioCodec] = AudioCodec.for_preset,
        after: TalkSession | None = None,
    ) -> None:
        self._client = client
        self.serial = serial
        self._channel = channel
        self._on_audio = on_audio
        self._on_state = on_state
        self._opener = opener
        self._codec_factory = codec_factory
        self._after = after  # a call of the same door station that is still hanging up
        self._mic = bytearray()
        self._mic_lock = threading.Lock()
        self._stop = threading.Event()
        self._session: Any = None
        self._thread: threading.Thread | None = None
        self._timer: threading.Timer | None = None
        self._takeovers: deque[float] = deque(maxlen=MAX_TAKEOVERS)
        self.receive = True  # becomes False when the device sends no sound back
        self.muted = False
        # What went where, for the card and the log (peaks are the loudest sample, 0-32767).
        self.stats = {"mic_bytes": 0, "mic_peak": 0, "units_out": 0, "units_in": 0, "sound_bytes": 0, "sound_peak": 0}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"ezviz-talk-{self.serial}", daemon=True)
        self._thread.start()

    def feed(self, pcm: bytes) -> None:
        """Microphone audio from the browser (16 kHz PCM16 mono)."""
        if self._stop.is_set() or self.muted:
            return
        pcm = pcm[: len(pcm) - len(pcm) % 2]
        self.stats["mic_bytes"] += len(pcm)
        self.stats["mic_peak"] = max(self.stats["mic_peak"], _peak(pcm))
        with self._mic_lock:
            self._mic.extend(pcm)
            if len(self._mic) > MAX_BACKLOG:
                del self._mic[: len(self._mic) - MAX_BACKLOG]

    def stop(self) -> None:
        """Hang up: the worker leaves the session, which sends STOP to the relay.

        Cancelling at once could skip the STOP, and the door station would then
        hold the line for the old call and refuse or cut the next one. Only a
        worker that has not left within STOP_GRACE is cancelled.
        """
        if self._stop.is_set():
            return
        self._stop.set()
        if self.running:
            self._timer = threading.Timer(STOP_GRACE, self._cancel_if_running)
            self._timer.daemon = True
            self._timer.start()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def _cancel_if_running(self) -> None:
        session = self._session
        if session is not None and self.running:
            try:
                session.cancel()
            except Exception:  # noqa: BLE001
                pass

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _take_mic(self, size: int) -> bytes:
        with self._mic_lock:
            chunk = bytes(self._mic[:size])
            del self._mic[:size]
        return chunk + bytes(size - len(chunk))  # silence when the browser is behind or muted

    def _run(self) -> None:
        failures = 0
        first = True
        if self._after is not None:
            self._after.join(STOP_GRACE + 3)  # its STOP must reach the relay before our START
            self._after = None
        try:
            while not self._stop.is_set():
                self._on_state("connecting" if first else "renewing", None)
                try:
                    started = self._one_session()
                except LineBusy as err:
                    _LOGGER.debug("EZVIZ talk with %s: %s", self.serial, err)
                    self._on_state("error", str(err))
                    return
                except Exception as err:  # noqa: BLE001 - reported to the card
                    started = False
                    _LOGGER.debug("EZVIZ talk with %s failed: %s", self.serial, err, exc_info=True)
                    last_error = str(err) or type(err).__name__
                else:
                    last_error = None
                if self._stop.is_set():
                    break
                failures = 0 if started else failures + 1
                if failures >= MAX_FAILURES:
                    self._on_state("error", last_error or "The door station did not answer the talk request")
                    return
                first = False
        finally:
            self._session = None
            if self._timer is not None:
                self._timer.cancel()
            _LOGGER.debug("EZVIZ talk with %s over: %s", self.serial, self.stats)
        self._on_state("ended", None)

    def _one_session(self) -> bool:
        """Run one relay session; False when it failed to start or broke off at once."""
        session = self._opener(self._client, self.serial, self._channel)
        self._session = session
        if self._stop.is_set():
            session.cancel()
        talking_since: float | None = None
        try:
            try:
                session.__enter__()
            except Exception as err:
                header = getattr(session, "start_response_header", None)
                if header is not None and getattr(header, "status", None) == START_BUSY:
                    raise LineBusy(
                        "The door station is talking with another device (the EZVIZ app or the indoor monitor)"
                    ) from err
                raise
            with _Entered(session):
                codec = self._codec_factory(session.audio_format)
                talking_since = time.monotonic()
                self._on_state("talking", f"{codec.codec} {codec.sample_rate} Hz")
                self._exchange(session, codec, talking_since)
        except LineBusy:
            raise
        except Exception as err:
            if self._stop.is_set():
                return True
            if last_record() == LINE_TAKEN:
                now = time.monotonic()
                self._takeovers.append(now)
                if len(self._takeovers) == MAX_TAKEOVERS and now - self._takeovers[0] < TAKEOVER_WINDOW:
                    raise LineBusy(
                        "Another device took over the talk line (the EZVIZ app or the indoor monitor)"
                    ) from err
                _LOGGER.debug("EZVIZ talk: the relay closed the line of %s, reopening it", self.serial)
                return True
            if talking_since is None or time.monotonic() - talking_since < 5:
                raise
            _LOGGER.debug("EZVIZ talk with %s broke off, starting a new session", self.serial, exc_info=True)
        finally:
            self._session = None
        return True

    def _exchange(self, session: Any, codec: AudioCodec, opened: float) -> None:
        """One unit in, one unit out, until it is time for a new session."""
        renew_at = opened + RENEW_AFTER
        heard = False
        self._next_stats = time.monotonic() + STATS_EVERY
        while not self._stop.is_set() and time.monotonic() < renew_at:
            if self.receive:
                try:
                    body = session.receive_audio(timeout=RECEIVE_TIMEOUT)
                except Exception:
                    if self._stop.is_set() or heard or last_record() == LINE_TAKEN:
                        raise
                    # Nothing came back: from the next session on, only send.
                    _LOGGER.debug("EZVIZ talk: no sound from %s, sending only", self.serial)
                    self.receive = False
                    return
                if body is None:
                    return
                heard = True
                self.stats["units_in"] += 1
                if pcm := codec.decode(body):
                    self.stats["sound_bytes"] += len(pcm)
                    self.stats["sound_peak"] = max(self.stats["sound_peak"], _peak(pcm))
                    self._on_audio(pcm)
            codec.encode(self._take_mic(codec.input_bytes))
            if (unit := codec.next_unit()) is not None:
                session.send_audio(unit, timeout=RECEIVE_TIMEOUT)
                self.stats["units_out"] += 1
            if time.monotonic() >= self._next_stats:
                self._next_stats = time.monotonic() + STATS_EVERY
                self._on_state("stats", None)


class _Entered:
    """Leave an already entered session (``with`` for a session entered by hand)."""

    def __init__(self, session: Any) -> None:
        self._session = session

    def __enter__(self) -> Any:
        return self._session

    def __exit__(self, *args: object) -> None:
        self._session.__exit__(*args)
