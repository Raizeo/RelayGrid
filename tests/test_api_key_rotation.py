"""Overlapping API keys (RELAYGRID_API_KEYS) for zero-downtime rotation."""

import logging

import pytest

import app.receiver.main as receiver
from app.settings import SettingsError, get_settings, load_settings, parse_api_keys

OLD = "old-key-5b2f0c9d"
NEW = "new-key-a71e44b3"


@pytest.fixture
def keys(monkeypatch):
    """Switch the active key settings the way an operator would between restarts."""
    monkeypatch.delenv("RELAYGRID_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    get_settings.cache_clear()

    def configure(*, single: str | None = None, many: str | None = None) -> None:
        for name, value in (
            ("RELAYGRID_API_KEY", single),
            ("RELAYGRID_API_KEYS", many),
        ):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    yield configure
    get_settings.cache_clear()


def _status(client, key: str | None) -> int:
    headers = {} if key is None else {"X-API-Key": key}
    return client.get("/v1/events", headers=headers).status_code


# --- parsing -------------------------------------------------------------


def test_legacy_single_key_is_used_as_given():
    assert parse_api_keys({"RELAYGRID_API_KEY": OLD}) == (OLD,)
    assert parse_api_keys({}) == ()
    assert parse_api_keys({"RELAYGRID_API_KEY": ""}) == ()


def test_key_list_is_trimmed_and_keeps_order():
    assert parse_api_keys({"RELAYGRID_API_KEYS": f" {OLD} ,{NEW}"}) == (OLD, NEW)
    # Compose passes unset variables through as empty strings.
    assert parse_api_keys({"RELAYGRID_API_KEY": "", "RELAYGRID_API_KEYS": NEW}) == (
        NEW,
    )
    assert parse_api_keys({"RELAYGRID_API_KEYS": ""}) == ()


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"RELAYGRID_API_KEY": OLD, "RELAYGRID_API_KEYS": NEW}, "not both"),
        ({"RELAYGRID_API_KEYS": f"{OLD},,{NEW}"}, "no empty entries"),
        ({"RELAYGRID_API_KEYS": f"{OLD},"}, "no empty entries"),
        ({"RELAYGRID_API_KEYS": "   "}, "no empty entries"),
        ({"RELAYGRID_API_KEYS": f"{OLD}, {OLD} "}, "more than once"),
    ],
)
def test_invalid_key_settings_are_rejected_without_revealing_keys(env, message):
    with pytest.raises(SettingsError, match=message) as exc_info:
        parse_api_keys(env)
    text = str(exc_info.value)
    assert OLD not in text and NEW not in text
    # Nor how many keys were configured.
    assert "2" not in text and "two" not in text

    with pytest.raises(SettingsError):
        load_settings(env={"DATABASE_URL": "sqlite://", **env})


def test_settings_expose_the_active_key_set():
    settings = load_settings(
        env={"DATABASE_URL": "sqlite://", "RELAYGRID_API_KEYS": f"{OLD},{NEW}"}
    )
    assert settings.api.api_keys == (OLD, NEW)
    assert settings.api.api_key is None


# --- startup -------------------------------------------------------------


def test_startup_accepts_either_setting(keys):
    keys(single=OLD)
    receiver.validate_auth_config()
    keys(many=f"{OLD},{NEW}")
    receiver.validate_auth_config()


@pytest.mark.parametrize(
    ("single", "many", "message"),
    [
        (OLD, NEW, "not both"),
        (None, f"{OLD},,{NEW}", "no empty entries"),
        (None, f"{NEW},{NEW}", "more than once"),
    ],
)
def test_startup_rejects_conflicting_or_malformed_settings(keys, single, many, message):
    keys(single=single, many=many)
    with pytest.raises(RuntimeError, match=message) as exc_info:
        receiver.validate_auth_config()
    assert OLD not in str(exc_info.value) and NEW not in str(exc_info.value)


def test_startup_requires_a_key_unless_auth_is_disabled(keys):
    keys(many="")
    with pytest.raises(RuntimeError, match="RELAYGRID_API_KEYS"):
        receiver.validate_auth_config()


# --- requests ------------------------------------------------------------


def test_rotation_from_old_key_to_new_key(client, keys):
    keys(single=OLD)
    assert (_status(client, OLD), _status(client, NEW)) == (200, 401)

    # Transition window: both keys work while clients move over.
    keys(many=f"{OLD},{NEW}")
    assert (_status(client, OLD), _status(client, NEW)) == (200, 200)

    # Old key retired.
    keys(many=NEW)
    assert (_status(client, OLD), _status(client, NEW)) == (401, 200)


def test_missing_and_unknown_keys_keep_the_existing_401(client, keys):
    keys(many=f"{OLD},{NEW}")
    for key in (None, "", "unknown", f"{OLD},{NEW}", OLD + NEW):
        response = client.get(
            "/v1/events", headers={} if key is None else {"X-API-Key": key}
        )
        assert response.status_code == 401, key
        error = response.json()["error"]
        assert (error["code"], error["message"]) == (
            "unauthorized",
            "Invalid or missing API key",
        )
        assert OLD not in response.text and NEW not in response.text


def test_conflicting_settings_fail_closed_on_requests(client, keys):
    keys(single=OLD, many=NEW)
    assert _status(client, OLD) == 401
    assert _status(client, NEW) == 401


def test_every_key_is_compared_even_after_a_match(client, keys, monkeypatch):
    calls = []
    real = receiver.hmac.compare_digest

    def counting(a, b):
        calls.append(b)
        return real(a, b)

    monkeypatch.setattr(receiver.hmac, "compare_digest", counting)
    keys(many=f"{OLD},{NEW},third-key-09c1")

    assert _status(client, OLD) == 200
    assert len(calls) == 3


def test_system_info_reports_only_whether_auth_is_enabled(client, keys):
    keys(many=f"{OLD},{NEW}")
    response = client.get("/v1/system/info", headers={"X-API-Key": NEW})

    assert response.status_code == 200
    body = response.json()
    assert body["auth_enabled"] is True
    assert OLD not in response.text and NEW not in response.text
    assert not any("key" in field and field != "auth_enabled" for field in body)


def test_keys_never_appear_in_logs(client, keys, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    keys(many=f"{OLD},{NEW}")
    for key in (OLD, NEW, "wrong", None):
        _status(client, key)
    client.get("/v1/system/info", headers={"X-API-Key": OLD})
    keys(single=OLD, many=NEW)
    with pytest.raises(RuntimeError):
        receiver.validate_auth_config()
    _status(client, OLD)

    captured = capsys.readouterr()
    for text in (caplog.text, captured.out, captured.err):
        assert OLD not in text
        assert NEW not in text
