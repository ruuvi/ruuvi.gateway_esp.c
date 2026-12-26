"""Offline initialized Gateway with authenticated LAN and interface-bound setup sessions."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests
from Crypto.Cipher import AES
from Crypto.PublicKey import ECC
from Crypto.Util.Padding import unpad
from requests.adapters import HTTPAdapter

from lib.config import default_config_values
from lib.gateway import GatewayCfgDesc
from lib.http_api import HttpHeader, HttpMethod
from lib.models import DutConfig
from test_support.fake_gateway import DefaultAuthGateway, FakeResponse, FakeSession, RecordedRequest

STATIC_ETH_FIELDS: tuple[str, ...] = ("eth_static_ip", "eth_netmask", "eth_gw", "eth_dns1", "eth_dns2")


class SetupAdapter(HTTPAdapter):
    """Mark an offline session as bound by the fake station. Never issue network requests."""

    def __init__(self, interface: str) -> None:
        self.interface: str = interface
        super().__init__()

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        raise AssertionError("The offline session must handle all requests")


class ScanGateway(DefaultAuthGateway):
    def __init__(self, config: DutConfig, fields: tuple[str, ...]) -> None:
        super().__init__(config)
        self.fields: dict[str, Any] = json.loads(json.dumps(default_config_values(fields)))
        self.fields.update({"mqtt_prefix": f"ruuvi/{self.dut_config.gw_mac}/", "mqtt_client_id": self.dut_config.gw_mac})
        self.mac: Any = self.dut_config.gw_mac
        self.include_mac: bool = True
        self.login_status: int | None = None
        self.fail_restore: bool = False
        self.side_effect: bool = False
        self.lose_change_response: bool = False

    def _config_response(self) -> FakeResponse:
        payload: dict[str, Any] = dict(self.fields)
        if self.include_mac:
            payload[GatewayCfgDesc.GW_MAC] = self.mac
        return FakeResponse(200, payload)

    def _auth_response(self, session: FakeSession, method: str,
                       headers: Mapping[str, str], body: Any) -> FakeResponse:
        response: FakeResponse = super()._auth_response(session, method, headers, body)
        if self.login_status is not None and method == HttpMethod.POST:
            response.status_code = self.login_status
        return response

    def _apply_config(self, body: dict[str, str]) -> None:
        super()._apply_config(body)
        # gw_cfg_json_parse_mqtt resets these on every partial POST.
        self.fields.update({
            "mqtt_data_format": body.get("mqtt_data_format", "ruuvi_raw"),
            "mqtt_prefix": body.get("mqtt_prefix") or f"ruuvi/{self.dut_config.gw_mac}/",
            "mqtt_client_id": body.get("mqtt_client_id") or self.dut_config.gw_mac,
        })
        if self.fields["scan_default"]:
            self.fields.update(default_config_values((
                "scan_default", "scan_coded_phy", "scan_1mbit_phy", "scan_2mbit_phy",
                "scan_channel_37", "scan_channel_38", "scan_channel_39",
            )))
        value: str | None = body.get("ntp_server1")
        if value is not None and not (self.fail_restore and value == "time.google.com"):
            self.fields["ntp_server1"] = value
        if self.side_effect and value == "192.0.2.20":
            self.fields["use_mqtt"] = True

    def _response_override(self, session: FakeSession, call: RecordedRequest) -> FakeResponse | None:
        if self.lose_change_response and call.method == HttpMethod.POST and call.body == {
            "ntp_server1": "192.0.2.20",
        }:
            self.lose_change_response = False
            self._apply_config(call.body)
            raise requests.Timeout("response lost after change applied")
        return super()._response_override(session, call)


class BenchGateway(ScanGateway):
    def __init__(self, config: DutConfig, fields: tuple[str, ...]) -> None:
        super().__init__(config, fields + STATIC_ETH_FIELDS)
        self.fields.update({"wifi_sta_config": {"ssid": ""}, "use_eth": True, "eth_dhcp": True, "fw_ver": "test-fw"})
        self.info: dict[str, str] = {
            "DEVICE_ID": config.gw_id, "DEVICE_ADDR": config.gw_mac, "ESP_FW": "test-fw",
            "WIFI_MAC": "02:00:00:00:00:01", "ETHERNET_MAC": "02:00:00:00:00:03",
        }
        self.interface: str = "test0"
        self.lan_calls: list[tuple[str, str, str]] = []
        self.wifi: bool = False
        self.hotspot_open: bool = False
        self.wrong_identity: bool = False
        self.wrong_recovery: bool = False
        self.unreachable_recovery_reads: int = 0
        self.expire_on_recovery: bool = False
        self.corrupt_recovery: bool = False
        self.corrupt_save: bool = False
        self.empty_saves: int = 0
        self.lost: str = ""
        self.hotspot_calls: list[tuple[str, str]] = []
        self.payload: dict[str, str] | None = None
        self.shared_key: bytes = b""

    def status(self) -> FakeResponse:
        return FakeResponse(200, {"ssid": "Test:AP" if self.wifi else None, "urc": 0,
                                  "ip": "192.0.2.12" if self.wifi else "192.0.2.10"})

    def setup_response(self, request: requests.PreparedRequest) -> FakeResponse:
        path: str = urlsplit(request.url or "").path
        method: str = request.method or ""
        body: dict[str, Any] = json.loads(request.body) if request.body else {}
        self.hotspot_calls.append((method, path))
        if method == "GET":
            if path == "/auth":
                raw: bytes = base64.b64decode(request.headers[HttpHeader.RUUVI_ECDH_PUBLIC_KEY])
                point: ECC.EccPoint = ECC.EccPoint(int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:], "big"))
                shared: ECC.EccPoint = point * int(self.server_key.d)
                self.shared_key = hashlib.sha256(int(shared.x).to_bytes(32, "big")).digest()
                return FakeResponse(200, {}, {HttpHeader.RUUVI_ECDH_PUBLIC_KEY: self.server_public_b64})
            if path == "/info.json":
                if self.wifi and self.unreachable_recovery_reads:
                    self.unreachable_recovery_reads -= 1
                    if self.expire_on_recovery:
                        self.hotspot_open = False
                    raise requests.ConnectionError("[Errno 113] No route to host")
                wrong: bool = self.wrong_identity or (self.wifi and self.wrong_recovery)
                return FakeResponse(200, {"DEVICE_ID": "other"} if wrong else dict(self.info))
            if path == "/ruuvi.json":
                return self._config_response()
            if path == "/status.json":
                return self.status()
        if method == "DELETE" and path == "/connect.json":
            return FakeResponse(200, {})
        if method != "POST":
            raise AssertionError((method, path))
        if path == "/ruuvi.json" and body.get("use_eth") is True:
            ethernet: dict[str, Any] = {"use_eth": True, "eth_dhcp": self.fields["eth_dhcp"]}
            if not ethernet["eth_dhcp"]:
                ethernet.update({key: self.fields[key] for key in STATIC_ETH_FIELDS})
            if body != ethernet:
                raise AssertionError("Ethernet settings differ from the saved profile")
            # The firmware starts from Ethernet defaults and parses static fields only without DHCP.
            self.fields.update(default_config_values(STATIC_ETH_FIELDS))
            self.fields.update(body)
        elif path == "/ruuvi.json" and request.body == b"{}":
            self.empty_saves += 1
            self.hotspot_open = False
            self._apply_config({})
            if self.corrupt_save:
                self.fields["coordinates"] = "unexpected"
        elif path == "/connect.json" and body == {"ssid": None, "password": None}:
            self.wifi = False
            if self.corrupt_recovery:
                self.fields["use_mqtt"] = True
        elif path == "/connect.json":
            if request.headers.get(HttpHeader.RUUVI_ECDH_ENCRYPTED) == "true":
                iv: bytes = base64.b64decode(body["iv"])
                encrypted: bytes = base64.b64decode(body["encrypted"])
                padded: bytes = AES.new(self.shared_key, AES.MODE_CBC, iv).decrypt(encrypted)
                self.payload = json.loads(unpad(padded, AES.block_size))
                if self.payload != {"ssid": "Test:AP", "password": "test_SECRET"}:
                    raise AssertionError("Incorrect station provisioning")
            elif body != {"ssid": "Test:AP", "password": None} or self.fields["wifi_sta_config"]["ssid"] != "Test:AP":
                raise AssertionError("Incorrect saved-profile selection")
            self.fields.update({"use_eth": False, "wifi_sta_config": {"ssid": "Test:AP"}})
            self.wifi = True
        else:
            raise AssertionError((method, path))
        if self.lost == path and (path != "/connect.json" or self.wifi):
            self.lost = ""
            raise requests.Timeout("reply lost")
        return FakeResponse(200, {})


class BenchSession(FakeSession):
    def __init__(self, gateway: BenchGateway) -> None:
        super().__init__(gateway)
        self.bench: BenchGateway = gateway

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> FakeResponse:
        url: str = request.url or ""
        if urlsplit(url).hostname == "10.10.0.1":
            adapter: requests.adapters.BaseAdapter = self.get_adapter(url)
            if (not isinstance(adapter, SetupAdapter) or adapter.interface != self.bench.interface or self.trust_env
                    or kwargs.get("allow_redirects") is not False):
                raise AssertionError("Setup request is not bound to the dedicated adapter")
            return self.bench.setup_response(request)
        self.bench.lan_calls.append((request.method or "", urlsplit(url).hostname or "", urlsplit(url).path))
        if urlsplit(url).path == "/status.json" and self.authorized:
            return self.bench.status()
        return super().send(request, **kwargs)
