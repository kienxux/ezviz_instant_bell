"""Finding pyezvizapi's parts in its 1.0.x and 2.x layouts, and which stored token is usable."""

import library


class OldClient:
    def login(self, sms_code=None):
        return {}


class NewClient(OldClient):
    def enable_channel99(self, sms_code=None):
        return {}


def test_channel99_is_told_by_the_client_class():
    assert library.uses_channel99(NewClient)
    assert not library.uses_channel99(OldClient)


def test_a_token_of_this_terminal_is_used():
    token = {"session_id": "s", "feature_code": "abc", "push_profile": "android"}
    assert library.usable_token(token, "abc") == token
    assert library.usable_token(token, "abc") is not token  # the library may change its copy


def test_a_token_from_1_0_without_a_terminal_id_is_used():
    # pyezvizapi 2.x moves such a login to channel 99 itself (with the password)
    assert library.usable_token({"session_id": "s"}, "abc") == {"session_id": "s"}


def test_no_session_another_terminal_or_no_token_means_a_fresh_login():
    assert library.usable_token({"session_id": "s", "feature_code": "other"}, "abc") is None
    assert library.usable_token({"session_id": None}, "abc") is None
    assert library.usable_token(None, "abc") is None
    assert library.usable_token("junk", "abc") is None


def test_every_name_has_a_place_in_each_layout():
    for name, places in library._PLACES.items():
        assert places and all(p.startswith("pyezvizapi.") for p in places), name
