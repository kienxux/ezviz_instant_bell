"""The parts of pyezvizapi that this integration reaches into: a library update that removes one fails here."""

import inspect

import pytest

from custom_components.ezviz_instant_bell import library
from custom_components.ezviz_instant_bell.compat import tolerate_unknown_enum_values


def test_private_client_methods_still_exist():
    from pyezvizapi.client import EzvizClient

    for name in ("_request_json", "_ensure_ok", "get_cam_key", "set_dev_config_kv", "export_token",
                 "remote_unlock", "search_records", "get_terminals", "get_device_messages_list",
                 "download_alarm_image", "get_mqtt_client", "get_device_infos", "get_dev_config", "switch_status",
                 "set_camera_defence", "do_not_disturb", "set_iot_feature", "set_video_enc"):
        assert hasattr(EzvizClient, name), name
    # pictures are fetched without the library's own decryption (it asks the cloud for the key)
    assert "decrypt" in inspect.signature(EzvizClient.download_alarm_image).parameters
    assert "_token" in EzvizClient.__init__.__code__.co_names or hasattr(EzvizClient("a", "b"), "_token")


@pytest.mark.parametrize("name", sorted(library._PLACES))
def test_library_names_still_exist(name):
    """Every name the integration looks up is found, in the 1.0.x or the 2.x layout."""
    assert library.symbol(name) is not None


def test_names_are_looked_up_on_every_call():
    """A patch of the library module applies to the integration (the tests rely on it)."""
    from unittest.mock import patch

    with patch(f"{library.place('decrypt_image')}.decrypt_image", "patched"):
        assert library.symbol("decrypt_image") == "patched"


def test_unknown_enum_numbers_become_unknown_and_known_ones_stay():
    from pyezvizapi.constants import SoundMode

    tolerate_unknown_enum_values()
    assert SoundMode(5) is SoundMode.UNKNOWN
    assert SoundMode(2) is SoundMode.SILENT
    assert tolerate_unknown_enum_values() == []  # a second call changes nothing
