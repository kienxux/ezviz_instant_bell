"""Websocket calls of the talk card: open a call, send the microphone, get the door's sound."""

from __future__ import annotations

import base64
import binascii
import logging
import time
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .parsing import same_device
from .talk import TalkSession, available, library_has_talk

if TYPE_CHECKING:
    from .hub import InstantBellHub

_LOGGER = logging.getLogger(__name__)

MAX_CHUNK = 64 * 1024  # base64 text of one microphone chunk (about 1.5 s)


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_talk_info)
    websocket_api.async_register_command(hass, ws_talk_start)
    websocket_api.async_register_command(hass, ws_talk_audio)


def _hubs(hass: HomeAssistant) -> list[InstantBellHub]:
    from .hub import InstantBellHub

    return [
        hub
        for entry in hass.config_entries.async_entries(DOMAIN)
        if isinstance(hub := getattr(entry, "runtime_data", None), InstantBellHub)
    ]


def _doors(hass: HomeAssistant, wanted: str) -> list[tuple[InstantBellHub, str]]:
    return [
        (hub, serial)
        for hub in _hubs(hass)
        for serial in hub.serials
        if hub.is_intercom(serial) and (not wanted or serial == wanted or same_device(serial, wanted))
    ]


def unavailable_reason() -> str | None:
    """Why talk cannot work in this installation, or None."""
    if not library_has_talk():
        return "library"  # pyezvizapi older than 3.1
    if not available():
        return "pyav"
    return None


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/talk/info", vol.Optional("serial"): str})
@callback
def ws_talk_info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Whether talk works here, and the door stations it can call."""
    doors = _doors(hass, str(msg.get("serial") or "").strip())
    connection.send_result(
        msg["id"],
        {
            "unavailable": unavailable_reason(),
            "doors": [
                {"serial": serial, "name": hub.names.get(serial, serial), "busy": serial in hub.talks}
                for hub, serial in doors
            ],
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/talk/start",
        vol.Optional("serial"): str,
        # False: run the call but send no "audio" events (a check without a browser).
        vol.Optional("sound", default=True): bool,
    }
)
@callback
def ws_talk_start(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Open a call; events carry the state and the door's sound until it ends or is unsubscribed."""
    msg_id = msg["id"]
    if (reason := unavailable_reason()) is not None:
        connection.send_error(msg_id, "not_supported", f"Talk is not available here ({reason})")
        return
    doors = _doors(hass, str(msg.get("serial") or "").strip())
    if not doors:
        connection.send_error(msg_id, "not_found", "No such door station")
        return
    hub, serial = doors[0]
    previous = hub.talks.get(serial)
    if previous is not None and not previous.stopping:
        connection.send_error(msg_id, "busy", "Someone is already talking with this door station")
        return
    if hub.client is None:
        connection.send_error(msg_id, "not_connected", "The EZVIZ cloud is not connected")
        return

    def send(payload: dict[str, Any]) -> None:
        hass.loop.call_soon_threadsafe(_send_event, connection, msg_id, payload)

    def on_state(state: str, detail: str | None) -> None:
        if state in ("ended", "error"):
            hass.loop.call_soon_threadsafe(_forget, hub, serial, session)
        payload = {"state": state, "detail": detail, "receive": session.receive, "talk_id": msg_id}
        if state == "stats":
            payload = {"stats": dict(session.stats), "talk_id": msg_id}
        send(payload)

    def on_audio(pcm: bytes) -> None:
        if msg["sound"]:
            send({"audio": base64.b64encode(pcm).decode("ascii")})

    # A call that is still hanging up is waited for: its STOP must reach the relay first.
    session = TalkSession(hub.client, serial, on_audio=on_audio, on_state=on_state, after=previous)
    session.owner = (connection, msg_id)  # type: ignore[attr-defined]
    hub.talks[serial] = session

    @callback
    def unsubscribe() -> None:
        session.stop()  # stays in hub.talks until its worker has sent STOP ("ended")

    connection.subscriptions[msg_id] = unsubscribe
    connection.send_result(msg_id, {"serial": serial, "name": hub.names.get(serial, serial)})
    _LOGGER.debug("EZVIZ talk: call with %s opened", serial)
    session.start()


@callback
def _send_event(connection: websocket_api.ActiveConnection, msg_id: int, payload: dict[str, Any]) -> None:
    if msg_id in connection.subscriptions:
        connection.send_message(websocket_api.event_message(msg_id, payload))


@callback
def _forget(hub: InstantBellHub, serial: str, session: TalkSession) -> None:
    if hub.talks.get(serial) is session:
        del hub.talks[serial]
        hub.talk_ended[serial] = time.monotonic()


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/talk/audio",
        vol.Required("talk_id"): int,
        vol.Required("data"): vol.All(str, vol.Length(max=MAX_CHUNK)),
    }
)
@callback
def ws_talk_audio(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Microphone audio (base64 of 16 kHz mono PCM16) for the call opened as ``talk_id``.

    Sent many times a second, so it gets no answer.
    """
    for hub in _hubs(hass):
        for session in hub.talks.values():
            if getattr(session, "owner", None) == (connection, msg["talk_id"]):
                try:
                    session.feed(base64.b64decode(msg["data"], validate=True))
                except (binascii.Error, ValueError):
                    pass
                return
