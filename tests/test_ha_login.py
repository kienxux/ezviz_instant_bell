"""``ezviz.login`` with the login of pyezvizapi 1.0.x and the channel-99 login of 2.x."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pyezvizapi.exceptions import EzvizAuthTokenExpired, EzvizAuthVerificationCode, PyEzvizError

from custom_components.ezviz_instant_bell import ezviz

CODE = "f" * 32


class OldClient:
    """pyezvizapi 1.0.x: ``login`` only, no token handed over."""

    made: list[OldClient] = []

    def __init__(self, username, password, region):
        self.args = (username, password, region)
        self.logins: list = []
        OldClient.made.append(self)

    def login(self, sms_code=None):
        self.logins.append(sms_code)
        return {}

    def export_token(self):
        return {"session_id": "old"}


class NewClient:
    """pyezvizapi 2.x: channel-99 login; ``answers`` are what each enable_channel99 call does."""

    made: list[NewClient] = []
    answers: list = []

    def __init__(self, username, password, region, token=None, *, feature_code=None, on_token_updated=None):
        self.token = token
        self.feature_code = feature_code
        self.on_token_updated = on_token_updated
        self.calls: list = []
        NewClient.made.append(self)

    def enable_channel99(self, sms_code=None):
        self.calls.append(sms_code)
        answer = NewClient.answers.pop(0) if NewClient.answers else None
        if isinstance(answer, Exception):
            raise answer
        return {}

    def export_token(self):
        return {"session_id": "new", "feature_code": self.feature_code}


@pytest.fixture(autouse=True)
def _reset():
    OldClient.made.clear()
    NewClient.made.clear()
    NewClient.answers = []


def login(client_class, **kwargs):
    with patch("pyezvizapi.client.EzvizClient", client_class):
        return ezviz.login(CODE, "user", "pw", "apiieu.ezvizlife.com", **kwargs)


def test_1_0_logs_in_afresh_and_gets_the_code_as_a_number():
    client = login(OldClient, sms_code="012345", token={"session_id": "ignored"})
    assert client.logins == [12345]
    assert ezviz.token_of(client) is None  # nothing to store: 1.0.x logs in afresh anyway


def test_2_x_logs_in_for_channel_99_with_the_terminal_id_and_the_token_store():
    def store(token):
        pass

    client = login(NewClient, on_token_updated=store)
    assert client.calls == [None]
    assert client.feature_code == CODE and client.on_token_updated is store and client.token is None
    assert ezviz.token_of(client) == {"session_id": "new", "feature_code": CODE}


def test_2_x_goes_on_from_the_stored_token():
    client = login(NewClient, token={"session_id": "s", "feature_code": CODE})
    assert len(NewClient.made) == 1 and client.token == {"session_id": "s", "feature_code": CODE}
    assert client.calls == [None]


def test_2_x_logs_in_afresh_when_the_stored_session_is_dead():
    NewClient.answers = [EzvizAuthTokenExpired("expired")]
    client = login(NewClient, token={"session_id": "s", "feature_code": CODE})
    assert len(NewClient.made) == 2 and client is NewClient.made[1]
    assert client.token is None and client.calls == [None]


def test_2_x_keeps_a_leading_zero_of_the_code():
    client = login(NewClient, sms_code="012345")
    assert client.calls == ["012345"]


def test_a_needed_code_carries_the_client_for_the_second_step():
    NewClient.answers = [EzvizAuthVerificationCode()]
    with pytest.raises(ezviz.NeedsCode) as caught:
        login(NewClient)
    assert caught.value.client is NewClient.made[0]


def test_the_image_check_of_terminal_protection_has_its_own_error():
    err = PyEzvizError("Image verification required before requesting an MFA code.")
    err.reason = "captcha_required"  # an EzvizLoginError of pyezvizapi 2.x
    NewClient.answers = [err]
    with pytest.raises(ezviz.NeedsCaptcha):
        login(NewClient)


def test_a_wrong_password_is_invalid_auth():
    NewClient.answers = [PyEzvizError("Incorrect Password.")]
    with pytest.raises(ezviz.InvalidAuth):
        login(NewClient)
