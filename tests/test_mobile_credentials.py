"""Tests for the Tuya mobile-API credential fetch (no network, no secrets)."""

import asyncio
import importlib.util
import json
import os
import stat
import sys
import types
from pathlib import Path

SERVICE = (
    Path(__file__).resolve().parents[1]
    / "proscenic_q8"
    / "services"
    / "mobile_credentials.py"
)
spec = importlib.util.spec_from_file_location("mobile_credentials", SERVICE)
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


def test_extract_p2p_password_nested():
    response = {"result": {"p2pConfig": {"ices": []}, "password": "A1B2C3D4"}}
    assert mc.extract_p2p_password(response) == "a1b2c3d4"


def test_extract_p2p_password_rejects_non_hex():
    assert mc.extract_p2p_password({"password": "not-a-pw!"}) is None
    assert mc.extract_p2p_password({"result": {}}) is None


def test_extract_local_key():
    assert mc.extract_local_key({"result": {"localKey": "0123456789abcdef"}}) == (
        "0123456789abcdef"
    )
    assert mc.extract_local_key({"localKey": "short"}) is None


def _install_fake_tuya_mobile(monkeypatch, rtc_responses):
    """Stub aiohttp + tuya_mobile so fetch_credentials runs offline."""
    aiohttp = types.ModuleType("aiohttp")

    class ClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    aiohttp.ClientSession = ClientSession
    monkeypatch.setitem(sys.modules, "aiohttp", aiohttp)

    tuya_mobile = types.ModuleType("tuya_mobile")
    errors = types.ModuleType("tuya_mobile.errors")

    class TuyaMobileApiError(Exception):
        pass

    class TuyaMobileEndpointUnsupported(TuyaMobileApiError):
        pass

    errors.TuyaMobileApiError = TuyaMobileApiError
    errors.TuyaMobileEndpointUnsupported = TuyaMobileEndpointUnsupported

    class TuyaMobileApp:
        SMART_LIFE = "smart_life"

    calls = {"login": [], "calls": []}

    class FakeClient:
        @classmethod
        def for_application(cls, app, session, *, username, max_login_attempts):
            assert app == TuyaMobileApp.SMART_LIFE
            assert max_login_attempts == 1
            return cls()

        async def login_with_password(self, password, country_code):
            calls["login"].append((password, country_code))

        async def _mobile_call(self, action, version, payload):
            calls["calls"].append((action, version, payload))
            response = rtc_responses.get(action, "unsupported")
            if response == "unsupported":
                raise TuyaMobileEndpointUnsupported("unsupported action")
            return response

    tuya_mobile.TuyaMobileApp = TuyaMobileApp
    tuya_mobile.TuyaPasswordClient = FakeClient
    tuya_mobile.errors = errors
    monkeypatch.setitem(sys.modules, "tuya_mobile", tuya_mobile)
    monkeypatch.setitem(sys.modules, "tuya_mobile.errors", errors)
    return calls, errors


def test_fetch_credentials_stores_privately_and_reports_presence(
    tmp_path, monkeypatch
):
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(cred_file))
    calls, _errors = _install_fake_tuya_mobile(
        monkeypatch,
        {
            "thing.m.rtc.config.get": "unsupported",
            "smartlife.m.rtc.config.get": {
                "result": {"password": "deadbeef", "localKey": "fedcba9876543210"}
            },
        },
    )

    status = asyncio.run(
        mc.fetch_credentials(
            username="user@example.com",
            password="example-password",
            country_code="+44",
            device_id="device-123",
        )
    )

    assert calls["login"] == [("example-password", "44")]
    assert [c[0] for c in calls["calls"]] == [
        "thing.m.rtc.config.get",
        "smartlife.m.rtc.config.get",
    ]
    assert status["configured"] is True
    assert status["local_key_present"] is True
    assert status["p2p_password_present"] is True
    assert status["source_action"] == "smartlife.m.rtc.config.get"
    # Values are stored for internal use but never in the status report.
    assert "deadbeef" not in json.dumps(status)
    stored = json.loads(cred_file.read_text())
    assert stored["p2p_password"] == "deadbeef"
    assert stored["local_key"] == "fedcba9876543210"
    assert stat.S_IMODE(os.stat(cred_file).st_mode) == 0o600


def test_fetch_credentials_requires_country_code(tmp_path, monkeypatch):
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(tmp_path / "creds.json"))
    try:
        asyncio.run(
            mc.fetch_credentials(
                username="user@example.com",
                password="example-password",
                country_code="",
                device_id="device-123",
            )
        )
    except ValueError as err:
        assert "country code" in str(err)
    else:
        raise AssertionError("expected ValueError")


def test_status_when_nothing_stored(tmp_path, monkeypatch):
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    assert mc.credentials_status()["configured"] is False


def test_fetch_falls_back_to_device_get_without_seckey(tmp_path, monkeypatch):
    """A sweeper record with localKey but no secKey must still work."""
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(cred_file))
    calls, _errors = _install_fake_tuya_mobile(
        monkeypatch,
        {
            "thing.m.rtc.config.get": {"result": {"password": "deadbeef"}},
            "thing.m.device.get": {
                "result": {"devId": "device-123", "localKey": "0123456789abcdef"}
            },
        },
    )
    status = asyncio.run(
        mc.fetch_credentials(
            username="user@example.com",
            password="example-password",
            country_code="44",
            device_id="device-123",
        )
    )
    assert status["configured"] is True
    assert [c[0] for c in calls["calls"]] == [
        "thing.m.rtc.config.get",
        "smartlife.m.rtc.config.get",
        "thing.m.device.get",
    ]
    assert json.loads(cred_file.read_text())["local_key"] == "0123456789abcdef"


def test_fetch_error_reports_shapes_not_values(tmp_path, monkeypatch):
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(tmp_path / "creds.json"))
    _install_fake_tuya_mobile(
        monkeypatch,
        {
            "thing.m.rtc.config.get": {"result": {"ices": [], "token": "secret"}},
            "smartlife.m.rtc.config.get": "unsupported",
            "thing.m.device.get": {"result": {"devId": "other", "name": "x"}},
            "tuya.m.device.get": "unsupported",
        },
    )
    try:
        asyncio.run(
            mc.fetch_credentials(
                username="user@example.com",
                password="example-password",
                country_code="44",
                device_id="device-123",
            )
        )
    except RuntimeError as err:
        message = str(err)
        assert "local key" in message and "P2P password" in message
        assert "thing.m.rtc.config.get" in message
        assert "secret" not in message
    else:
        raise AssertionError("expected RuntimeError")
