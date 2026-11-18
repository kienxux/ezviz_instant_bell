"""Connection to the EZVIZ cloud: push, polling, pictures and unlocking."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICES,
    CONF_DOOR_LOCK_NO,
    CONF_GATE_LOCK_NO,
    CONF_MONITOR_SERIALS,
    CONF_NAMES,
    CONF_POLL_INTERVAL,
    CONF_REGION,
    CONF_TOKEN,
    CONF_SAVE_CLIPS,
    CONF_WAKE_STREAM_MINUTES,
    CONF_DETECTION_PICTURE_DAYS,
    CONF_SAVE_DETECTION_PICTURES,
    CONF_MOTION_EVENTS,
    CONF_PERSON_EVENTS,
    CLIP_SAVE_FIRST_WAIT,
    CLIP_SAVE_GIVE_UP,
    CLIP_SETTLE,
    CLIP_SAVE_POLL,
    CLOUD_RETRY_SECONDS,
    DEFAULT_DETECTION_PICTURE_DAYS,
    DEFAULT_DOOR_LOCK_NO,
    EVENT_CLIP_SAVED,
    EVENT_PICTURE_SAVED,
    EVENT_DOOR_OPENED,
    DEFAULT_GATE_LOCK_NO,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_REGION,
    DOMAIN,
    DOORBELL_CATEGORIES,
    HISTORY_MAX_PAGES,
    HISTORY_PAGE_SIZE,
    HISTORY_PAST_TTL,
    HISTORY_PICTURE_CACHE,
    HISTORY_TODAY_TTL,
    ISSUE_CLOUD_OFFLINE,
    PICTURE_ATTEMPTS,
    PICTURE_RETRY_DELAY,
    RECORDING_ERROR_PAUSE,
    RECORDING_LIST_TTL_PAST,
    RECORDING_LIST_TTL_TODAY,
    RECORDING_MAX_PAGES,
    RECORDING_PAGE_SIZE,
    SIGNAL_ALARM_KIND,
    SIGNAL_CLIP,
    SIGNAL_EVENT,
    SIGNAL_PICTURE,
    UNLOCK_COOLDOWN,
)
from . import detection_pictures, ezviz, library, state
from .alarms import KINDS_BY_KEY, LEARNED_KEYS, detection_kind, is_detection, kinds_for, matches
from .device_api import DeviceApi
from .clips import ClipStore
from .recordings import Recording, channel_serial, clip_id, day_window, recordings_from_answer
from .visitors import CLIP_MATCH_SECONDS, clips_for_ring, ring_recording, started_by_ring
from .stream_support import StreamSupport
from .feature_code import resolve_feature_code
from .keys import key_for
from .history import HistoryItem, day_text, item_from_message, items_from_answer
from .parsing import (
    DETECTION_KINDS,
    KIND_MOTION,
    KIND_OTHER,
    KIND_PERSON,
    KIND_RING,
    MAX_EVENT_AGE,
    RING_SUBTYPE,
    BellEvent,
    EventDeduper,
    NewMessageTracker,
    event_from_message,
    event_from_push,
    is_stale,
    messages_from_answer,
    same_device,
)

_LOGGER = logging.getLogger(__name__)

# Start of an event picture the door station encrypted (Image/Video Encryption on).
ENCRYPTED_PICTURE = b"hikencodepicture"

TOKEN_SAVE_TIMEOUT = 10  # seconds a library thread waits for a new token to be stored
POLL_WARN_AFTER = 5  # consecutive poll failures before a warning is logged
RECENT_MESSAGES = 20  # list entries kept for the diagnostics


class InstantBellHub:
    """Owns the EZVIZ client for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.serials: list[str] = list(entry.data.get(CONF_DEVICES, []))
        # Names given in the EZVIZ app: of the door stations, and of their indoor monitors.
        self.names: dict[str, str] = dict(entry.data.get(CONF_NAMES, {}))
        self.monitor_names: dict[str, str] = {}
        # EZVIZ device category of each chosen device (BDoorBell for an HP7 / CP7 door station).
        self.categories: dict[str, str] = {}
        self.signal_event = SIGNAL_EVENT.format(entry_id=entry.entry_id)
        self.signal_picture = SIGNAL_PICTURE.format(entry_id=entry.entry_id)
        self.signal_clip = SIGNAL_CLIP.format(entry_id=entry.entry_id)
        self.signal_alarm_kind = SIGNAL_ALARM_KIND.format(entry_id=entry.entry_id)
        # Alarm kinds that only some door stations have, by serial, once each has reported one.
        self.alarm_kinds: dict[str, set[str]] = {}
        # The newest saved ring clip of each door station (see ``_async_save_ring_clip``).
        self.last_clip: dict[str, dict[str, Any]] = {}
        self._announced_clips: dict[str, None] = {}  # clip ids already saved and announced, oldest first
        self.push_connected = False
        # Indoor monitors that belong to each door station, by door serial.
        self.monitors: dict[str, list[str]] = {}
        self.api = DeviceApi(lambda: self._client)
        self.coordinator: Any = None  # StatusCoordinator, set by async_setup_entry
        # Live video: keys and addresses, and the stream relay of each door station.
        self.live_relays: dict[str, Any] = {}
        self.talks: dict[str, Any] = {}  # serial -> running talk.TalkSession
        self.talk_ended: dict[str, float] = {}  # serial -> monotonic time the last call ended
        self.stream_modes: dict[str, str] = {}

        self._client: Any = None
        self._mqtt: Any = None
        self._account: str = entry.data["username"]
        self._call_lock = threading.Lock()  # one request at a time on the shared session
        self.stream = StreamSupport(
            lambda: self._client,
            entry.data.get(CONF_REGION, DEFAULT_REGION),
            self._call_lock,
            on_learned=self._learned_from_thread,
        )
        # Kept on disk so that the integration starts without the cloud: the LAN
        # key and address (via ``stream``), the monitors and the model of each door station.
        self._local_store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.local.{entry.entry_id}")
        self._models: dict[str, str] = {}
        self.cloud_online = True
        self._unsub_cloud_retry: Any = None
        self._tracker = NewMessageTracker()
        # What the latest list entries were, without names or links: shown in the diagnostics.
        self.recent_messages: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._dedupe = EventDeduper()
        self._unsub_poll: Any = None
        self._polling = False
        self._poll_failures = 0
        self._last_unlock: dict[tuple[str, int], float] = {}
        self._stopping = False
        self._history: dict[tuple[str, str], tuple[float, list[HistoryItem]]] = {}
        self._history_pictures: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._recordings: dict[tuple[str, str], tuple[float, list[Recording]]] = {}
        self._recordings_pause: dict[str, float] = {}
        self.clips = ClipStore(hass, self)

    # ------------------------------------------------------------------
    # Start / stop
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Log in, start push and polling.

        If the cloud cannot be reached but this entry has run before, start
        anyway with what is stored (the local live video works) and keep
        trying to log in; the entry reloads once the cloud answers.
        """
        stored = await self._local_store.async_load() or {}
        self.stream.load_remembered(stored.get("doors"))
        self._models = {str(k): str(v) for k, v in (stored.get("models") or {}).items()}
        self.names.update({str(k): str(v) for k, v in (stored.get("names") or {}).items() if k in self.serials})
        self.monitor_names = {str(k): str(v) for k, v in (stored.get("monitor_names") or {}).items()}
        self.categories = {str(k): str(v) for k, v in (stored.get("categories") or {}).items() if k in self.serials}
        self.alarm_kinds = {
            str(k): {str(key) for key in v if key in LEARNED_KEYS}
            for k, v in (stored.get("alarm_kinds") or {}).items()
            if isinstance(v, list)
        }
        storage = Path(self.hass.config.path(".storage"))
        code = await self.hass.async_add_executor_job(resolve_feature_code, storage)
        try:
            await self.hass.async_add_executor_job(self._login, code)
        except ConfigEntryNotReady as err:
            if not self.stream.remembered:
                raise  # nothing stored yet: nothing useful can run
            self._start_without_cloud(err, stored.get("monitors"))
            return

        await self.hass.async_add_executor_job(self._start_push)
        await self._async_find_monitors()
        self._save_local()

        interval = self.entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        await self._async_poll(None)  # first list only remembers what is there
        self._unsub_poll = async_track_time_interval(
            self.hass, self._async_poll, timedelta(seconds=interval)
        )

    async def async_stop(self) -> None:
        """Stop push and polling."""
        self._stopping = True
        self._cancel_cloud_retry()
        # A reload within the delay of ``_save_local`` would otherwise start with the old data.
        await self._local_store.async_save(self._local_data())
        await self.clips.async_stop()
        for talk in list(self.talks.values()):
            talk.stop()
        self.talks.clear()
        relays = list(self.live_relays.values())
        self.live_relays.clear()
        for relay in relays:
            try:
                await relay.stop()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Stopping a stream relay failed: %s", err)
        if self._unsub_poll:
            self._unsub_poll()
            self._unsub_poll = None
        mqtt, self._mqtt = self._mqtt, None
        if mqtt is not None:
            await self.hass.async_add_executor_job(self._stop_push, mqtt)

    # ------------------------------------------------------------------
    # Without the cloud
    # ------------------------------------------------------------------

    def _start_without_cloud(self, err: Exception, monitors: Any) -> None:
        self.cloud_online = False
        if isinstance(monitors, dict):
            self.monitors = {s: [str(m) for m in monitors.get(s, [])] for s in self.serials}
        _LOGGER.warning(
            "EZVIZ cannot be reached (%s). Starting with the local connection only: the local live video "
            "works, rings, unlocking and settings come back when EZVIZ answers again",
            err,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_CLOUD_OFFLINE}_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_CLOUD_OFFLINE,
            translation_placeholders={"title": self.entry.title},
        )
        self._unsub_cloud_retry = async_track_time_interval(
            self.hass, self._async_retry_cloud, timedelta(seconds=CLOUD_RETRY_SECONDS)
        )

    async def _async_retry_cloud(self, _now: Any) -> None:
        if self._stopping or self.cloud_online:
            return
        storage = Path(self.hass.config.path(".storage"))
        try:
            code = await self.hass.async_add_executor_job(resolve_feature_code, storage)
            await self.hass.async_add_executor_job(self._login, code)
        except ConfigEntryAuthFailed:
            # The password is wrong, not the connection: stop retrying so we do
            # not keep logging in with it (EZVIZ locks an account after repeated
            # failures). Re-authenticating updates the entry and reloads it.
            self._cancel_cloud_retry()
            self.entry.async_start_reauth(self.hass)
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("EZVIZ still not reachable: %s", err)
            return
        _LOGGER.info("EZVIZ answers again; reloading to start everything")
        self.cloud_online = True
        self._cancel_cloud_retry()
        ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_CLOUD_OFFLINE}_{self.entry.entry_id}")
        self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    def _cancel_cloud_retry(self) -> None:
        if self._unsub_cloud_retry:
            self._unsub_cloud_retry()
            self._unsub_cloud_retry = None

    def is_intercom(self, serial: str) -> bool:
        """Whether a chosen device is an HP7 / CP7 style door station (with locks and a chime).

        A device whose category was never read counts as one, so that an
        update or a start without the cloud takes no entity away.
        """
        category = self.categories.get(serial)
        return not category or category in DOORBELL_CATEGORIES

    def remembered_model(self, serial: str) -> str | None:
        return self._models.get(serial)

    def remember_models(self, models: dict[str, str]) -> None:
        """Called with the models of a good status read; stored when they changed."""
        if all(self._models.get(s) == m for s, m in models.items()):
            return
        self._models.update(models)
        self._save_local()

    def _learned_from_thread(self) -> None:
        self.hass.loop.call_soon_threadsafe(self._save_local)

    def _local_data(self) -> dict[str, Any]:
        return {
            "doors": {k: dict(v) for k, v in list(self.stream.remembered.items())},
            "models": dict(self._models),
            "monitors": {k: list(v) for k, v in self.monitors.items()},
            "names": dict(self.names),
            "monitor_names": dict(self.monitor_names),
            "categories": dict(self.categories),
            "alarm_kinds": {k: sorted(v) for k, v in self.alarm_kinds.items()},
        }

    @callback
    def _save_local(self) -> None:
        self._local_store.async_delay_save(self._local_data, 5)

    @callback
    def learn_alarm_kinds(
        self, serial: str, title: Any, event_kind: str | None = None, pulse: tuple[float, dict[str, Any]] | None = None
    ) -> None:
        """Remember the model-dependent alarm kinds a door station has reported; their sensors are made then.

        ``pulse`` (time stamp and fields) is given when the alarm has just
        happened, so that the new sensor still shows it.
        """
        known = self.alarm_kinds.setdefault(serial, set())
        new = [key for key in kinds_for(title, event_kind) if key in LEARNED_KEYS and key not in known]
        if not new:
            return
        _LOGGER.debug("%s reported %s for the first time", serial, ", ".join(new))
        known.update(new)
        self._save_local()
        async_dispatcher_send(self.hass, self.signal_alarm_kind, serial, new, pulse)

    async def _async_find_monitors(self) -> None:
        """Work out which indoor monitors belong to the chosen door stations, and the current names.

        The option lists the monitors by hand; empty means: take the part of a
        composite serial (``MONITOR-DOOR``) that the account lists as a device.
        """
        try:
            devices = await self.hass.async_add_executor_job(self._list_serials)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not look for indoor monitors: %s", err)
            devices = {}
        text = str(self.entry.options.get(CONF_MONITOR_SERIALS) or "")
        manual = [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]
        if manual:
            self.monitors = {serial: list(manual) for serial in self.serials}
        else:
            self.monitors = {s: state.find_monitors(s, devices) for s in self.serials}
        # A name renamed in the EZVIZ app is taken over at the next start.
        for serial, info in devices.items():
            if serial in self.serials and info.get("category"):
                self.categories[serial] = str(info["category"])
            name = str(info.get("name") or "")
            if not name or name == serial:
                continue
            if serial in self.serials:
                self.names[serial] = name
            elif any(serial in monitors for monitors in self.monitors.values()):
                self.monitor_names[serial] = name

    def _list_serials(self) -> dict[str, Any]:
        with self._call_lock:
            return ezviz.list_devices(self._client)

    @property
    def client(self) -> Any:
        return self._client

    @property
    def call_lock(self) -> threading.Lock:
        return self._call_lock

    @property
    def door_lock_no(self) -> int:
        return int(self.entry.options.get(CONF_DOOR_LOCK_NO, DEFAULT_DOOR_LOCK_NO))

    @property
    def gate_lock_no(self) -> int:
        return int(self.entry.options.get(CONF_GATE_LOCK_NO, DEFAULT_GATE_LOCK_NO))

    def _require_cloud(self) -> None:
        if self._client is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cloud_unreachable")

    async def async_call(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a blocking call on the shared session, one at a time."""
        self._require_cloud()

        def _run() -> Any:
            with self._call_lock:
                return func(*args, **kwargs)

        return await self.hass.async_add_executor_job(_run)

    async def async_relogin(self) -> None:
        """Log in again with the stored password (an expired session otherwise stays broken).

        Push belongs to the old session, so it is stopped and started again on the new one.
        """
        storage = Path(self.hass.config.path(".storage"))
        code = await self.hass.async_add_executor_job(resolve_feature_code, storage)
        mqtt, self._mqtt = self._mqtt, None
        self.push_connected = False
        if mqtt is not None:
            await self.hass.async_add_executor_job(self._stop_push, mqtt)
        await self.hass.async_add_executor_job(self._login, code)
        await self.hass.async_add_executor_job(self._start_push)

    def _store_token(self, token: dict[str, Any]) -> None:
        """Keep a new login token in the entry (called from the library's threads).

        With pyezvizapi 2.x the next start goes on from it instead of a new
        password login, and push needs it. Waits until it is stored, as the
        library asks, but not forever: HA may be stopping.
        """

        async def _save() -> None:
            if self.entry.data.get(CONF_TOKEN) != token:
                self.hass.config_entries.async_update_entry(
                    self.entry, data={**self.entry.data, CONF_TOKEN: token}
                )

        future = asyncio.run_coroutine_threadsafe(_save(), self.hass.loop)
        try:
            future.result(timeout=TOKEN_SAVE_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - a lost token only costs a new login
            _LOGGER.debug("Storing the EZVIZ login token failed: %s", err)

    # ------------------------------------------------------------------
    # Blocking helpers (run in the executor)
    # ------------------------------------------------------------------

    def _login(self, feature_code: str) -> None:
        try:
            self._client = ezviz.login(
                feature_code,
                self._account,
                self.entry.data["password"],
                self.entry.data.get(CONF_REGION, DEFAULT_REGION),
                token=self.entry.data.get(CONF_TOKEN),
                on_token_updated=self._store_token,
            )
        except (ezviz.InvalidAuth, ezviz.NeedsCode, ezviz.NeedsCaptcha) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ezviz.CannotConnect as err:
            raise ConfigEntryNotReady(f"Cannot reach EZVIZ: {err}") from err

    def _start_push(self) -> None:
        """Start the push connection. Push is a bonus: failure only logs."""
        try:
            self._mqtt = self._client.get_mqtt_client(on_message_callback=self._on_push)
            self._mqtt.connect()
            self.push_connected = True
        except Exception as err:  # noqa: BLE001 - library raises several types
            self._mqtt = None
            _LOGGER.warning("EZVIZ push could not start, rings still work: %s", err)

    def push_diagnostics(self) -> dict[str, Any] | None:
        """State of the push worker of pyezvizapi 2.x (None with 1.0.x or without push)."""
        read = getattr(self._mqtt, "get_push_diagnostics", None)
        if read is None:
            return None
        try:
            answer = read()
        except Exception as err:  # noqa: BLE001
            return {"error": type(err).__name__}
        return dict(answer) if isinstance(answer, dict) else None

    @staticmethod
    def _stop_push(mqtt: Any) -> None:
        try:
            mqtt.stop()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Stopping EZVIZ push failed: %s", err)

    def _fetch_messages(self) -> Any:
        with self._call_lock:
            return self._client.get_device_messages_list(limit=5)

    def _download_picture(self, url: str, serial: str) -> bytes:
        """Download an event picture, decrypted with the stored key when it is encrypted.

        Left to itself, the library asks the cloud for the camera key for every
        encrypted picture, and EZVIZ mails a security code for each request.
        """
        decrypt_image = library.symbol("decrypt_image")

        with self._call_lock:
            data = self._client.download_alarm_image(url, serial, decrypt=False)
        if not data or ENCRYPTED_PICTURE not in data:
            return data
        key = key_for(self.entry.options, serial) or self.stream.get_camera_encryption_key(serial)
        if not key:
            raise HomeAssistantError("the picture is encrypted and the camera key is not known")
        return decrypt_image(data, key)

    def _do_unlock(self, serial: str, lock_no: int) -> None:
        token = getattr(self._client, "_token", None) or {}
        user_id = token.get("username") or self._account
        with self._call_lock:
            self._client.remote_unlock(serial, user_id, lock_no)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def _on_push(self, decoded: dict[str, Any]) -> None:
        """Called from the push thread."""
        if self._stopping:
            return
        event = event_from_push(decoded, dt_util.DEFAULT_TIME_ZONE)
        if event is None:
            return
        if event.kind == KIND_OTHER:
            kind = detection_kind(event.title, event.code)
            if kind in self.detection_kinds:
                event = replace(event, kind=kind)
        self.hass.loop.call_soon_threadsafe(self._handle_event, event)

    async def _async_poll(self, _now: Any) -> None:
        if self._polling or self._stopping or self._client is None:
            return
        self._polling = True
        try:
            answer = await self.hass.async_add_executor_job(self._fetch_messages)
        except Exception as err:  # noqa: BLE001
            self._poll_failures += 1
            level = logging.WARNING if self._poll_failures == POLL_WARN_AFTER else logging.DEBUG
            _LOGGER.log(level, "EZVIZ message check failed (%s in a row): %s", self._poll_failures, err)
            return
        finally:
            self._polling = False
        self._poll_failures = 0
        tz = dt_util.DEFAULT_TIME_ZONE
        messages = messages_from_answer(answer)
        self._remember_codes(messages, tz)
        for message in self._tracker.fresh(messages):
            event = event_from_message(message, tz)
            if event is not None:
                self._handle_event(event)
                continue
            item = item_from_message(message, tz)
            detection = self._detection_event(item)
            if detection is not None:
                self._handle_event(detection)
            if self.entry.options.get(CONF_SAVE_DETECTION_PICTURES):
                self._handle_detection(item)

    @property
    def detection_kinds(self) -> tuple[str, ...]:
        """Motion and person, as far as they are switched on in the options."""
        options = self.entry.options
        wanted = {KIND_MOTION: options.get(CONF_MOTION_EVENTS), KIND_PERSON: options.get(CONF_PERSON_EVENTS)}
        return tuple(kind for kind in DETECTION_KINDS if wanted[kind])

    def _serial_of(self, item: HistoryItem) -> str | None:
        # "from" is the device's name on some entries, its serial on others.
        return next(
            (s for s in self.serials if item.serial and (same_device(item.serial, s) or item.serial == self.names.get(s))),
            None,
        )

    def _detection_event(self, item: HistoryItem | None) -> BellEvent | None:
        """A motion or person event from a list entry, if that kind is switched on."""
        if item is None:
            return None
        kind = detection_kind(item.title, item.subtype, item.alarm_type)
        serial = self._serial_of(item)
        if kind not in self.detection_kinds or serial is None:
            return None
        return BellEvent(
            serial=serial,
            kind=kind,
            occurred=item.occurred,
            title=item.title,
            picture_url=item.picture_url,
            source="poll",
            code=item.subtype,
            message_id=item.message_id,
        )

    def _remember_codes(self, messages: list[dict[str, Any]], tz: Any) -> None:
        for message in reversed(messages):  # oldest first, so the oldest are dropped
            item = item_from_message(message, tz)
            if item is None or item.message_id in self.recent_messages:
                continue
            kind = detection_kind(item.title, item.subtype, item.alarm_type)
            self.recent_messages[item.message_id] = {
                "subtype": item.subtype,
                "alarm_type": item.alarm_type,
                "kind": kind,
                # Only the titles of motion and person entries: others can carry a name.
                "title": item.title if is_detection(item.title, item.subtype) else None,
            }
        while len(self.recent_messages) > RECENT_MESSAGES:
            self.recent_messages.popitem(last=False)

    @callback
    def ring_from_status(self, serial: str, alarm_name: Any, occurred: datetime, picture: Any) -> None:
        """A ring seen as the door station's latest alarm becomes a ``ring`` event too.

        Normally the message list brings the ring first. Some HP7 kits never put it
        there (#36) while the latest alarm does show it; the deduper drops the
        second of the two when both arrive.
        """
        if not matches(KINDS_BY_KEY["doorbell_ringing"], alarm_name):
            return
        self._handle_event(
            BellEvent(
                serial=serial,
                kind=KIND_RING,
                occurred=occurred,
                title=str(alarm_name),
                picture_url=picture if isinstance(picture, str) and picture.startswith("http") else None,
                source="status",
                code=RING_SUBTYPE,
            )
        )

    def _talking(self, serial: str) -> bool:
        """Whether Home Assistant has (or just had) a talk call open with this door station.

        The push of the last renewal can come a few seconds after the call ended.
        """
        if any(same_device(known, serial) for known in self.talks):
            return True
        return any(
            same_device(known, serial) and time.monotonic() - ended < 10 for known, ended in self.talk_ended.items()
        )

    @callback
    def _handle_event(self, event: BellEvent) -> None:
        if not any(same_device(event.serial, s) for s in self.serials):
            _LOGGER.debug("EZVIZ %s from %s via %s ignored: not a chosen door station", event.kind, event.serial, event.source)
            return
        now = dt_util.now()
        if is_stale(event, now):
            _LOGGER.debug("EZVIZ %s from %s via %s ignored: too old (%s)", event.kind, event.serial, event.source, event.occurred)
            return
        if event.kind == KIND_OTHER and str(event.title).strip().lower() == "answer" and self._talking(event.serial):
            # The cloud announces every talk start as "answer"; this one is our own call.
            _LOGGER.debug("EZVIZ answer from %s ignored: Home Assistant opened that call", event.serial)
            return
        if not self._dedupe.is_new(event, now):
            return
        _LOGGER.debug("EZVIZ event: %s from %s via %s", event.kind, event.serial, event.source)
        serial = next(s for s in self.serials if same_device(event.serial, s))
        stamp = event.occurred.timestamp() if event.occurred else time.time()
        fields = {"alarm_name": event.title, "alarm_time": event.occurred.isoformat() if event.occurred else None}
        self.learn_alarm_kinds(serial, event.title, event.kind, (stamp, fields))
        async_dispatcher_send(self.hass, self.signal_event, event)
        # Motion is frequent: its picture must not push the ring's out of the image entity.
        if event.picture_url and event.kind not in DETECTION_KINDS:
            self.entry.async_create_background_task(
                self.hass, self._async_load_picture(event), f"{DOMAIN}_picture"
            )
        # Open the live video now, so it shows at once when someone looks.
        minutes = int(self.entry.options.get(CONF_WAKE_STREAM_MINUTES) or 0)
        relay = self.live_relays.get(serial)
        if minutes and relay is not None and event.kind in (KIND_RING, *DETECTION_KINDS):
            relay.hold(minutes * 60)
        if event.kind == KIND_RING and self.entry.options.get(CONF_SAVE_CLIPS):
            self.entry.async_create_background_task(
                self.hass, self._async_save_ring_clip(event, serial), f"{DOMAIN}_ring_clip"
            )

    async def _async_save_ring_clip(self, event: BellEvent, serial: str) -> None:
        """Keep the SD-card recordings of a ring and tell where they are.

        The door station is still recording when the ring arrives, so the list is
        looked at every few seconds. A recording is taken as finished only when
        its end has not moved for CLIP_SETTLE seconds: the list shows the end
        late, and a CP7 extends the recording that was running when the ring
        came (#38: the list said 11:31:37 for over a minute, then 11:32:26).
        Each recording of the ring is then fetched once, at its full length,
        kept, and announced with ``ezviz_instant_bell_clip_saved``.
        """
        moment = event.occurred or dt_util.now()
        day = moment.date()
        await asyncio.sleep(CLIP_SAVE_FIRST_WAIT)
        deadline = time.monotonic() + CLIP_SAVE_GIVE_UP
        seen: dict[datetime, tuple[datetime, float]] = {}  # begin -> (end, when that end was first seen)
        saved: set[datetime] = set()
        while True:
            try:
                recordings = await self.async_recordings_day(serial, day, refresh=True)
            except HomeAssistantError:
                recordings = []
            candidates = clips_for_ring(moment, recordings)
            now = time.monotonic()
            for rec in candidates:
                if rec.begin in saved:
                    continue
                known = seen.get(rec.begin)
                if known is None or known[0] != rec.end:
                    seen[rec.begin] = (rec.end, now)  # new, or it grew: wait for it to settle
                    continue
                if now - known[1] >= CLIP_SETTLE:
                    saved.add(rec.begin)
                    await self._async_keep_ring_clip(event, serial, moment, rec, ring_clip=rec is ring_recording(moment, candidates))
            # Done when everything found is saved and the ring's own recording is among it;
            # a recording the ring starts can show up late, so without one, wait out that window.
            own = ring_recording(moment, candidates)
            late = (dt_util.now() - moment).total_seconds() > CLIP_MATCH_SECONDS + CLIP_SAVE_POLL
            finished = candidates and all(r.begin in saved for r in candidates) and (late or own is not None)
            if finished or time.monotonic() >= deadline:
                break
            await asyncio.sleep(CLIP_SAVE_POLL)
        if not saved:
            _LOGGER.debug("No finished recording found for the %s ring of %s", moment, serial)

    async def _async_keep_ring_clip(
        self, event: BellEvent, serial: str, moment: datetime, rec: Recording, *, ring_clip: bool
    ) -> None:
        wanted = clip_id(rec.begin, rec.end)
        started = f"{serial}@{rec.begin.isoformat()}"  # the same recording, however long it has grown
        if started in self._announced_clips:
            return  # an earlier ring of the same visit already saved and announced this recording
        path = await self.clips.async_save(serial, rec.begin, rec.end)
        if path is None:
            _LOGGER.debug("The clip %s of the ring at %s could not be fetched", wanted, moment)
            return
        size = await self.hass.async_add_executor_job(lambda: path.stat().st_size)
        self._announced_clips[started] = None
        while len(self._announced_clips) > 50:
            del self._announced_clips[next(iter(self._announced_clips))]
        info = {
            "serial": serial,
            "clip_id": wanted,
            "media_content_id": (
                f"media-source://{DOMAIN}/{self.entry.entry_id}/{serial}/rec/{day_text(rec.begin.date())}/{wanted}"
            ),
            "begin": rec.begin.isoformat(),
            "end": rec.end.isoformat(),
            "seconds": rec.seconds,
            "bytes": size,
            "message_id": event.message_id,
            # What the clip belongs to, so automations need not read sensors (#38).
            "event_kind": event.kind,
            "alarm_name": event.title,
            "event_time": moment.isoformat(),
            "recording_type": rec.kind or None,
            "started_by_ring": started_by_ring(moment, rec),
            # The one recording that stands for the ring: the one it started, else the one it fell into.
            "ring_clip": ring_clip,
        }
        self.last_clip[serial] = info
        async_dispatcher_send(self.hass, self.signal_clip, serial, info)
        self.hass.bus.async_fire(EVENT_CLIP_SAVED, {**info, "entry_id": self.entry.entry_id})

    async def _async_load_picture(self, event: BellEvent) -> None:
        data = await self._async_fetch_picture(event.picture_url, event.serial)
        if data:
            async_dispatcher_send(self.hass, self.signal_picture, event, data)
        else:
            _LOGGER.debug("No picture for %s event from %s", event.kind, event.serial)

    async def _async_fetch_picture(self, url: str, serial: str) -> bytes | None:
        """Download the picture, retrying: it can lag behind the event."""
        for attempt in range(PICTURE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(PICTURE_RETRY_DELAY)
            try:
                data = await self.hass.async_add_executor_job(self._download_picture, url, serial)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Picture attempt %s failed: %s", attempt + 1, err)
                continue
            if data:
                return data
        return None

    # ------------------------------------------------------------------
    # Picture on demand (a snapshot taken now)
    # ------------------------------------------------------------------

    def _relay_for(self, serial: str) -> Any | None:
        """The stream relay of a door station (matching the monitor serial too)."""
        for known, relay in self.live_relays.items():
            if known == serial or same_device(known, serial):
                return relay
        return None

    async def async_take_snapshot(self, serial: str) -> Path:
        """Grab a picture from the live video now and save it under Media.

        Local first: the picture is a frame of the live stream, taken over the
        LAN with no help from the EZVIZ cloud. Only when the live video gives
        nothing (no relay, or it cannot start) does it fall back to the latest
        picture EZVIZ took for an event. Fires ``ezviz_instant_bell_picture_saved``
        like the event pictures, so the same automations can send it on.
        """
        data: bytes | None = None
        relay = self._relay_for(serial)
        if relay is not None:
            try:
                data = await relay.still_image()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Snapshot from the live video of %s failed: %s", serial, err)
        if not data:
            # Fall back to the latest event picture, decrypted with the stored key.
            status = self.coordinator.data.get(serial) if self.coordinator and self.coordinator.data else None
            url = status.get("last_alarm_pic") if isinstance(status, dict) else None
            if url:
                data = await self._async_fetch_picture(url, serial)
        if not data:
            raise HomeAssistantError(
                "No picture: the live video gave none and there is no recent event picture."
            )
        occurred = dt_util.now()
        return await self._save_snapshot(serial, data, occurred)

    async def _save_snapshot(self, serial: str, data: bytes, occurred: datetime) -> Path:
        source, root = self.media_root()
        device = self.names.get(serial) or serial
        keep = int(self.entry.options.get(CONF_DETECTION_PICTURE_DAYS, DEFAULT_DETECTION_PICTURE_DAYS))
        title = "Snapshot"

        def _write() -> Path:
            path = detection_pictures.picture_path(root, device, occurred, title)
            detection_pictures.write_picture(path, data)
            detection_pictures.prune(path.parent.parent, dt_util.now().date(), keep)
            return path

        try:
            path = await self.hass.async_add_executor_job(_write)
        except OSError as err:
            raise HomeAssistantError(f"The snapshot could not be saved in {root}: {err}") from err
        _LOGGER.debug("Saved snapshot %s", path)
        relative = path.relative_to(root).as_posix()
        self.hass.bus.async_fire(
            EVENT_PICTURE_SAVED,
            {
                "entry_id": self.entry.entry_id,
                "serial": serial,
                "title": title,
                "occurred": occurred.isoformat(),
                "path": str(path),
                "media_content_id": f"media-source://media_source/{source}/{relative}" if source else None,
                "message_id": None,
            },
        )
        return path

    # ------------------------------------------------------------------
    # Pictures of motion and person events (Media > My media)
    # ------------------------------------------------------------------

    @callback
    def _handle_detection(self, item: HistoryItem | None) -> None:
        """Keep the picture of a new list entry about movement or a person."""
        if item is None or not item.picture_url or not is_detection(item.title, item.subtype):
            return
        serial = self._serial_of(item)
        if serial is None:
            return
        occurred = item.occurred or dt_util.now()
        if dt_util.now() - occurred > MAX_EVENT_AGE:
            return
        self.entry.async_create_background_task(
            self.hass, self._async_save_detection_picture(serial, item, occurred), f"{DOMAIN}_detection_picture"
        )

    def media_root(self) -> tuple[str | None, Path]:
        """The folder that *Media > My media* shows, and its name there (None if it is not shown)."""
        dirs = self.hass.config.media_dirs
        for key in ("local", *dirs):
            if key in dirs:
                return key, Path(dirs[key])
        return None, Path(self.hass.config.path("media"))

    async def _async_save_detection_picture(self, serial: str, item: HistoryItem, occurred: datetime) -> None:
        data = await self._async_fetch_picture(item.picture_url, serial)
        if not data:
            _LOGGER.debug("No picture for the %s entry of %s", item.title, serial)
            return
        source, root = self.media_root()
        device = self.names.get(serial) or serial
        keep = int(self.entry.options.get(CONF_DETECTION_PICTURE_DAYS, DEFAULT_DETECTION_PICTURE_DAYS))

        def _write() -> Path:
            path = detection_pictures.picture_path(root, device, occurred, item.title)
            detection_pictures.write_picture(path, data)
            detection_pictures.prune(path.parent.parent, dt_util.now().date(), keep)
            return path

        try:
            path = await self.hass.async_add_executor_job(_write)
        except OSError as err:
            _LOGGER.warning("The picture of %s could not be saved in %s: %s", item.title, root, err)
            return
        _LOGGER.debug("Saved %s", path)
        relative = path.relative_to(root).as_posix()
        self.hass.bus.async_fire(
            EVENT_PICTURE_SAVED,
            {
                "entry_id": self.entry.entry_id,
                "serial": serial,
                "title": item.title,
                "occurred": occurred.isoformat(),
                "path": str(path),
                "media_content_id": f"media-source://media_source/{source}/{relative}" if source else None,
                "message_id": item.message_id,
            },
        )

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    async def async_download_picture(self, url: str, serial: str) -> bytes | None:
        """Download a picture of an alarm (or None if EZVIZ does not give it)."""
        try:
            return await self.hass.async_add_executor_job(self._download_picture, url, serial)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Picture download failed: %s", err)
            return None

    # ------------------------------------------------------------------
    # History (Media browser)
    # ------------------------------------------------------------------

    def _fetch_history_day(self, serial: str, day: date) -> list[HistoryItem]:
        """Blocking: all list entries of one day (a few pages at most)."""
        tz = dt_util.DEFAULT_TIME_ZONE
        items: list[HistoryItem] = []
        seen: set[str] = set()
        end_time: str = ""
        for _ in range(HISTORY_MAX_PAGES):
            with self._call_lock:
                answer = self._client.get_device_messages_list(
                    serial, limit=HISTORY_PAGE_SIZE, date=day_text(day), end_time=end_time
                )
            page = items_from_answer(answer, tz)
            fresh = [i for i in page if i.message_id not in seen]
            if not fresh:
                break
            seen.update(i.message_id for i in fresh)
            items.extend(fresh)
            if len(page) < HISTORY_PAGE_SIZE:
                break
            # The list is paged by the ID of the last (oldest) entry.
            end_time = min(page, key=lambda i: i.occurred.timestamp() if i.occurred else 0).message_id
        wanted = [i for i in items if i.serial is None or same_device(i.serial, serial)]
        wanted.sort(key=lambda i: i.occurred.timestamp() if i.occurred else 0, reverse=True)
        return wanted

    async def async_history_day(self, serial: str, day: date) -> list[HistoryItem]:
        """Events of one day, newest first. Kept for a while, so that browsing is quick."""
        key = (serial, day_text(day))
        cached = self._history.get(key)
        ttl = HISTORY_TODAY_TTL if day >= dt_util.now().date() else HISTORY_PAST_TTL
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]
        try:
            items = await self.hass.async_add_executor_job(self._fetch_history_day, serial, day)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("History of %s for %s failed: %s", serial, day, err)
            if cached:
                return cached[1]
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="history_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._history[key] = (time.monotonic(), items)
        return items

    async def async_history_picture(self, serial: str, day: date, message_id: str) -> bytes | None:
        """Picture of one past event (kept in memory only)."""
        key = (serial, message_id)
        if key in self._history_pictures:
            self._history_pictures.move_to_end(key)
            return self._history_pictures[key]
        items = await self.async_history_day(serial, day)
        item = next((i for i in items if i.message_id == message_id), None)
        if item is None or not item.picture_url:
            return None
        data = await self.async_download_picture(item.picture_url, serial)
        if data:
            self._history_pictures[key] = data
            while len(self._history_pictures) > HISTORY_PICTURE_CACHE:
                self._history_pictures.popitem(last=False)
        return data

    # ------------------------------------------------------------------
    # Recordings on the SD card (Media browser)
    # ------------------------------------------------------------------

    def _fetch_recordings_day(self, serial: str, day: date) -> list[Recording]:
        """Blocking: every recording of one day (the list comes in pages of at most 50)."""
        start, stop = day_window(day)
        found: dict[Any, Recording] = {}
        channel = channel_serial(serial)
        for _ in range(RECORDING_MAX_PAGES):
            with self._call_lock:
                answer = self._client.search_records(serial, 1, channel, start, stop, size=RECORDING_PAGE_SIZE)
            page = recordings_from_answer(answer)
            fresh = [r for r in page if r.begin not in found]
            if not fresh:
                break
            found.update((r.begin, r) for r in fresh)
            if len(page) < RECORDING_PAGE_SIZE:
                break
            start = max(r.end for r in page).strftime("%Y-%m-%dT%H:%M:%S")
        return [found[key] for key in sorted(found)]

    async def async_recordings_day(self, serial: str, day: date, *, refresh: bool = False) -> list[Recording]:
        """Recordings of one day, oldest first. Kept for a while, so that browsing is quick."""
        key = (serial, day_text(day))
        cached = self._recordings.get(key)
        ttl = RECORDING_LIST_TTL_TODAY if day >= dt_util.now().date() else RECORDING_LIST_TTL_PAST
        if cached and not refresh and time.monotonic() - cached[0] < ttl:
            return cached[1]
        # After a device error the list is not asked for again for a while; a ring clip (refresh) still tries.
        if not refresh and time.monotonic() < self._recordings_pause.get(serial, 0.0):
            if cached:
                return cached[1]
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="recordings_failed",
                translation_placeholders={"error": "device error, retrying later"},
            )
        try:
            items = await self.hass.async_add_executor_job(self._fetch_recordings_day, serial, day)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Recordings of %s for %s failed: %s", serial, day, err)
            if "DEVICE_EXCEPTION" in str(err):
                self._recordings_pause[serial] = time.monotonic() + RECORDING_ERROR_PAUSE
            if cached:
                return cached[1]
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="recordings_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._recordings[key] = (time.monotonic(), items)
        return items

    async def async_terminal_names(self) -> list[str]:
        """Names of the terminals registered on the account."""

        def _read() -> list[str]:
            with self._call_lock:
                return ezviz.terminal_names(self._client)

        return await self.hass.async_add_executor_job(_read)

    async def async_unlock(self, serial: str, lock_no: int, context: Context | None = None) -> None:
        """Open one specific lock. Never falls back to another lock.

        ``context`` says who asked; a successful opening is announced with it.
        """
        self._require_cloud()
        if not self.is_intercom(serial):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_such_doorbell")
        key = (serial, lock_no)
        now = time.monotonic()
        if now - self._last_unlock.get(key, -UNLOCK_COOLDOWN) < UNLOCK_COOLDOWN:
            return  # ignore an accidental double press
        self._last_unlock[key] = now
        try:
            await self.hass.async_add_executor_job(self._do_unlock, serial, lock_no)
        except Exception as err:  # noqa: BLE001
            self._last_unlock.pop(key, None)  # a failed press must not block the retry
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unlock_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.hass.bus.async_fire(
            EVENT_DOOR_OPENED,
            {
                "serial": serial,
                "lock": "door" if lock_no == self.door_lock_no else "gate" if lock_no == self.gate_lock_no else f"lock {lock_no}",
                "lock_no": lock_no,
                "user_id": context.user_id if context else None,
            },
            context=context,
        )
