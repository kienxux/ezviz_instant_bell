"""Thin wrapper around ``pyezvizapi`` used by the config flow and the hub.

All functions here block and must run in the executor.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import library
from .feature_code import apply_to_library


class CannotConnect(Exception):
    """EZVIZ could not be reached."""


class InvalidAuth(Exception):
    """Wrong account, password or verification code."""


class NeedsCaptcha(Exception):
    """EZVIZ wants an image check (Terminal Protection) that only the app can show."""


class NeedsCode(Exception):
    """EZVIZ sent a verification code that must be entered."""

    def __init__(self, client: Any) -> None:
        super().__init__("verification code required")
        self.client = client


def _classify(err: Exception) -> Exception:
    text = str(err).lower()
    if any(w in text for w in ("incorrect", "locked", "invalid", "password")):
        return InvalidAuth(str(err))
    return CannotConnect(str(err))


def login(
    feature_code: str,
    username: str,
    password: str,
    region: str,
    *,
    client: Any = None,
    sms_code: str | None = None,
    token: dict[str, Any] | None = None,
    on_token_updated: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Log in and return the client. Raises InvalidAuth, NeedsCode, NeedsCaptcha or CannotConnect.

    Pass the ``client`` carried by NeedsCode together with ``sms_code`` to finish
    a login that asked for a verification code.

    With pyezvizapi 2.x the login is the channel-99 one that push needs. It starts
    from the stored ``token`` when there is one (no new code mail), and every new
    token is handed to ``on_token_updated`` to be stored. pyezvizapi 1.0.x logs in
    afresh each time, as before.
    """
    import pyezvizapi  # noqa: F401  (loads the submodules before patching)
    from pyezvizapi.client import EzvizClient
    from pyezvizapi.exceptions import (
        EzvizAuthTokenExpired,
        EzvizAuthVerificationCode,
        HTTPError,
        InvalidURL,
        PyEzvizError,
    )

    channel99 = library.uses_channel99(EzvizClient)
    if not channel99:
        apply_to_library(feature_code)

    def new_client(start: dict[str, Any] | None) -> Any:
        if not channel99:
            return EzvizClient(username, password, region)
        return EzvizClient(
            username,
            password,
            region,
            token=start,
            feature_code=feature_code,
            on_token_updated=on_token_updated,
        )

    code: Any = sms_code
    if not channel99 and sms_code is not None:
        code = int(sms_code)  # 1.0.x wants a number
    try:
        if client is None:
            start = library.usable_token(token, feature_code) if channel99 else None
            client = new_client(start)
            if start is not None:
                try:
                    client.enable_channel99()
                except EzvizAuthTokenExpired:
                    client = new_client(None)  # the stored session is dead: log in afresh
                else:
                    return client
        if channel99:
            client.enable_channel99(sms_code=code)
        else:
            client.login(sms_code=code)
    except EzvizAuthVerificationCode as err:
        if sms_code is not None and getattr(err, "reason", "") == "verification_incorrect":
            raise InvalidAuth(str(err)) from err
        raise NeedsCode(client) from err
    except (HTTPError, InvalidURL) as err:
        raise CannotConnect(str(err) or type(err).__name__) from err
    except PyEzvizError as err:
        if getattr(err, "reason", None) in ("captcha_required", "captcha_incorrect"):
            raise NeedsCaptcha(str(err)) from err
        raise _classify(err) from err
    return client


def token_of(client: Any) -> dict[str, Any] | None:
    """The login token to store with the entry (pyezvizapi 2.x), or None (1.0.x logs in afresh)."""
    if not library.uses_channel99(type(client)):
        return None
    token = client.export_token()
    return token if isinstance(token, dict) else None


def list_devices(client: Any) -> dict[str, dict[str, str]]:
    """Return ``{serial: {"name": ..., "category": ...}}`` for the account."""
    try:
        infos = client.get_device_infos()
    except Exception as err:  # noqa: BLE001
        raise CannotConnect(str(err)) from err
    devices: dict[str, dict[str, str]] = {}
    for serial, info in (infos or {}).items():
        details = info.get("deviceInfos", {}) if isinstance(info, dict) else {}
        devices[str(serial)] = {
            "name": str(details.get("name") or serial),
            "category": str(details.get("deviceCategory") or ""),
        }
    return devices


def terminal_names(client: Any) -> list[str]:
    """Names of the terminals registered on the account."""
    answer = client.get_terminals(limit=50)
    items = answer.get("terminals", []) if isinstance(answer, dict) else []
    return [str(t.get("name") or "?") for t in items if isinstance(t, dict)]
