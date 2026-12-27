"""Find the parts of ``pyezvizapi`` we use, in its old and its new layout.

Home Assistant up to 2026.11 ships pyezvizapi 1.0.x, where everything lives
in flat modules (``pyezvizapi.stream``, ``pyezvizapi.cas`` ...). From 2026.12
it ships 2.x, where the same names moved into packages
(``pyezvizapi.streaming.cloud.protocol``, ``pyezvizapi.cloud.cas`` ...) and
push needs a channel-99 login. This module hides the move, so the rest of the
integration works with both.

Nothing here imports Home Assistant, so it can be tested on its own.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

# name -> modules to look in: the 1.0.x place, then the 2.x one.
_PLACES: dict[str, tuple[str, ...]] = {
    "EzvizCamera": ("pyezvizapi.camera", "pyezvizapi.devices.camera"),
    "open_cloud_stream": ("pyezvizapi.cloud_stream", "pyezvizapi.streaming.cloud.bootstrap"),
    "get_cloud_stream_info": ("pyezvizapi.cloud_stream", "pyezvizapi.streaming.cloud.bootstrap"),
    "EzvizCAS": ("pyezvizapi.cas", "pyezvizapi.cloud.cas"),
    "_local_sdk_endpoint_from_client": ("pyezvizapi.local_stream", "pyezvizapi.streaming.local.session"),
    "API_ENDPOINT_DEVCONFIG_BY_KEY": ("pyezvizapi.api_endpoints", "pyezvizapi.cloud.endpoints"),
    "decrypt_image": ("pyezvizapi.utils",),
    **{
        name: ("pyezvizapi.stream", "pyezvizapi.streaming.cloud.protocol")
        for name in (
            "VtmStreamClient",
            "VtmPacket",
            "VtmMessageCode",
            "VTM_HEADER_SIZE",
            "VTM_MAGIC",
            "build_stream_info_request",
            "parse_stream_info_response",
            "decrypt_hikvision_ps_video",
            "detect_hikvision_ps_video_nalu_header_size",
            "mpeg_ps_decryptable_prefix_length",
        )
    },
}


def place(name: str) -> str:
    """The module that holds ``name`` in the installed library (for tests that patch it)."""
    for module_name in reversed(_PLACES[name]):  # the 2.x place first: a stale 1.0.x file may linger
        try:
            module = import_module(module_name)
        except ImportError:
            continue
        if hasattr(module, name):
            return module_name
    raise ImportError(f"pyezvizapi has no {name} in {', '.join(_PLACES[name])}")


def symbol(name: str) -> Any:
    """``name`` from the installed library; looked up on every call, so a patch applies."""
    return getattr(import_module(place(name)), name)


def uses_channel99(client_class: Any) -> bool:
    """True for pyezvizapi 2.x and later: push needs ``enable_channel99`` and a stored token."""
    return hasattr(client_class, "enable_channel99")


def usable_token(token: Any, feature_code: str) -> dict[str, Any] | None:
    """A stored token that the client may start from, or None for a fresh login.

    The library refuses a channel-99 token issued to another terminal ID (the
    stored ID was lost, for example); a fresh login is then the way out.
    """
    if not isinstance(token, dict) or not token.get("session_id"):
        return None
    if token.get("feature_code") not in (None, feature_code):
        return None
    return dict(token)
