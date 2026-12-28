"""Tests for the read-only LAN probe (no network, no secrets)."""

import importlib.util
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "proscenic_q8"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# local_probe imports services.mobile_credentials; provide the package.
services = types.ModuleType("services")
services.__path__ = [str(ROOT / "services")]
sys.modules["services"] = services
mc = _load("services.mobile_credentials", ROOT / "services" / "mobile_credentials.py")
lp = _load("services.local_probe", ROOT / "services" / "local_probe.py")


def _store_creds(tmp_path, monkeypatch):
    cred_file = tmp_path / "creds.json"
    cred_file.write_text(json.dumps({
        "device_id": "device-123",
        "local_key": "0123456789abcdef",
        "p2p_password": "deadbeef",
    }))
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(cred_file))


def test_probe_requires_ip_and_key(tmp_path, monkeypatch):
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    try:
        lp.probe_local_session(device_id="d", device_ip="")
    except ValueError as err:
        assert "tuya_device_ip" in str(err)
    else:
        raise AssertionError("expected ValueError")
    try:
        lp.probe_local_session(device_id="d", device_ip="192.0.2.10")
    except ValueError as err:
        assert "local key" in str(err)
    else:
        raise AssertionError("expected ValueError")


def test_probe_unreachable_reports_hint(tmp_path, monkeypatch):
    _store_creds(tmp_path, monkeypatch)
    monkeypatch.setattr(
        lp, "_tcp_reachable", lambda ip: {"reachable": False, "error": "timeout"}
    )
    result = lp.probe_local_session(device_id="d", device_ip="192.0.2.10")
    assert result["tcp_6668"]["reachable"] is False
    assert "6668" in result["hint"]


def test_probe_authenticates_and_summarises(tmp_path, monkeypatch):
    _store_creds(tmp_path, monkeypatch)
    monkeypatch.setattr(
        lp, "_tcp_reachable", lambda ip: {"reachable": True, "connect_ms": 3}
    )
    tinytuya = types.ModuleType("tinytuya")
    seen_versions = []

    class FakeDevice:
        def __init__(self, dev_id, ip, key, *, version, **kwargs):
            seen_versions.append(version)
            self.version = version

        def set_socketTimeout(self, timeout):
            pass

        def status(self):
            if self.version != 3.4:
                return {"Error": "bad version"}
            return {"dps": {"1": True, "15": "charging", "101": "x" * 100}}

        def close(self):
            pass

    tinytuya.Device = FakeDevice
    monkeypatch.setitem(sys.modules, "tinytuya", tinytuya)

    result = lp.probe_local_session(
        device_id="device-123", device_ip="192.0.2.10", configured_version="3.3"
    )
    assert seen_versions == [3.3, 3.4]
    session = result["local_session"]
    assert session["authenticated"] is True
    assert session["protocol_version"] == 3.4
    assert session["datapoints"]["15"] == "charging"
    assert session["datapoints"]["101"] == "<100 chars>"
    assert "0123456789abcdef" not in json.dumps(result)
