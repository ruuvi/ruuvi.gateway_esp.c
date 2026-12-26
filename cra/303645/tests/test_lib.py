"""Deterministic unit tests for the shared CRA functional-test library."""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, ContextManager, Iterator, Mapping
from unittest import mock

import requests
from Crypto.PublicKey import ECC
from Crypto.PublicKey.ECC import EccKey, EccPoint
from requests.adapters import BaseAdapter, HTTPAdapter
from urllib3.response import HTTPResponse

from lib import bench_service, evidence, flash_dut, netscan, serial_dut, webresource
from lib import config as config_module
from lib.config import (
    FACTORY_RESET_MESSAGE,
    InvalidConfig,
    default_config_values,
    load_dut_config,
    load_ui_default_config,
    validate_hostname,
)
from lib.errors import (
    GatewayAuthenticationModeError,
    GatewayConnectionError,
    GatewayProtocolError,
    InvalidSetup,
    WebResourceConnectionError,
    WebResourceProtocolError,
    WebResourceRedirectError,
)
from lib.evidence import AssertionEvidence, EvidenceLog, format_utc
from lib.gateway import (
    CapturedRequest,
    EncryptedJsonEnvelope,
    GatewayApi,
    GatewayCfgDesc,
    GatewayCfgLanAuthType,
    GatewayClient,
    GatewayStorageFile,
    InteractiveAuthChallenge,
    InteractiveAuthResult,
    InteractiveChallengeRequest,
    InteractiveLoginChallenge,
    InteractiveLoginRequest,
)
from lib.http_api import (
    API_INVENTORY,
    EXPECTED_API_INVENTORY,
    ApiRoute,
    HttpHeader,
    HttpMethod,
    HttpStatus,
)
from lib.http_api import (
    GatewayApi as HttpGatewayApi,
)
from lib.models import DutConfig, ProgressReporter
from lib.webresource import PublicResourceResult, fetch_public_resource
from test_support.fake_gateway import FakeResponse

NOW: datetime = datetime(2025, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)
CONFIG: DutConfig = DutConfig(
    gw_id="00:11:22:33:44:55:66:77",
    gw_mac="AA:BB:CC:DD:EE:FF",
    gw_hostname="gateway.local",
)


class RecordingEvidence(EvidenceLog):
    def __init__(self) -> None:
        super().__init__(Path("<memory>"), io.StringIO(), NOW)
        self.entries: list[tuple[str, Any]] = []
        self.requests: list[requests.PreparedRequest] = []
        self.responses: list[requests.Response] = []

    def write(self, label: str, value: Any = "") -> None:
        self.entries.append((label, value))

    def write_http_request(self, request: requests.PreparedRequest) -> None:
        self.requests.append(request)

    def write_http_response(self, response: requests.Response) -> None:
        self.responses.append(response)


class FakeSession(requests.Session):
    def __init__(
        self,
        response: requests.Response | None = None,
        error: requests.RequestException | None = None,
    ) -> None:
        super().__init__()
        self.response: requests.Response | None = response
        self.error: requests.RequestException | None = error
        self.sent: list[tuple[requests.PreparedRequest, dict[str, Any]]] = []

    def prepare_request(self, request: requests.Request) -> requests.PreparedRequest:
        prepared: requests.PreparedRequest = request.prepare()
        return prepared

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.sent.append((request, kwargs))
        if self.error is not None:
            raise self.error
        if self.response is None:
            raise AssertionError("fake transport requires a response or an error")
        return self.response


class WebResourceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.stream: io.StringIO = io.StringIO()
        self.log: EvidenceLog = EvidenceLog(Path("<memory>"), self.stream, NOW)
        self.session: requests.Session = requests.Session()
        self.send: mock.Mock = mock.Mock()
        self.url: str = "https://public.example/policy"
        self.hosts: frozenset[str] = frozenset({"public.example", "www.public.example"})

    def fetch(self, max_redirects: int = 5, **limits: Any) -> PublicResourceResult:
        def send(request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            response: requests.Response = self.send(request, **kwargs)
            if isinstance(response, FakeResponse):
                # These fixtures already hold a complete body; mark it as cached for iter_content().
                _cached_body: bytes = response.content
            return response

        with mock.patch.object(self.session, "send", side_effect=send):
            return fetch_public_resource(
                self.url, self.log, allowed_hosts=self.hosts, connect_timeout=5, read_timeout=20,
                max_redirects=max_redirects, user_agent="offline-test", session_factory=lambda: self.session,
                **limits,
            )

    def test_fresh_request_and_complete_response_evidence(self) -> None:
        response: FakeResponse = FakeResponse(
            payload="public document", headers={"Content-Type": "text/html; charset=utf-8"},
            cookies={"visitor": "anonymous"},
        )

        def send(request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            before_send: str = self.stream.getvalue()
            self.assertIn(f"GET {self.url}", before_send)
            self.assertIn("HTTP REQUEST END", before_send)
            self.assertNotIn("HTTP RESPONSE BEGIN", before_send)
            self.assertEqual({"User-Agent": "offline-test"}, dict(request.headers))
            self.assertIsNone(request.body)
            self.assertEqual((5, 20), kwargs["timeout"])
            self.assertIs(True, kwargs["verify"])
            self.assertIs(False, kwargs["allow_redirects"])
            self.assertIs(True, kwargs["stream"])
            self.assertEqual({}, kwargs["proxies"])
            return response

        self.session.auth = ("stale", "secret")
        self.session.headers["Authorization"] = "Bearer secret"
        self.session.cookies.set("session", "secret")
        self.session.params = {"token": "secret"}
        self.session.proxies["https"] = "https://proxy.example"
        self.send.side_effect = send
        with mock.patch.object(self.session, "close", wraps=self.session.close) as close:
            close: mock.Mock
            result: PublicResourceResult = self.fetch()
        close.assert_called_once_with()
        self.assertFalse(self.session.trust_env)
        self.assertEqual(self.url, result.final_url)
        self.assertEqual("https", result.final_scheme)
        self.assertEqual("public.example", result.final_host)
        self.assertEqual(len(response.content), result.body_length)
        self.assertEqual((("visitor", "anonymous"),), result.cookies)
        self.assertEqual(tuple(response.headers.items()), result.headers)
        self.assertEqual((), result.redirects)
        self.assertTrue(result.tls_verified)
        transcript: str = self.stream.getvalue()
        self.assertIn("HTTP STATUS 200", transcript)
        self.assertIn('Cookies: {"visitor": "anonymous"}', transcript)
        self.assertIn(response.text, transcript)
        self.assertIn('"authentication_seen": false', transcript)
        self.assertIn("TLS VERIFICATION ENABLED: True", transcript)
        self.assertNotIn("secret", transcript)

    def test_environment_credentials_and_proxies_are_ignored(self) -> None:
        self.send.return_value = FakeResponse(payload="page")
        with mock.patch("requests.sessions.get_netrc_auth", side_effect=AssertionError("netrc used")), \
                mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.invalid", "REQUESTS_CA_BUNDLE": "/bad"}):
            self.fetch()
        self.assertNotIn("Authorization", self.send.call_args.args[0].headers)
        self.assertEqual({}, self.send.call_args.kwargs["proxies"])
        self.assertIs(True, self.send.call_args.kwargs["verify"])

    def test_stream_size_limit_accepts_exact_body_and_rejects_overflow(self) -> None:
        data: bytes
        for data in (b"", b"page", b"pages and more"):
            with self.subTest(data=data):
                response: requests.Response = requests.Response()
                response.status_code = 200
                raw: io.BytesIO = io.BytesIO(data)
                response.raw = raw
                self.send.return_value = response
                close: mock.Mock
                with mock.patch.object(response, "close", wraps=response.close) as close:
                    if len(data) <= 4:
                        result: PublicResourceResult = self.fetch(max_response_bytes=4)
                        self.assertEqual(len(data), result.body_length)
                        self.assertEqual(data, response.content)
                    else:
                        caught: unittest.case._AssertRaisesContext
                        with self.assertRaisesRegex(WebResourceConnectionError, "incomplete.*size limit") as caught:
                            self.fetch(max_response_bytes=4)
                        self.assertIsNone(caught.exception.observation)
                        self.assertIs(False, response._content)
                        self.assertTrue(raw.closed)
                close.assert_called_once_with()
                raw.close()

    def test_stream_deadline_stops_trickle_and_closes_response(self) -> None:
        elapsed: float = 0.0
        reads: int = 0

        def trickle(_amount: int, **_kwargs: Any) -> Iterator[bytes]:
            nonlocal elapsed, reads
            while True:
                elapsed += 0.25
                reads += 1
                yield b"x"

        chunks: Iterator[bytes] = trickle(webresource.RESPONSE_CHUNK_SIZE)
        raw: mock.Mock = mock.Mock(spec=io.BytesIO)
        raw.read.side_effect = lambda _amount: next(chunks)
        response: requests.Response = requests.Response()
        response.status_code = 200
        response.raw = raw
        self.send.return_value = response
        with self.assertRaisesRegex(WebResourceConnectionError, "incomplete.*deadline"):
            self.fetch(total_timeout=1, monotonic=lambda: elapsed)
        self.assertEqual(4, reads)
        self.assertEqual([mock.call(webresource.RESPONSE_CHUNK_SIZE)] * 4, raw.read.call_args_list)
        raw.close.assert_called_once_with()
        self.assertEqual((1, 1), self.send.call_args.kwargs["timeout"])
        self.assertNotIn("PUBLIC RESOURCE OBSERVATION", self.stream.getvalue())

    def test_stream_failure_retains_prior_redirect_and_closes_response(self) -> None:
        elapsed: float = 0.0

        def monotonic() -> float:
            return elapsed

        failure: str
        for failure in ("size", "timeout", "connection"):
            with self.subTest(failure=failure):
                elapsed = 0.0

                def stream(_amount: int, failure_kind: str = failure, **_kwargs: Any) -> Iterator[bytes]:
                    nonlocal elapsed
                    yield b"x"
                    if failure_kind == "connection":
                        raise requests.ConnectionError("lost body")
                    if failure_kind == "timeout":
                        elapsed = 2.0
                        return
                    yield b"too large"

                chunks: Iterator[bytes] = stream(webresource.RESPONSE_CHUNK_SIZE)
                raw: mock.Mock = mock.Mock(spec=io.BytesIO)
                raw.read.side_effect = lambda _amount, iterator=chunks: next(iterator, b"")
                response: requests.Response = requests.Response()
                response.status_code = 200
                response.raw = raw
                self.send.side_effect = [FakeResponse(302, headers={"Location": "/next"}), response]
                caught: unittest.case._AssertRaisesContext
                with self.assertRaises(WebResourceConnectionError) as caught:
                    self.fetch(max_response_bytes=4, total_timeout=1, monotonic=monotonic)
                self.assertEqual(302, caught.exception.observation.status)
                self.assertEqual("https://public.example/next", caught.exception.observation.redirects[0].to_url)
                if failure != "timeout":
                    raw.close.assert_called_once_with()

    def test_large_response_uses_buffered_reads(self) -> None:
        response: requests.Response = requests.Response()
        response.status_code = 200
        data: bytes = b"x" * webresource.MAX_RESPONSE_BYTES
        raw: mock.Mock = mock.Mock(spec=io.BytesIO, wraps=io.BytesIO(data))
        response.raw = raw
        self.send.return_value = response
        clock: mock.Mock = mock.Mock(return_value=0.0)
        result: PublicResourceResult = self.fetch(monotonic=clock)
        self.assertEqual(len(data), result.body_length)
        self.assertEqual(data, response.content)
        self.assertEqual(len(data) // webresource.RESPONSE_CHUNK_SIZE + 1, raw.read.call_count)
        self.assertLess(clock.call_count, 100)
        raw.close()

    def test_deadline_interrupts_buffered_socket_read_during_continuous_trickle(self) -> None:
        reader: socket.socket
        writer: socket.socket
        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.settimeout(1.0)
        writer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 65536\r\n\r\n")
        wire: http.client.HTTPResponse = http.client.HTTPResponse(reader)
        wire.begin()
        response: requests.Response = requests.Response()
        response.status_code = 200
        response.raw = HTTPResponse(body=wire, headers=dict(wire.getheaders()), preload_content=False)
        self.send.return_value = response
        stopped: threading.Event = threading.Event()
        writes: list[int] = []

        def trickle() -> None:
            end: float = time.monotonic() + 3.0
            try:
                while time.monotonic() < end and not stopped.wait(0.01):
                    writer.sendall(b"x")
                    writes.append(1)
            except OSError:
                pass  # The deadline shuts down the reader's connection.
            finally:
                writer.close()

        sender: threading.Thread = threading.Thread(target=trickle)
        sender.start()
        started: float = time.monotonic()
        try:
            with self.assertRaisesRegex(WebResourceConnectionError, "incomplete.*deadline"):
                self.fetch(total_timeout=0.15)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertGreater(len(writes), 1)
            self.assertTrue(response.raw.closed)
            self.assertIs(False, response._content)
        finally:
            stopped.set()
            sender.join(timeout=2.0)
        self.assertFalse(sender.is_alive())

    def test_stream_without_interruptible_socket_fails_and_closes(self) -> None:
        response: requests.Response = requests.Response()
        response.status_code = 200
        raw: mock.Mock = mock.Mock()
        raw.fileno.side_effect = OSError("not a socket")
        response.raw = raw
        self.send.return_value = response
        with self.assertRaisesRegex(WebResourceConnectionError, "cannot enforce"):
            self.fetch()
        raw.stream.assert_not_called()
        raw.close.assert_called_once_with()

    def test_buffered_socket_success_preserves_compression_and_cancels_watchdog(self) -> None:
        body: bytes = b"public page" * 100
        encoded: bytes = gzip.compress(body)
        reader: socket.socket
        writer: socket.socket
        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.settimeout(1.0)
        writer.sendall(
            f"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: {len(encoded)}\r\n\r\n".encode()
            + encoded,
        )
        wire: http.client.HTTPResponse = http.client.HTTPResponse(reader)
        wire.begin()
        response: requests.Response = requests.Response()
        response.status_code = 200
        response.raw = HTTPResponse(body=wire, headers=dict(wire.getheaders()), preload_content=False)
        self.send.return_value = response
        timers: list[threading.Timer] = []
        real_timer: type[threading.Timer] = threading.Timer

        def timer_factory(interval: float, callback: Callable[[], None]) -> threading.Timer:
            timer: threading.Timer = real_timer(interval, callback)
            timers.append(timer)
            return timer

        with mock.patch("lib.webresource.threading.Timer", side_effect=timer_factory):
            result: PublicResourceResult = self.fetch()
        self.assertEqual(len(body), result.body_length)
        self.assertEqual(body, response.content)
        self.assertEqual(1, len(timers))
        self.assertTrue(timers[0].finished.is_set())
        self.assertFalse(timers[0].is_alive())
        self.assertTrue(response.raw.closed)
        self.assertFalse(os.get_blocking(reader.fileno()))

    def test_transfer_deadline_is_shared_by_redirects(self) -> None:
        clock: mock.Mock = mock.Mock(side_effect=[0.0, 0.0, 0.9, 1.0])
        self.send.return_value = FakeResponse(302, headers={"Location": "/next"})
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(WebResourceConnectionError, "deadline") as caught:
            self.fetch(total_timeout=1, monotonic=clock)
        self.assertEqual(302, caught.exception.observation.status)
        self.send.assert_called_once()

    def test_invalid_transfer_limits_never_open_session(self) -> None:
        name: str
        value: Any
        values: tuple[Any, ...] = (0, -1, float("inf"), float("nan"), True, None, "1")
        for name in ("max_response_bytes", "total_timeout"):
            for value in values + ((1.5,) if name == "max_response_bytes" else ()):
                with self.subTest(name=name, value=value):
                    factory: mock.Mock = mock.Mock()
                    with self.assertRaises(InvalidSetup):
                        fetch_public_resource(
                            self.url, self.log, allowed_hosts=self.hosts, connect_timeout=5, read_timeout=20,
                            max_redirects=5, user_agent="test", session_factory=factory, **{name: value},
                        )
                    factory.assert_not_called()

    def test_all_redirect_statuses_and_exact_budget(self) -> None:
        statuses: tuple[int, ...] = (301, 302, 303, 307, 308)
        responses: list[FakeResponse] = [
            FakeResponse(status, headers={"Location": f"/hop/{index}"})
            for index, status in enumerate(statuses)
        ]
        responses.append(FakeResponse(payload="page", headers={"Content-Type": "text/html"}))
        self.send.side_effect = responses
        result: PublicResourceResult = self.fetch()
        self.assertEqual("https://public.example/hop/4", result.final_url)
        self.assertFalse(result.stopped_at_redirect)
        self.assertEqual(6, self.send.call_count)
        indexes: range = range(5)
        expected_urls: list[str] = [self.url] + [f"https://public.example/hop/{index}" for index in indexes]
        calls: list[mock._Call] = self.send.call_args_list
        actual_urls: list[str] = [call.args[0].url for call in calls]
        actual_statuses: list[int] = [hop.status for hop in result.redirects]
        self.assertEqual(list(statuses), actual_statuses)
        self.assertEqual(expected_urls, actual_urls)
        self.assertEqual(5, self.stream.getvalue().count("REDIRECT HOP:"))

    def test_protocol_relative_redirect_retains_authentication_challenge(self) -> None:
        self.send.side_effect = [
            FakeResponse(302, headers={"Location": "//www.public.example/page#section", "www-authenticate": ""}),
            FakeResponse(payload="page"),
        ]
        result: PublicResourceResult = self.fetch()
        self.assertTrue(result.authentication_seen)
        self.assertEqual("https://www.public.example/page", result.final_url)
        self.assertEqual(self.url, result.redirects[0].from_url)
        self.assertEqual(result.final_url, result.redirects[0].to_url)

    def test_forbidden_redirect_is_observed_without_following(self) -> None:
        targets: tuple[str, ...] = ("http://public.example/plain", "https://login.example/sso", "ftp://public.example/file")
        target: str
        for target in targets:
            with self.subTest(target=target):
                self.send.reset_mock()
                self.send.return_value = FakeResponse(302, headers={"Location": target})
                result: PublicResourceResult = self.fetch()
                self.assertTrue(result.stopped_at_redirect)
                self.assertEqual(self.url, result.final_url)
                self.assertEqual(target, result.redirects[0].to_url)
                self.send.assert_called_once()

    def test_loop_and_overflow_retain_observations(self) -> None:
        destinations: tuple[str, ...] = (self.url, "/another")
        destination: str
        for destination in destinations:
            with self.subTest(destination=destination):
                self.send.return_value = FakeResponse(302, headers={"Location": destination})
                caught: unittest.case._AssertRaisesContext
                with self.assertRaises(WebResourceRedirectError) as caught:
                    self.fetch(max_redirects=0 if destination == "/another" else 5)
                self.assertIsNotNone(caught.exception.observation)
                self.assertEqual(1, len(caught.exception.observation.redirects))
                self.assertIn("REDIRECT HOP:", self.stream.getvalue())

    def test_redirect_protocol_errors_log_response_first(self) -> None:
        locations: tuple[str, ...] = ("", "   ", "https://[broken", "https://user:pass@public.example/", "https://public.example:bad/")
        location: str
        for location in locations:
            with self.subTest(location=location):
                self.send.return_value = FakeResponse(302, headers={"Location": location})
                with self.assertRaises(WebResourceProtocolError):
                    self.fetch()
                self.assertIn("HTTP STATUS 302", self.stream.getvalue())

    def test_invalid_initial_urls_and_limits_never_send(self) -> None:
        urls: tuple[str, ...] = (
            "http://public.example/", "https://other.example/", "https:///no-host",
            "https://user@public.example/", "https://public.example:0/", "https://public.example/a b",
        )
        url: str
        for url in urls:
            with self.subTest(url=url):
                self.url = url
                with self.assertRaises(InvalidSetup):
                    self.fetch()
        self.url = "https://public.example/"
        factory: mock.Mock = mock.Mock(side_effect=AssertionError("invalid configuration reached transport"))
        connect: float
        read: float
        limit: int
        cases: tuple[tuple[float, float, int], ...] = ((0, 20, 5), (5, 0, 5), (float("inf"), 20, 5), (5, float("nan"), 5), (5, 20, -1))
        for connect, read, limit in cases:
            with self.subTest(connect=connect, read=read, limit=limit), self.assertRaises(InvalidSetup):
                fetch_public_resource(self.url, self.log, allowed_hosts=self.hosts, connect_timeout=connect,
                                      read_timeout=read, max_redirects=limit, user_agent="test", session_factory=factory)
        self.send.assert_not_called()
        factory.assert_not_called()

    def test_invalid_connect_and_read_timeout_types_never_open_session(self) -> None:
        name: str
        value: Any
        values: tuple[Any, ...] = (None, "5", "invalid", True, False, 1 + 2j, [], {},
                                   0, -1, float("inf"), float("-inf"), float("nan"))
        for name in ("connect_timeout", "read_timeout"):
            for value in values:
                with self.subTest(name=name, value=value):
                    timeouts: dict[str, Any] = {
                        "connect_timeout": value if name == "connect_timeout" else 5,
                        "read_timeout": value if name == "read_timeout" else 20,
                    }
                    factory: mock.Mock = mock.Mock()
                    with self.assertRaisesRegex(InvalidSetup, "timeouts must be finite and positive"):
                        fetch_public_resource(
                            self.url, self.log, allowed_hosts=self.hosts, max_redirects=5,
                            user_agent="test", session_factory=factory, **timeouts,
                        )
                    factory.assert_not_called()

    def assert_safe_url_diagnostic(self, error: WebResourceProtocolError, reason: str,
                                   secrets: tuple[str, ...]) -> None:
        self.assertIn(reason, str(error))
        start: int = self.stream.tell()
        self.log.exception(error)
        traceback_text: str = self.stream.getvalue()[start:]
        self.assertIn("WebResourceProtocolError", traceback_text)
        self.assertIn("Traceback", traceback_text)
        secret: str
        for secret in secrets:
            self.assertNotIn(secret, str(error))
            self.assertNotIn(secret, repr(error))
            self.assertNotIn(secret, traceback_text)

    def test_initial_url_errors_do_not_expose_userinfo_in_diagnostics(self) -> None:
        username: str = "private-user"
        password: str = "private-password"
        authority: str
        reason: str
        for authority, reason in (
            (f"{username}:{password}@public.example", "userinfo is not allowed"),
            (f"{username}@public.example", "userinfo is not allowed"),
            (f":{password}@public.example", "userinfo is not allowed"),
            (f"{username}:{password}@[::1]", "userinfo is not allowed"),
            (f"{username}:{password}@public.example:bad", "userinfo is not allowed"),
            (f"{username}:{password}@[broken", "malformed authority or host"),
            (f"{username}:{password}@public.example\uff0fhidden", "malformed authority or host"),
        ):
            with self.subTest(reason=reason):
                url: str = f"https://{authority}/"
                factory: mock.Mock = mock.Mock()
                try:
                    fetch_public_resource(
                        url, self.log, allowed_hosts=self.hosts, connect_timeout=5, read_timeout=20,
                        max_redirects=5, user_agent="test", session_factory=factory,
                    )
                except WebResourceProtocolError as error:
                    error: WebResourceProtocolError
                    self.assert_safe_url_diagnostic(error, reason, (username, password, url))
                    self.assertIsNone(error.observation)
                else:
                    self.fail("URL with userinfo was accepted")
                factory.assert_not_called()

    def test_redirect_errors_do_not_expose_userinfo_in_diagnostics(self) -> None:
        username: str = "private-user"
        password: str = "private-password"
        target: str
        reason: str
        for target, reason in (
            (f"https://{username}:{password}@public.example/next", "userinfo is not allowed"),
            (f"//{username}:{password}@public.example/next", "userinfo is not allowed"),
            (f"https://{username}:{password}@[broken/", "invalid URL syntax"),
            (f"https://{username}:{password}@public.example\uff0fhidden/", "invalid URL syntax"),
        ):
            with self.subTest(reason=reason):
                self.send.reset_mock()
                self.send.return_value = FakeResponse(302, headers={"Location": target})
                close: mock.Mock
                with mock.patch.object(self.session, "close") as close:
                    try:
                        self.fetch()
                    except WebResourceProtocolError as error:
                        error: WebResourceProtocolError
                        self.assert_safe_url_diagnostic(error, reason, (username, password, target))
                        if error.observation is None:
                            self.fail("redirect failure lost its response observation")
                        self.assertEqual(self.url, error.observation.final_url)
                        self.assertEqual(302, error.observation.status)
                        self.assertEqual(target, dict(error.observation.headers)["Location"])
                    else:
                        self.fail("redirect with userinfo was accepted")
                self.send.assert_called_once()
                close.assert_called_once_with()

    def test_url_errors_explain_invalid_host_port_and_whitespace_without_raw_url(self) -> None:
        url: str
        reason: str
        for url, reason in (
            ("https:///no-host", "host is required"),
            ("https://public.example:private-password/", "invalid port"),
            ("https://public.example:65536/", "invalid port"),
            ("https://public.example:0/", "port must be positive"),
            ("https://public.example/a b", "whitespace is not allowed"),
        ):
            with self.subTest(reason=reason):
                self.url = url
                try:
                    self.fetch()
                except WebResourceProtocolError as error:
                    error: WebResourceProtocolError
                    self.assert_safe_url_diagnostic(error, reason, (url, "private-password"))
                else:
                    self.fail("invalid URL was accepted")
        self.send.assert_not_called()

    def test_transport_failures_are_typed_and_close_session(self) -> None:
        errors: tuple[requests.RequestException, ...] = (
            requests.ConnectionError("DNS lookup failed"), requests.ConnectionError("connection refused"),
            requests.exceptions.SSLError("certificate verification failed"), requests.ConnectTimeout("connect"),
            requests.ReadTimeout("read"), requests.exceptions.ChunkedEncodingError("incomplete body"),
        )
        error: requests.RequestException
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.send.side_effect = error
                caught: unittest.case._AssertRaisesContext
                close: mock.Mock
                with mock.patch.object(self.session, "close") as close, \
                        self.assertRaises(WebResourceConnectionError) as caught:
                    self.fetch()
                close.assert_called_once_with()
                self.assertIs(error, caught.exception.__cause__)
                self.assertIsNone(caught.exception.observation)
                self.assertIn("HTTP REQUEST END", self.stream.getvalue())

    def test_invalid_redirect_limits_never_open_session(self) -> None:
        # Deliberately malformed values at the public API boundary.
        limit: Any
        for limit in (float("nan"), float("inf"), float("-inf"), -1, 1.5, 1.0, True, False, "1", None):
            with self.subTest(limit=limit):
                factory: mock.Mock = mock.Mock()
                with self.assertRaisesRegex(InvalidSetup, "redirect limit a non-negative integer"):
                    fetch_public_resource(
                        self.url, self.log, allowed_hosts=self.hosts, connect_timeout=5, read_timeout=20,
                        max_redirects=limit, user_agent="test", session_factory=factory,
                    )
                factory.assert_not_called()

    def test_zero_redirect_limit_allows_initial_response_only(self) -> None:
        self.send.return_value = FakeResponse(payload="page")
        self.assertEqual(200, self.fetch(max_redirects=0).status)
        self.send.assert_called_once()
        self.send.reset_mock()
        self.send.return_value = FakeResponse(302, headers={"Location": "/another"})
        with self.assertRaises(WebResourceRedirectError):
            self.fetch(max_redirects=0)
        self.send.assert_called_once()

    def test_transport_failure_preserves_prior_challenge_and_redirect(self) -> None:
        self.send.side_effect = [
            FakeResponse(302, headers={"Location": "/next", "WWW-Authenticate": "Basic realm=private"}),
            requests.ReadTimeout("read"),
        ]
        caught: unittest.case._AssertRaisesContext
        with self.assertRaises(WebResourceConnectionError) as caught:
            self.fetch()
        result: PublicResourceResult = caught.exception.observation
        self.assertTrue(result.authentication_seen)
        self.assertEqual("https://public.example/next", result.redirects[0].to_url)
        self.assertEqual(2, self.send.call_count)


class ConfigTestCase(unittest.TestCase):
    def test_factory_reset_guidance_uses_completion_signal_not_a_time_threshold(self) -> None:
        self.assertIn("200 ms and off for 200 ms", FACTORY_RESET_MESSAGE)
        self.assertIn("normally about 11 seconds", FACTORY_RESET_MESSAGE)
        self.assertIn("Release only after this completion signal", FACTORY_RESET_MESSAGE)
        self.assertIn("Back up needed settings first", FACTORY_RESET_MESSAGE)
        self.assertIn("do not assume erasure succeeded", FACTORY_RESET_MESSAGE)
        self.assertNotIn("longer than", FACTORY_RESET_MESSAGE)
        self.assertIn(
            "Release only after this completion signal; the Gateway restarts again and opens its "
            "configuration hotspot.",
            FACTORY_RESET_MESSAGE,
        )

    def test_load_ui_defaults_and_select_values(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / "defaults.json"
            path.write_text('{"beta": 2, "alpha": 1}', encoding="utf-8")
            self.assertEqual({"beta": 2, "alpha": 1}, load_ui_default_config(path))
            self.assertEqual({"alpha": 1}, default_config_values(["alpha"], path))

    def test_repository_ui_defaults_do_not_expose_authentication_secrets(self) -> None:
        defaults: dict[str, Any] = load_ui_default_config()
        self.assertNotIn(GatewayCfgDesc.LAN_AUTH_API_KEY, defaults)
        self.assertNotIn(GatewayCfgDesc.LAN_AUTH_API_KEY_RW, defaults)
        self.assertIs(False, defaults[GatewayCfgDesc.LAN_AUTH_API_KEY_USE])
        self.assertIs(False, defaults[GatewayCfgDesc.LAN_AUTH_API_KEY_RW_USE])
        self.assertNotIn("password", defaults["wifi_sta_config"])
        self.assertNotIn("password", defaults["wifi_ap_config"])
        self.assertNotIn("mqtt_pass", defaults)

    def test_defaults_search_prefers_repository_then_script_sibling(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            root: Path = Path(directory)
            repository: Path = root / "repository.json"
            portable: Path = root / "scripts" / "gw_cfg_default_gen_ui.json"
            portable.parent.mkdir()
            portable.write_text('{"source": "portable"}', encoding="utf-8")
            with mock.patch.object(config_module, "DEFAULT_GATEWAY_UI_CONFIG_PATH", repository), \
                    mock.patch.object(config_module, "PORTABLE_GATEWAY_UI_CONFIG_PATH", portable):
                self.assertEqual({"source": "portable"}, default_config_values(["source"]))
                repository.write_text('{"source": "repository"}', encoding="utf-8")
                self.assertEqual({"source": "repository"}, load_ui_default_config())
                self.assertEqual({"source": "portable"}, load_ui_default_config(portable))
                repository.write_text("{", encoding="utf-8")
                with self.assertRaisesRegex(InvalidConfig, "cannot read default gateway configuration"):
                    load_ui_default_config()
                repository.unlink()
                portable.write_text("[]", encoding="utf-8")
                with self.assertRaisesRegex(InvalidConfig, "must contain an object"):
                    load_ui_default_config()
                portable.unlink()
                with self.assertRaisesRegex(InvalidConfig, "Copy gw_cfg_default/gw_cfg_default_gen_ui.json"):
                    load_ui_default_config()

    def test_default_config_rejects_unreadable_malformed_and_non_object_files(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            root: Path = Path(directory)
            cases: tuple[tuple[Path, str], ...] = (
                (root / "missing.json", "cannot read default gateway configuration"),
                (root / "malformed.json", "cannot read default gateway configuration"),
                (root / "array.json", "must contain an object"),
            )
            cases[1][0].write_text("{", encoding="utf-8")
            cases[2][0].write_text("[]", encoding="utf-8")
            path: Path
            message: str
            for path, message in cases:
                with self.subTest(path=path.name), self.assertRaisesRegex(InvalidConfig, message):
                    load_ui_default_config(path)

    def test_default_config_reports_all_missing_fields_in_sorted_order(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / "defaults.json"
            path.write_text('{"present": true}', encoding="utf-8")
            with self.assertRaisesRegex(InvalidConfig, r"missing_a, missing_z"):
                default_config_values(["missing_z", "present", "missing_a"], path)

    def test_validate_hostname_accepts_dns_ipv4_and_ipv6(self) -> None:
        hostname: str
        for hostname in ("gateway.local", "gateway.example.", "192.0.2.10", "2001:db8::1"):
            with self.subTest(hostname=hostname):
                validate_hostname(hostname)

    def test_validate_hostname_rejects_unsafe_or_invalid_values(self) -> None:
        hostname: str
        for hostname in (
            "",
            " gateway.local",
            "gateway local",
            "http://gateway.local",
            "gateway.local/path",
            "gateway.local:8080",
            "-gateway.local",
        ):
            with self.subTest(hostname=hostname), self.assertRaises(InvalidConfig):
                validate_hostname(hostname)

    def test_load_dut_config_accepts_comments_spacing_and_ipv6(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / ".env"
            path.write_text(
                "# local DUT\ngw_id = 00:11:22:33:44:55:66:77\ngw_mac=AA:BB:CC:DD:EE:FF\ngw_hostname = 2001:db8::1\n",
                encoding="utf-8",
            )
            config: DutConfig = load_dut_config(path)
            self.assertEqual("http://[2001:db8::1]", config.base_url)
            self.assertIsNone(config.gw_fw)
            self.assertIsNone(config.wifi_ssid)
            self.assertIsNone(config.wifi_password)

    def test_wifi_credentials_are_optional_paired_literal_values(self) -> None:
        valid: str = "gw_id=00:11:22:33:44:55:66:77\ngw_mac=AA:BB:CC:DD:EE:FF\ngw_hostname=gateway.local\n"
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / ".env"
            path.write_text(valid + "wifi_ssid= My #test=AP \nwifi_password= #p=12345678 \n", encoding="utf-8")
            config: DutConfig = load_dut_config(path)
            self.assertEqual(" My #test=AP ", config.wifi_ssid)
            self.assertEqual(" #p=12345678 ", config.wifi_password)
            self.assertNotIn(config.wifi_password, repr(config))
            path.write_text(valid + f"wifi_ssid={'é' * 16}\nwifi_password={'a' * 63}\n", encoding="utf-8")
            self.assertEqual("é" * 16, load_dut_config(path).wifi_ssid)

    def test_wifi_credentials_reject_incomplete_or_invalid_values_without_disclosure(self) -> None:
        valid: str = "gw_id=00:11:22:33:44:55:66:77\ngw_mac=AA:BB:CC:DD:EE:FF\ngw_hostname=gateway.local\n"
        cases: tuple[str, ...] = (
            "wifi_ssid=Test", "wifi_password=secret123",
            "wifi_ssid=\nwifi_password=secret123", "wifi_ssid=Test\nwifi_password=",
            "wifi_ssid=Test\nwifi_password=short", f"wifi_ssid={'é' * 17}\nwifi_password=secret123",
            f"wifi_ssid=Test\nwifi_password={'a' * 64}", "wifi_ssid=Test\nwifi_password=secret\0abc",
            "wifi_ssid=Te\0st\nwifi_password=secret123", "wifi_ssid=Test\nwifi_password=secret123\nwifi_ssid=Other",
        )
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / ".env"
            case: str
            for case in cases:
                with self.subTest(case=case):
                    path.write_text(valid + case + "\n", encoding="utf-8")
                    raised: unittest.case._AssertRaisesContext
                    with self.assertRaises(InvalidConfig) as raised:
                        load_dut_config(path)
                    self.assertNotIn("secret123", str(raised.exception))

    def test_load_dut_config_accepts_optional_firmware_version(self) -> None:
        valid: str = "gw_id=00:11:22:33:44:55:66:77\ngw_mac=AA:BB:CC:DD:EE:FF\ngw_hostname=gateway.local\n"
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / ".env"
            version: str
            for version in ("v1.17.5-dev", "v12.34.56-prod"):
                path.write_text(valid + f"gw_fw = {version}\n", encoding="utf-8")
                self.assertEqual(version, load_dut_config(path).gw_fw)
            path.write_text(valid + "gw_fw=\n", encoding="utf-8")
            self.assertIsNone(load_dut_config(path).gw_fw)

    def test_firmware_version_rejects_non_ascii_digits_in_each_component(self) -> None:
        valid: str = "gw_id=00:11:22:33:44:55:66:77\ngw_mac=AA:BB:CC:DD:EE:FF\ngw_hostname=gateway.local\n"
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / ".env"
            version: str
            for version in ("v١.١.١-dev", "v１.2.3-prod", "v1.٢.3-dev", "v1.2.３-prod"):
                with self.subTest(version=version):
                    path.write_text(valid + f"gw_fw={version}\n", encoding="utf-8")
                    with self.assertRaisesRegex(InvalidConfig, "gw_fw must look like"):
                        load_dut_config(path)

    def test_load_dut_config_rejects_each_invalid_env_shape(self) -> None:
        valid: str = "gw_id=00:11:22:33:44:55:66:77\ngw_mac=AA:BB:CC:DD:EE:FF\ngw_hostname=gateway.local\n"
        cases: dict[str, str] = {
            "missing": valid.replace("gw_mac=AA:BB:CC:DD:EE:FF\n", ""),
            "unknown": valid + "extra=value\n",
            "duplicate": valid + "gw_hostname=other.local\n",
            "duplicate firmware version": valid + "gw_fw=v1.17.5-dev\ngw_fw=v1.17.5-prod\n",
            "invalid firmware version": valid + "gw_fw=1.17.5-dev\n",
            "malformed": valid + "no-separator\n",
            "gateway id": valid.replace("00:11:22:33:44:55:66:77", "invalid"),
            "gateway mac": valid.replace("AA:BB:CC:DD:EE:FF", "invalid"),
            "shell-shaped value": valid.replace(
                "00:11:22:33:44:55:66:77",
                "$(touch /tmp/never-run)",
            ),
        }
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            path: Path = Path(directory) / ".env"
            name: str
            content: str
            for name, content in cases.items():
                with self.subTest(case=name):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(InvalidConfig):
                        load_dut_config(path)


class ModelsAndApiTestCase(unittest.TestCase):
    def test_tls_storage_descriptors_cover_all_firmware_certificate_files(self) -> None:
        self.assertEqual(
            ("http_cli_cert", "http_cli_key", "http_srv_cert",
             "mqtt_cli_cert", "mqtt_cli_key", "mqtt_srv_cert",
             "stat_cli_cert", "stat_cli_key", "stat_srv_cert",
             "rcfg_cli_cert", "rcfg_cli_key", "rcfg_srv_cert"),
            (GatewayStorageFile.HTTP_CLI_CERT, GatewayStorageFile.HTTP_CLI_KEY, GatewayStorageFile.HTTP_SRV_CERT,
             GatewayStorageFile.MQTT_CLI_CERT, GatewayStorageFile.MQTT_CLI_KEY, GatewayStorageFile.MQTT_SRV_CERT,
             GatewayStorageFile.STAT_CLI_CERT, GatewayStorageFile.STAT_CLI_KEY, GatewayStorageFile.STAT_SRV_CERT,
             GatewayStorageFile.RCFG_CLI_CERT, GatewayStorageFile.RCFG_CLI_KEY, GatewayStorageFile.RCFG_SRV_CERT),
        )

    def test_http_status_covers_documented_firmware_responses(self) -> None:
        self.assertEqual(
            (200, 302, 400, 401, 403, 404, 409, 500, 502, 503, 504),
            (HttpStatus.C_200_OK, HttpStatus.C_302_FOUND, HttpStatus.C_400_BAD_REQUEST,
             HttpStatus.C_401_UNAUTHORIZED, HttpStatus.C_403_FORBIDDEN, HttpStatus.C_404_NOT_FOUND,
             HttpStatus.C_409_CONFLICT, HttpStatus.C_500_INTERNAL_SERVER_ERROR,
             HttpStatus.C_502_BAD_GATEWAY, HttpStatus.C_503_SERVICE_UNAVAILABLE,
             HttpStatus.C_504_GATEWAY_TIMEOUT),
        )

    def test_base_url_formats_dns_ipv4_and_ipv6(self) -> None:
        self.assertEqual("http://gateway.local", CONFIG.base_url)
        self.assertEqual(
            "http://192.0.2.1",
            DutConfig(CONFIG.gw_id, CONFIG.gw_mac, "192.0.2.1").base_url,
        )
        self.assertEqual(
            "http://[2001:db8::1]",
            DutConfig(CONFIG.gw_id, CONFIG.gw_mac, "2001:db8::1").base_url,
        )

    def test_progress_reporter_numbers_steps(self) -> None:
        output: list[str] = []
        reporter: ProgressReporter = ProgressReporter(output.append, total=2)
        reporter.step("prepare")
        reporter.step("verify")
        self.assertEqual(
            ["[Step 1 out of 2] prepare", "[Step 2 out of 2] verify"],
            output,
        )

    def test_api_inventory_is_unique_and_matches_expected_routes(self) -> None:
        self.assertIs(HttpGatewayApi, GatewayApi)
        self.assertEqual(26, len(API_INVENTORY))
        self.assertEqual(len(API_INVENTORY), len(set(API_INVENTORY)))
        self.assertEqual(EXPECTED_API_INVENTORY, set(API_INVENTORY))
        self.assertIn(ApiRoute(HttpMethod.GET, GatewayApi.STATUS), API_INVENTORY)
        self.assertIn(ApiRoute(HttpMethod.DELETE, GatewayApi.AUTH), API_INVENTORY)

    def test_authentication_mode_error_preserves_type_and_message(self) -> None:
        error: GatewayAuthenticationModeError = GatewayAuthenticationModeError(GatewayCfgLanAuthType.BASIC)
        self.assertIsInstance(error, GatewayProtocolError)
        self.assertIsInstance(error, InvalidSetup)
        self.assertEqual(GatewayCfgLanAuthType.BASIC, error.auth_type)
        self.assertIn("lan_auth_basic", str(error))


class EvidenceLogTestCase(unittest.TestCase):
    def test_dut_metadata_does_not_disclose_wifi_password(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            log: EvidenceLog = EvidenceLog.create(Path(directory), "metadata", lambda: NOW)
            log.write("DUT CONFIGURATION", DutConfig(CONFIG.gw_id, CONFIG.gw_mac, CONFIG.gw_hostname,
                                                    wifi_ssid="Test", wifi_password="secret123"))
            log.write("DUT CONFIGURATION", CONFIG)
            log.finish("PASS", lambda: NOW)
            content: str = log.path.read_text(encoding="utf-8")
            self.assertNotIn("secret123", content)
            self.assertIn('"wifi_password": "<redacted>"', content)
            self.assertIn('"wifi_password": null', content)

    def test_format_utc_normalizes_an_offset(self) -> None:
        offset: timezone = timezone(timedelta(hours=7))
        self.assertEqual("2025-01-02T03:04:05.678901Z", format_utc(NOW.astimezone(offset)))

    def test_create_uses_collision_suffix_and_write_serializes_dataclass(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            root: Path = Path(directory)
            with mock.patch.object(evidence, "utc_now", return_value=NOW):
                first: EvidenceLog = EvidenceLog.create(root, "evidence", lambda: NOW)
                first.write("ASSERTION", AssertionEvidence("check", "PASS", {"b": 2, "a": 1}))
                first.finish("PASS", lambda: NOW + timedelta(seconds=1.25))
                second: EvidenceLog = EvidenceLog.create(root, "evidence", lambda: NOW)
                second.finish("PASS", lambda: NOW)

            self.assertTrue(second.path.name.endswith("_1.log"))
            content: str = first.path.read_text(encoding="utf-8")
            self.assertIn(
                'ASSERTION: {"actual": {"a": 1, "b": 2}, "description": "check", "result": "PASS"}',
                content,
            )
            self.assertIn("DURATION SECONDS: 1.250", content)
            self.assertIn("OVERALL VERDICT: PASS", content)
            ended_stamp: str = "2025-01-02T03:04:06.928901Z"
            self.assertIn(f"[{ended_stamp}] UTC END: {ended_stamp}", content)
            self.assertIn(f"[{ended_stamp}] DURATION SECONDS: 1.250", content)
            self.assertIn(f"[{ended_stamp}] OVERALL VERDICT: PASS", content)

    def test_http_request_response_and_exception_are_recorded(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(evidence, "utc_now", return_value=NOW):
                log: EvidenceLog = EvidenceLog.create(Path(directory), "http", lambda: NOW)
                request: requests.PreparedRequest = requests.Request(
                    "POST",
                    "http://gateway.local/ruuvi.json",
                    headers={"X-Test": "yes"},
                    data=b"\xffbody",
                ).prepare()
                response: requests.Response = requests.Response()
                response.status_code = 200
                response.headers["Content-Type"] = "application/json"
                response.cookies.set("session", "cookie")
                response._content = b'{"ok":true}'
                response.encoding = "utf-8"
                log.write_http_request(request)
                log.write_http_response(response)
                error: RuntimeError
                try:
                    raise RuntimeError("failure detail")
                except RuntimeError as error:
                    log.exception(error)  # noqa: TRY401 - EvidenceLog requires the exception object.
                log.finish("ERROR", lambda: NOW)

            content: str = log.path.read_text(encoding="utf-8")
            self.assertIn("POST http://gateway.local/ruuvi.json", content)
            self.assertIn(r"\xffbody", content)
            self.assertIn("HTTP STATUS 200", content)
            self.assertIn('Cookies: {"session": "cookie"}', content)
            self.assertIn("RuntimeError: failure detail", content)


class GatewayClientTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.evidence: RecordingEvidence = RecordingEvidence()
        self.client: GatewayClient = GatewayClient(
            CONFIG,
            self.evidence,
            random_bytes=lambda size: bytes(range(size)),
        )

    def test_encrypted_json_matches_cryptojs_reference_vectors(self) -> None:
        # Generated with the repository Web-UI crypto-js AES/SHA256 implementation,
        # zero AES-256 key and IV 000102030405060708090a0b0c0d0e0f. Includes UTF-8 and full-block padding.
        vectors: tuple[tuple[dict[str, str], str, str], ...] = (
            ({"coordinates": "test"}, "HeouxTJke2ugUJEYSOexn5kBjsJDAV93AFneTabgXtU=",
             "TEXgfF1HBbam3+YPFXUgG4yfH6IuL3XX963K1VUgHU4="),
            ({"coordinates": "é"}, "HeouxTJke2ugUJEYSOexnzrgYJIKCYpLxo04kNHhCLA=",
             "07CPBQIMytqlzk3hMh2nTcv04zixLnHO1K+FNj8M9/w="),
            ({"x": "12345678"}, "W3RNdEThQBtzklQ2JsrJAYX6ENdLASPZRpcPS0lnePU=",
             "FMecIfBtGscUHfu0lTMzczGgso9Bdqfhrwp3dSxnQiE="),
        )
        payload: dict[str, str]
        encrypted: str
        digest: str
        for payload, encrypted, digest in vectors:
            with self.subTest(payload=payload):
                envelope: EncryptedJsonEnvelope = self.client.build_encrypted_json(
                    bytes(32), payload, lambda size: bytes(range(size)),
                )
                self.assertEqual({"encrypted": encrypted, "iv": "AAECAwQFBgcICQoLDA0ODw==", "hash": digest},
                                 envelope.json_body())
                self.assertEqual(payload, json.loads(envelope.plaintext))
                session: FakeSession = FakeSession(FakeResponse(200))
                response: requests.Response = self.client.post_encrypted_json(session, GatewayApi.CONFIG, envelope)
                self.assertEqual(200, response.status_code)
                captured: CapturedRequest = self.client.captured_requests[-1]
                self.assertEqual("true", dict(captured.headers)[HttpHeader.RUUVI_ECDH_ENCRYPTED])
                if captured.body is None:
                    self.fail("encrypted JSON capture is incomplete")
                self.assertEqual(envelope.json_body(), json.loads(captured.body))
                self.assertEqual(("POST", "http://gateway.local/ruuvi.json"), (captured.method, captured.url))
                self.assertIn(("ENCRYPTED JSON ENVELOPE", envelope), self.evidence.entries)

    def test_encrypted_json_rejects_invalid_key_iv_and_nonfinite_json(self) -> None:
        key: bytes
        iv: bytes
        for key, iv in ((bytes(16), bytes(16)), (bytes(32), bytes(15)), (bytes(32), bytes(17))):
            with self.subTest(key=len(key), iv=len(iv)), self.assertRaises(ValueError):
                self.client.build_encrypted_json(key, {}, lambda size, fixed_iv=iv: fixed_iv)
        with self.assertRaises(ValueError):
            self.client.build_encrypted_json(bytes(32), {"invalid": float("nan")}, lambda size: bytes(size))

    def test_capture_survives_transport_failure_and_preserves_text_and_stream_behavior(self) -> None:
        session: FakeSession = FakeSession(error=requests.Timeout("lost response"))
        with self.assertRaises(GatewayConnectionError):
            self.client.request(session, HttpMethod.POST, GatewayApi.CONFIG, data="text")
        self.assertEqual(b"text", self.client.captured_requests[-1].body)
        session.error = None
        session.response = FakeResponse()
        self.client.request(session, HttpMethod.GET, GatewayApi.CONFIG)
        self.assertEqual(b"", self.client.captured_requests[-1].body)
        self.client.request(session, HttpMethod.POST, GatewayApi.CONFIG, data=io.BytesIO(b"stream"))
        self.assertIsNone(self.client.captured_requests[-1].body)
        self.assertEqual(b"text", self.client.captured_requests[0].body)

    def test_new_session_preserves_request_authentication_with_matching_netrc(self) -> None:
        directory: str
        with tempfile.TemporaryDirectory() as directory:
            netrc_path: Path = Path(directory) / ".netrc"
            netrc_path.write_text(
                "machine gateway.local login netrc-user password netrc-password\n",
                encoding="utf-8",
            )
            netrc_path.chmod(0o600)
            authorization: str | None
            with mock.patch.dict(os.environ, {"NETRC": str(netrc_path)}):
                for authorization in (None, "Bearer explicit-token"):
                    session: requests.Session
                    with self.subTest(authorization=authorization), self.client.new_session() as session:
                        headers: dict[str, str] = (
                            {} if authorization is None else {HttpHeader.AUTHORIZATION: authorization}
                        )
                        send: mock.MagicMock = mock.MagicMock(return_value=FakeResponse())
                        with mock.patch.object(
                            session,
                            requests.Session.send.__name__,
                            new=send,
                        ):
                            self.client.request(session, HttpMethod.GET, GatewayApi.STATUS, headers=headers)
                        send.assert_called_once()
                        prepared: requests.PreparedRequest = send.call_args[0][0]
                        self.assertEqual(authorization, prepared.headers.get(HttpHeader.AUTHORIZATION))
                        self.assertIs(prepared, self.evidence.requests[-1])

    def test_bytearray_request_capture_is_immutable_even_when_send_fails(self) -> None:
        error: requests.Timeout | None
        for error in (None, requests.Timeout("lost response")):
            with self.subTest(error=error):
                body: bytearray = bytearray(b"\x00\xffpayload")
                session: FakeSession = FakeSession(response=FakeResponse(), error=error)
                if error is None:
                    self.client.request(session, HttpMethod.POST, GatewayApi.CONFIG, data=body)
                else:
                    with self.assertRaises(GatewayConnectionError):
                        self.client.request(session, HttpMethod.POST, GatewayApi.CONFIG, data=body)
                captured: CapturedRequest = self.client.captured_requests[-1]
                self.assertIsInstance(captured.body, bytes)
                self.assertEqual(b"\x00\xffpayload", captured.body)
                self.assertIs(body, self.evidence.requests[-1].body)
                body[:] = b"changed"
                self.assertEqual(b"\x00\xffpayload", captured.body)

    def test_request_prepares_logs_and_sends_expected_http_request(self) -> None:
        response: requests.Response = requests.Response()
        session: FakeSession = FakeSession(response=response)
        result: requests.Response = self.client.request(
            session,
            HttpMethod.POST,
            GatewayApi.CONFIG,
            headers={"X-Test": "yes"},
            json_body={"enabled": True},
            params={"mode": "test"},
            allow_redirects=True,
        )
        prepared: requests.PreparedRequest
        options: dict[str, Any]
        prepared, options = session.sent[0]
        self.assertIs(response, result)
        self.assertEqual("ruuvi-cra-functional-test", prepared.headers[HttpHeader.USER_AGENT])
        self.assertEqual("yes", prepared.headers["X-Test"])
        self.assertEqual(b'{"enabled": true}', prepared.body)
        if prepared.url is None:
            self.fail("prepared request has no URL")
        self.assertEqual("mode=test", prepared.url.split("?", 1)[1])
        self.assertEqual({"timeout": (5, 15), "allow_redirects": True}, options)
        self.assertEqual([prepared], self.evidence.requests)
        self.assertEqual([response], self.evidence.responses)

    def test_request_logs_before_send_and_logs_response_after_send(self) -> None:
        events: list[str] = []

        class OrderedEvidence(RecordingEvidence):
            def write_http_request(self, request: requests.PreparedRequest) -> None:
                events.append("request-log")

            def write_http_response(self, response: requests.Response) -> None:
                events.append("response-log")

        class OrderedSession(FakeSession):
            def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
                events.append("send")
                return super().send(request, **kwargs)

        logged_response: requests.Response = requests.Response()
        client: GatewayClient = GatewayClient(CONFIG, OrderedEvidence())
        client.request(OrderedSession(response=logged_response), HttpMethod.GET, GatewayApi.STATUS)
        self.assertEqual(["request-log", "send", "response-log"], events)

    def test_request_rejects_two_bodies_and_translates_requests_errors(self) -> None:
        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            self.client.request(FakeSession(), "POST", "/path", json_body={}, data="body")
        session: FakeSession = FakeSession(error=requests.Timeout("timed out"))
        with self.assertRaisesRegex(GatewayConnectionError, r"GET http://gateway.local/path failed"):
            self.client.request(session, "GET", "/path")

    def test_response_json_validates_decoding_and_expected_type(self) -> None:
        self.assertEqual({"ok": True}, self.client.response_json(FakeResponse(payload={"ok": True}), "test", dict))
        with self.assertRaisesRegex(GatewayProtocolError, "malformed JSON"):
            self.client.response_json(FakeResponse(json_error=ValueError("bad")), "test")
        with self.assertRaisesRegex(GatewayProtocolError, "must be dict"):
            self.client.response_json(FakeResponse(payload=[]), "test", dict)

    def test_challenge_parsers_are_case_insensitive_and_require_all_fields(self) -> None:
        interactive: str = (
            'X-RUUVI-INTERACTIVE realm="gateway", challenge="abc", session_cookie="RUUVISESSION", session_id="cookie"'
        )
        self.assertEqual("abc", self.client.parse_interactive_challenge(interactive)["challenge"])
        digest: str = 'DIGEST realm="gateway" qop="auth" nonce="n" opaque="o"'
        self.assertEqual("n", self.client.parse_digest_challenge(digest)["nonce"])
        parser: Callable[[str | None], dict[str, str]]
        header: str | None
        for parser, header in (
            (self.client.parse_interactive_challenge, None),
            (self.client.parse_interactive_challenge, 'x-ruuvi-interactive realm="gateway"'),
            (self.client.parse_digest_challenge, 'Basic realm="gateway"'),
            (self.client.parse_digest_challenge, 'Digest realm="gateway"'),
        ):
            with self.subTest(parser=parser.__name__, header=header), self.assertRaises(GatewayProtocolError):
                parser(header)
        with self.assertRaisesRegex(GatewayProtocolError, "nonce, opaque, qop"):
            self.client.parse_digest_challenge('Digest realm="gateway"')

    def test_challenge_parsers_require_scheme_token_boundary(self) -> None:
        parser: Callable[[str | None], dict[str, str]]
        scheme: str
        parameters: str
        for parser, scheme, parameters in (
            (
                self.client.parse_interactive_challenge,
                "x-ruuvi-interactive",
                'realm="gateway", challenge="abc", session_cookie="RUUVISESSION", session_id="cookie"',
            ),
            (
                self.client.parse_digest_challenge,
                "Digest",
                'realm="gateway", qop="auth", nonce="n", opaque="o"',
            ),
        ):
            separator: str
            for separator in (" ", "\t", "  ", " \t"):
                with self.subTest(scheme=scheme, separator=separator):
                    self.assertEqual(
                        "gateway",
                        parser(scheme.upper() + separator + parameters)["realm"],
                    )
            suffix: str
            for suffix in ("-evil ", "ive ", "", ",", "\r", "\n", "\u00a0"):
                with self.subTest(scheme=scheme, suffix=suffix), self.assertRaisesRegex(
                    GatewayProtocolError, "did not advertise"
                ):
                    parser(scheme + suffix + parameters)
            with self.subTest(scheme=scheme, header="scheme only"), self.assertRaisesRegex(
                GatewayProtocolError, "did not advertise"
            ):
                parser(scheme)

    def test_auth_header_helpers_are_deterministic(self) -> None:
        self.assertEqual("Basic dXNlcjpwQHNz", self.client.authorization_header_basic("user", "p@ss"))
        expected_ha1: str = hashlib.md5(b"user:realm:p@ss").hexdigest()
        self.assertEqual(expected_ha1, self.client.calculate_digest_ha1("user", "realm", "p@ss"))
        header: str = self.client.authorization_header_digest(
            "user",
            "p@ss",
            "GET",
            "/status.json",
            {"realm": "realm", "nonce": "nonce", "qop": "auth", "opaque": "opaque"},
        )
        self.assertIn('cnonce="AAECAwQFBgcICQoL"', header)
        self.assertIn('uri="/status.json"', header)
        self.assertRegex(header, r'response="[0-9a-f]{32}"')

    def test_login_challenge_checks_cookie_contract(self) -> None:
        header: str = (
            'x-ruuvi-interactive realm="gateway", challenge="abc", session_cookie="RUUVISESSION", session_id="cookie"'
        )
        response: FakeResponse = FakeResponse(
            headers={HttpHeader.WWW_AUTHENTICATE: header},
            cookies={"RUUVISESSION": "cookie"},
        )
        challenge: InteractiveLoginChallenge = self.client.interactive_login_challenge_from_response(
            FakeSession(), response, "GET /auth"
        )
        self.assertEqual("cookie", challenge.cookie)

        changed_header: str
        cookies: Mapping[str, str]
        for changed_header, cookies in (
            (header, {}),
            (header.replace('session_cookie="RUUVISESSION"', 'session_cookie="OTHER"'), {"RUUVISESSION": "cookie"}),
            (header.replace('session_id="cookie"', 'session_id="different"'), {"RUUVISESSION": "cookie"}),
        ):
            with self.subTest(header=changed_header, cookies=cookies), self.assertRaises(GatewayProtocolError):
                self.client.interactive_login_challenge_from_response(
                    FakeSession(),
                    FakeResponse(headers={HttpHeader.WWW_AUTHENTICATE: changed_header}, cookies=cookies),
                    "GET /auth",
                )

    def test_prepare_challenge_encodes_uncompressed_p256_public_key(self) -> None:
        private_key: EccKey = ECC.construct(curve="P-256", d=1)
        session: FakeSession = FakeSession()
        client: GatewayClient = GatewayClient(
            CONFIG,
            self.evidence,
            session_factory=lambda: session,
            ecc_generate=lambda **kwargs: private_key,
        )
        request: InteractiveChallengeRequest = client.prepare_interactive_challenge_request()
        raw: bytes = base64.b64decode(request.public_key_b64)
        self.assertIs(session, request.session)
        self.assertIs(private_key, request.private_key)
        self.assertEqual(65, len(raw))
        self.assertEqual(4, raw[0])

    def test_parse_challenge_response_derives_matching_ecdh_key(self) -> None:
        client_private: EccKey = ECC.construct(curve="P-256", d=1)
        server_private: EccKey = ECC.construct(curve="P-256", d=2)
        server_public: EccKey = server_private.public_key()
        server_raw: bytes = (
            b"\x04" + int(server_public.pointQ.x).to_bytes(32, "big") + int(server_public.pointQ.y).to_bytes(32, "big")
        )
        header: str = (
            'x-ruuvi-interactive realm="gateway", challenge="abc", session_cookie="RUUVISESSION", session_id="cookie"'
        )
        response: FakeResponse = FakeResponse(
            200,
            {GatewayCfgDesc.LAN_AUTH_TYPE: GatewayCfgLanAuthType.DEFAULT},
            {
                HttpHeader.WWW_AUTHENTICATE: header,
                HttpHeader.RUUVI_ECDH_PUBLIC_KEY: base64.b64encode(server_raw).decode("ascii"),
            },
            {"RUUVISESSION": "cookie"},
        )
        request: InteractiveChallengeRequest = InteractiveChallengeRequest(FakeSession(), client_private, "unused")
        result: InteractiveAuthChallenge = self.client.parse_interactive_challenge_response(request, response)
        client_public_point: EccPoint = client_private.public_key().pointQ
        server_private_scalar: int = int(server_private.d)
        shared_point: EccPoint = client_public_point * server_private_scalar
        shared_x: int = int(shared_point.x)
        shared: bytes = shared_x.to_bytes(32, "big")
        self.assertEqual(hashlib.sha256(shared).digest(), result.aes_key)
        self.assertEqual(server_raw, result.gateway_public_key_raw)
        if result.ecdh is None:
            self.fail("ECDH evidence missing")
        self.assertEqual(shared, result.ecdh.shared_secret)
        self.assertEqual(client_private.public_key().export_key(format="SEC1"), result.ecdh.client_public_key)
        self.assertEqual(server_raw, result.ecdh.gateway_public_key)
        self.assertEqual(result.aes_key, result.ecdh.aes_key)
        # A hotspot key exchange has no LAN challenge or session cookie.
        hotspot: FakeResponse = FakeResponse(200, {}, {
            HttpHeader.RUUVI_ECDH_PUBLIC_KEY: base64.b64encode(server_raw).decode("ascii"),
        })
        self.assertEqual(result.ecdh, self.client.derive_ecdh(request, hotspot))

    def test_parse_challenge_response_reports_auth_mode_and_invalid_key(self) -> None:
        private_key: EccKey = ECC.construct(curve="P-256", d=1)
        request: InteractiveChallengeRequest = InteractiveChallengeRequest(FakeSession(), private_key, "unused")
        mode_response: FakeResponse = FakeResponse(payload={GatewayCfgDesc.LAN_AUTH_TYPE: GatewayCfgLanAuthType.BASIC})
        with self.assertRaises(GatewayAuthenticationModeError):
            self.client.parse_interactive_challenge_response(request, mode_response)

        header: str = (
            'x-ruuvi-interactive realm="gateway", challenge="abc", session_cookie="RUUVISESSION", session_id="cookie"'
        )
        invalid_key_raw: bytes
        for invalid_key_raw in (b"short", b"\x02" + (b"\x00" * 64)):
            invalid_key_response: FakeResponse = FakeResponse(
                200,
                {},
                {
                    HttpHeader.WWW_AUTHENTICATE: header,
                    HttpHeader.RUUVI_ECDH_PUBLIC_KEY: base64.b64encode(invalid_key_raw).decode("ascii"),
                },
                {"RUUVISESSION": "cookie"},
            )
            with self.subTest(key=invalid_key_raw), self.assertRaisesRegex(
                GatewayProtocolError,
                "invalid gateway ECDH public key",
            ):
                self.client.parse_interactive_challenge_response(
                    request,
                    invalid_key_response,
                )

    def test_parse_challenge_response_rejects_point_at_infinity(self) -> None:
        request: InteractiveChallengeRequest = InteractiveChallengeRequest(
            FakeSession(), ECC.construct(curve="P-256", d=1), "unused"
        )
        response: FakeResponse = FakeResponse(
            200,
            {},
            {
                HttpHeader.WWW_AUTHENTICATE: (
                    'x-ruuvi-interactive realm="gateway", challenge="abc", '
                    'session_cookie="RUUVISESSION", session_id="cookie"'
                ),
                HttpHeader.RUUVI_ECDH_PUBLIC_KEY: base64.b64encode(b"\x04" + bytes(64)).decode("ascii"),
            },
            {"RUUVISESSION": "cookie"},
        )
        with self.assertRaisesRegex(GatewayProtocolError, "invalid gateway ECDH public key"):
            self.client.parse_interactive_challenge_response(request, response)
        labels: list[str] = [label for label, _ in self.evidence.entries]
        self.assertNotIn("ECDH SHARED SECRET", labels)
        self.assertNotIn("ECDH AES KEY", labels)

    def test_prepare_and_send_login_uses_cookie_and_digest_response(self) -> None:
        response: requests.Response = requests.Response()
        session: FakeSession = FakeSession(response=response)
        challenge: InteractiveLoginChallenge = InteractiveLoginChallenge(
            session=session,
            challenge={"realm": "gateway", "challenge": "challenge"},
            auth_header="header",
            cookie="cookie",
        )
        request: InteractiveLoginRequest = self.client.prepare_interactive_login_request(challenge, "user", "password")
        ha1: str = hashlib.md5(b"user:gateway:password").hexdigest()
        expected: str = hashlib.sha256(f"challenge:{ha1}".encode()).hexdigest()
        self.assertEqual(expected, request.password_response)
        self.client.send_interactive_login_request(request)
        prepared: requests.PreparedRequest = session.sent[0][0]
        self.assertEqual("RUUVISESSION=cookie", prepared.headers[HttpHeader.COOKIE])
        body: bytes | str | None = prepared.body
        if body is None:
            self.fail("prepared interactive login request has no body")
        self.assertEqual({"login": "user", "password": expected}, json.loads(body))

    def test_authenticate_interactive_returns_challenge_and_login_results(self) -> None:
        challenge_response: requests.Response = requests.Response()
        login_response: requests.Response = requests.Response()
        session: requests.Session = requests.Session()
        challenge: InteractiveAuthChallenge = InteractiveAuthChallenge(
            session=session,
            challenge={"realm": "gateway", "challenge": "value"},
            auth_header="header",
            cookie="cookie",
            challenge_response=challenge_response,
            auth_payload={GatewayCfgDesc.LAN_AUTH_TYPE: GatewayCfgLanAuthType.DEFAULT},
            gateway_public_key_raw=b"public-key",
            aes_key=b"a" * 32,
        )
        submit: mock.MagicMock = mock.MagicMock(return_value=login_response)
        with mock.patch.object(
            self.client,
            "request_interactive_challenge",
            return_value=challenge,
        ), mock.patch.object(
            self.client,
            "submit_interactive_authentication",
            new=submit,
        ):
            result: InteractiveAuthResult = self.client.authenticate_interactive("user", "password")

        submit.assert_called_once_with(challenge, "user", "password")
        self.assertIs(challenge.session, result.session)
        self.assertIs(challenge_response, result.challenge_response)
        self.assertIs(login_response, result.login_response)
        self.assertEqual(b"a" * 32, result.aes_key)
        self.assertIsNone(result.ecdh)
        ha1: str = hashlib.md5(b"user:gateway:password").hexdigest()
        if result.calculation is None:
            self.fail("authentication calculation missing")
        self.assertEqual(ha1, result.calculation.ha1)
        self.assertEqual("user:gateway:password", result.calculation.ha1_input)
        self.assertEqual(hashlib.sha256(f"value:{ha1}".encode()).hexdigest(), result.calculation.response)


class BenchServiceTests(unittest.TestCase):
    """Test lib.bench_service with fake sockets, DNS, routes and HTTP transport."""

    def setUp(self) -> None:
        self.channel: mock.MagicMock = mock.MagicMock()
        self.channel.getsockopt.return_value = struct.pack("iII", 100, 0, 0)
        self.channel.send.side_effect = len
        self.probe: mock.MagicMock = mock.MagicMock()
        self.settings: Path = Path("dummy-secrets.json")
        self.config: DutConfig = DutConfig(CONFIG.gw_id, CONFIG.gw_mac, CONFIG.gw_hostname,
                                            wifi_ssid="Lab", wifi_password="never-send")
        self.lan: str = "192.0.2.5"
        self.route: bytes = b'[{"dev":"eth0","prefsrc":"192.0.2.5"}]'
        self.adapter: str = "wlx1122"
        self.lease: str = "10.10.0.3"
        self.bench: mock.MagicMock = mock.MagicMock()
        self.bench.__enter__.return_value = self.channel
        factory: mock.Mock = mock.Mock(side_effect=lambda family, _kind:
                                       self.bench if family == socket.AF_UNIX else self.probe)
        stack: ExitStack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(socket, "socket", factory))
        self.ifindex: mock.Mock = stack.enter_context(mock.patch.object(socket, "if_nametoindex", return_value=7))
        self.resolve: mock.Mock = stack.enter_context(mock.patch("lib.bench_service.system_resolver"))
        self.resolve.return_value = [(2, 1, 6, "", ("192.0.2.1", 0))]
        self.routes: mock.Mock = stack.enter_context(mock.patch.object(subprocess, "run"))
        self.routes.return_value.stdout = self.route
        self.read: mock.Mock = stack.enter_context(mock.patch.object(Path, "read_text"))
        self.read.return_value = '{"wifi_adapter":"wlx1122","wifi_password":"never-send"}'
        self.reservations: ExitStack = ExitStack()
        self.addCleanup(self.reservations.close)

    def test_dhcp_check_uses_only_the_base_protocol_and_closes_the_socket(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":true}']
        client: bench_service.BenchClient
        with bench_service.bench_connection(dhcp=True) as client:
            client.confirm("dhcp_check")
        self.channel.connect.assert_called_once_with("/run/ruuvi-bench.sock")
        self.assertEqual([{"op": "hello"}, {"op": "dhcp_check"}],
                         [json.loads(c.args[0]) for c in self.channel.send.call_args_list])
        self.bench.__exit__.assert_called_once()
        self.read.assert_not_called()
        self.resolve.assert_not_called()
        self.routes.assert_not_called()

    DHCP_READY: bytes = b'{"ok":{"interface":"eth0","ethernet_mac":"02:11:22:33:44:AA"}}'

    def dhcp_capture(self) -> ContextManager[bench_service.ServiceDhcpCapture]:
        return bench_service.ServiceDhcpCapture.open(
            hostname=self.config.gw_hostname, gw_mac=self.config.gw_mac.lower(),
        )

    def test_dhcp_readiness_precedes_runner_work_and_stop_returns_one_complete_record(self) -> None:
        data: bytes = b"p" * 65536
        self.channel.recv.side_effect = [b'{"ok":3}', self.DHCP_READY, b'{"ok":65536}', data, b"next"]
        capture: bench_service.ServiceDhcpCapture
        with self.dhcp_capture() as capture:
            self.assertEqual(("192.0.2.1", "eth0", "02:11:22:33:44:aa"),
                             (capture.address, capture.interface, capture.ethernet_mac))
            self.assertEqual(2, self.channel.recv.call_count)
            self.bench.__exit__.assert_not_called()
            self.assertEqual(data, capture.stop())
            with self.assertRaisesRegex(InvalidSetup, "active"):
                capture.stop()
        self.assertEqual([{"op": "hello"}, {"op": "dhcp_start", "gw_mac": CONFIG.gw_mac, "ipv4": "192.0.2.1"},
                          {"op": "dhcp_stop"}], [json.loads(c.args[0]) for c in self.channel.send.call_args_list])
        self.resolve.assert_called_once_with(CONFIG.gw_hostname, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        self.channel.settimeout.assert_called_with(25)
        self.channel.recv.assert_called_with(65537)
        self.assertEqual(4, self.channel.recv.call_count)
        self.bench.__exit__.assert_called_once()
        self.read.assert_not_called()
        self.routes.assert_not_called()

    def test_dhcp_capture_rejects_invalid_gateway_identity_before_start(self) -> None:
        gateway: Any
        for gateway in (None, "", "not-a-mac", "00:00:00:00:00:00", "AA:BB:CC:DD:EE:FF\n"):
            with self.subTest(gateway=gateway), self.assertRaisesRegex(InvalidSetup, "MAC"), \
                    bench_service.ServiceDhcpCapture.open(hostname=CONFIG.gw_hostname, gw_mac=gateway):
                self.fail("invalid Gateway identity accepted")
        self.channel.send.assert_not_called()
        self.resolve.assert_not_called()

    def test_dhcp_capture_checks_peer_before_lookup_or_disclosing_settings(self) -> None:
        self.channel.getsockopt.return_value = struct.pack("iII", 100, 1000, 0)
        with self.assertRaisesRegex(InvalidSetup, "root"), self.dhcp_capture():
            self.fail("untrusted peer accepted")
        self.channel.send.assert_not_called()
        self.resolve.assert_not_called()
        self.bench.__exit__.assert_called_once()

    def test_dhcp_capture_requires_one_usable_gateway_lan_address(self) -> None:
        addresses: tuple[str, ...]
        invalid: list[tuple[str, ...]] = [
            (), ("192.0.2.1", "192.0.2.2"), ("bad",), ("127.0.0.1",), ("10.10.0.1",), ("224.0.0.1",),
        ]
        for addresses in invalid:
            with self.subTest(addresses=addresses):
                self.channel.send.reset_mock()
                self.channel.recv.return_value = b'{"ok":3}'
                self.resolve.return_value = [(2, 1, 6, "", (ip, 0)) for ip in addresses]
                with self.assertRaises(InvalidSetup), self.dhcp_capture():
                    self.fail("unusable LAN target accepted")
                self.assertEqual([{"op": "hello"}], [json.loads(c.args[0]) for c in self.channel.send.call_args_list])
        self.assertEqual(len(invalid), self.bench.__exit__.call_count)

    def test_dhcp_capture_rejects_incomplete_or_untrusted_readiness_before_runner_work(self) -> None:
        mac: str = "02:11:22:33:44:55"
        invalid: list[Any] = [True, {}, {"interface": "eth0"}, {"interface": "eth0", "ethernet_mac": mac, "extra": 1}]
        invalid.extend({"interface": name, "ethernet_mac": mac}
                       for name in (None, "lo", "any", "../eth0", "eth0:1", "a" * 16))
        invalid.extend({"interface": "eth0", "ethernet_mac": value}
                       for value in (None, "bad", CONFIG.gw_mac.lower(), "00:00:00:00:00:00", "01:11:22:33:44:55"))
        ready: Any
        for ready in invalid:
            with self.subTest(ready=ready):
                self.channel.send.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', json.dumps({"ok": ready}).encode()]
                with self.assertRaises(InvalidSetup), self.dhcp_capture():
                    self.fail("runner started without verified DHCP capture readiness")
                self.assertEqual(["hello", "dhcp_start"],
                                 [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(len(invalid), self.bench.__exit__.call_count)

    def test_dhcp_start_rejection_aborts_without_stop(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"error":"DHCP disabled"}']
        with self.assertRaisesRegex(InvalidSetup, "DHCP disabled"), self.dhcp_capture():
            self.fail("runner started after a rejected capture")
        self.bench.__exit__.assert_called_once()
        self.assertEqual(2, self.channel.send.call_count)

    def test_dhcp_capture_exit_without_stop_aborts_and_invalidates_handle(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', self.DHCP_READY]
        capture: bench_service.ServiceDhcpCapture
        with self.dhcp_capture() as capture:
            self.assertEqual("eth0", capture.interface)
        with self.assertRaisesRegex(InvalidSetup, "active"):
            capture.stop()
        self.bench.__exit__.assert_called_once()
        self.assertEqual(2, self.channel.send.call_count)

    def test_dhcp_capture_cancellation_preserves_runner_error_and_aborts_by_disconnect(self) -> None:
        error: BaseException
        for error in (RuntimeError("runner failed"), KeyboardInterrupt()):
            with self.subTest(error=error):
                self.channel.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', self.DHCP_READY]
                caught: unittest.case._AssertRaisesContext
                with self.assertRaises(type(error)) as caught, self.dhcp_capture():
                    raise error
                self.assertIs(error, caught.exception)
                self.assertEqual(["hello", "dhcp_start"],
                                 [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.bench.__exit__.call_count)

    def test_dhcp_stop_rejects_invalid_size_before_binary_read(self) -> None:
        size: Any
        for size in (True, 0, -1, 65537, 1.5, "4", None):
            with self.subTest(size=size):
                self.channel.recv.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', self.DHCP_READY, json.dumps({"ok": size}).encode()]
                capture: bench_service.ServiceDhcpCapture
                with self.dhcp_capture() as capture, self.assertRaisesRegex(InvalidSetup, "size"):
                    capture.stop()
                self.assertEqual(3, self.channel.recv.call_count)

    def test_dhcp_stop_rejects_split_empty_and_oversized_records_without_a_second_read(self) -> None:
        first: bytes
        for first in (b"ab", b"", b"abcde"):
            with self.subTest(first=first):
                self.channel.recv.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', self.DHCP_READY, b'{"ok":4}', first, b"cd"]
                capture: bench_service.ServiceDhcpCapture
                with self.dhcp_capture() as capture, self.assertRaises(InvalidSetup):
                    capture.stop()
                self.channel.recv.assert_called_with(5)
                self.assertEqual(4, self.channel.recv.call_count)

    def test_dhcp_stop_is_never_retried_after_lost_reply_or_interrupted_binary_transfer(self) -> None:
        replies: list[bytes | BaseException]
        for replies in ([TimeoutError()], [b'{"error":"capture failed"}'], [b'{"ok":2}', ConnectionResetError()],
                        [b'{"ok":2}', KeyboardInterrupt()]):
            with self.subTest(replies=replies):
                self.channel.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', self.DHCP_READY, *replies]
                capture: bench_service.ServiceDhcpCapture
                with self.dhcp_capture() as capture:
                    expected: type[BaseException] = (KeyboardInterrupt if isinstance(replies[-1], KeyboardInterrupt)
                                                     else InvalidSetup)
                    with self.assertRaises(expected):
                        capture.stop()
                    with self.assertRaisesRegex(InvalidSetup, "active"):
                        capture.stop()
                self.assertEqual(3, self.channel.send.call_count)
                self.assertEqual(2 + len(replies), self.channel.recv.call_count)
        self.assertEqual(4, self.bench.__exit__.call_count)

    def test_incompatible_handshake_closes_before_sending_gateway_identity(self) -> None:
        self.channel.recv.return_value = b'{"ok":2}'
        with self.assertRaisesRegex(InvalidSetup, "incompatible bench service version"), \
                bench_service.bench_connection(assessment=self.config.gw_mac):
            self.fail("incompatible service yielded a client")
        self.channel.send.assert_called_once()
        self.assertEqual({"op": "hello"}, json.loads(self.channel.send.call_args.args[0]))
        self.bench.__exit__.assert_called_once()

    def test_assessment_requires_matching_capability_and_fails_with_install_hint(self) -> None:
        reply: bytes
        for reply in (b'{"error":"invalid bench service message"}', b'{"ok":3}', b'{"ok":4}', b'{"ok":true}'):
            self.channel.recv.side_effect = [b'{"ok":3}', reply]
            with self.assertRaisesRegex(InvalidSetup, "ruuvi-bench-service install"), \
                    bench_service.bench_connection(assessment=self.config.gw_mac):
                pass
        self.assertEqual({"op": "assessment", "gw_mac": self.config.gw_mac.upper()},
                         json.loads(self.channel.send.call_args.args[0]))

    def test_lan_negotiates_separately_before_any_tool_or_target_request(self) -> None:
        lan: bench_service.BenchLan = bench_service.BenchLan(self.config.gw_mac, lan_only=True)
        reply: bytes
        for reply in (b'{"error":"reserve the bench first"}', b'{"ok":4}', b'{"ok":5}', b'{"ok":true}'):
            self.channel.recv.side_effect = [b'{"ok":3}', reply]
            with self.assertRaisesRegex(InvalidSetup, "install --lan-only"):
                lan.tools()
            self.assertEqual({"op": "lan_assessment", "gw_mac": self.config.gw_mac.upper()},
                             json.loads(self.channel.send.call_args.args[0]))
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', b'{"ok":false}']
        with self.assertRaisesRegex(InvalidSetup, "tools"):
            lan.tools()
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', b'{"ok":"Nmap version 7.95"}']
        self.assertEqual("Nmap version 7.95", lan.tools())
        self.assertEqual({"op": "tools"}, json.loads(self.channel.send.call_args.args[0]))
        self.read.assert_not_called()

    def test_lan_target_requires_a_distinct_nonzero_unicast_mac(self) -> None:
        lan: bench_service.BenchLan = bench_service.BenchLan(self.config.gw_mac, lan_only=True)
        mac: str | None
        for mac in (None, "malformed", self.config.gw_mac.lower(), "00:00:00:00:00:00", "01:11:22:33:44:55"):
            self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', json.dumps({"ok": mac}).encode()]
            with self.assertRaisesRegex(InvalidSetup, "neighbor"):
                lan.target("192.0.2.1")
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', b'{"ok":"02:11:22:33:44:AA"}']
        self.assertEqual("02:11:22:33:44:aa", lan.target("192.0.2.1"))
        self.assertEqual({"op": "target", "ipv4": "192.0.2.1"}, json.loads(self.channel.send.call_args.args[0]))

    def test_service_ntp_waits_for_readiness_and_delegates_port_validation(self) -> None:
        lan: bench_service.BenchLan = bench_service.BenchLan(self.config.gw_mac, lan_only=True)
        parse: mock.Mock = mock.Mock(return_value=8012)
        link: str = "02:11:22:33:44:55"
        capture: bench_service.ServiceNtpCapture = bench_service.ServiceNtpCapture(lan, link, parse)
        with self.assertRaisesRegex(InvalidSetup, "active"):
            capture.collect(25)
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', b'{"ok":{"ready":true,"command":["other"]}}']
        with self.assertRaisesRegex(InvalidSetup, "readiness"):
            capture.start("192.0.2.1", self.lan)
        capture.stop()
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":6}', b'{"ok":{"ready":true,"command":["tcpdump","-p"]}}',
            b'{"ok":[null,""]}', b'{"ok":["request","diagnostic"]}',
        ]
        self.assertEqual(("tcpdump", "-p"), capture.start("192.0.2.1", self.lan))
        self.assertEqual({"op": "ntp", "ipv4": "192.0.2.1", "host": self.lan, "link_mac": link},
                         json.loads(self.channel.send.call_args.args[0]))
        with self.assertRaisesRegex(InvalidSetup, "deadline"):
            capture.collect(60)
        with self.assertRaisesRegex(InvalidSetup, "response"):
            capture.collect(25)
        parse.assert_not_called()
        self.assertEqual(netscan.NtpCaptureResult(8012, "request", "diagnostic"), capture.collect(25))
        parse.assert_called_once_with("request", "192.0.2.1", self.lan)
        self.assertEqual({"op": "collect"}, json.loads(self.channel.send.call_args.args[0]))
        capture.stop()
        capture.stop()
        self.assertEqual(2, self.bench.__exit__.call_count)

    def test_service_udp_profiles_progress_and_evidence_stay_bounded(self) -> None:
        lan: bench_service.BenchLan = bench_service.BenchLan(self.config.gw_mac, lan_only=True)
        log: mock.Mock = mock.Mock()
        report: mock.Mock = mock.Mock()
        link: str = "02:11:22:33:44:55"
        command: list[str] = ["/local/nmap", "-sU", "-p", "1-65535", "-oX", "/local/out.xml", "192.0.2.1"]
        with self.assertRaisesRegex(InvalidSetup, "identity"):
            lan.udp(command, None, None, log, report)
        self.channel.connect.assert_not_called()
        progress: bytes = b'<taskprogress task="UDP Scan" time="100" percent="50" remaining="60"/>'
        update: bytes = json.dumps({"ok": {"elapsed": 30, "tail": len(progress)}}).encode()
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":6}', update, progress, update, progress, b'{"ok":{"elapsed":80,"tail":0}}',
            b'{"ok":{"code":0,"sizes":[3,4,6]}}', b"xml", b"text", b"errors",
        ]
        write: mock.MagicMock
        with mock.patch.object(Path, "write_bytes") as write:
            result: subprocess.CompletedProcess[str] = lan.udp(command, "Ethernet", link, log, report)
            write.assert_called_once_with(b"xml")
        self.assertEqual((0, "text", "errors"), (result.returncode, result.stdout, result.stderr))
        self.assertEqual([mock.call(netscan.ScanProgress("UDP Scan", 50, 100, 60), 30), mock.call(None, 80)],
                         report.call_args_list)
        self.assertEqual({"op": "udp", "phase": "full", "ipv4": "192.0.2.1", "transport": "Ethernet",
                          "link_mac": link}, json.loads(self.channel.send.call_args.args[0]))
        command[3] = "53"
        command.insert(2, "-sV")
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', b'{"ok":{"code":1,"sizes":[0,0,0]}}']
        with mock.patch.object(Path, "write_bytes"):
            self.assertEqual(1, lan.udp(command, "Wi-Fi", link, log, report).returncode)
        self.assertEqual({"op": "udp", "phase": "confirmation", "ports": "53", "ipv4": "192.0.2.1",
                          "transport": "Wi-Fi", "link_mac": link}, json.loads(self.channel.send.call_args.args[0]))
        probe: list[str] = ["nmap", "-sU", "-oX", "-", "127.0.0.1"]
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', b'{"ok":{"code":0,"sizes":[0,0,0]}}']
        self.assertEqual(0, lan.udp(probe, None, None, log, report).returncode)
        self.assertEqual({"op": "udp", "phase": "probe"}, json.loads(self.channel.send.call_args.args[0]))
        bad: bytes
        for bad in (b'{"ok":{"elapsed":true,"tail":0}}', b'{"ok":{"elapsed":10,"tail":8193}}',
                    b'{"ok":{"code":false,"sizes":[0,0,0]}}', b'{"ok":{"code":0,"sizes":[0,0]}}',
                    b'{"ok":{"code":0,"sizes":[67108865,0,0]}}'):
            self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":6}', bad]
            with self.assertRaises(InvalidSetup):
                lan.udp(probe, None, None, log, report)

    def test_both_assessments_preserve_wifi_recheck_with_verified_link(self) -> None:
        command: list[str] = ["nmap", "-sU", "-p", "1,53", "-oX", "/local/out.xml", "192.0.2.12"]
        lan_only: bool
        version: bytes
        for lan_only, version in ((False, b'{"ok":7}'), (True, b'{"ok":6}')):
            lan: bench_service.BenchLan = bench_service.BenchLan(self.config.gw_mac, lan_only=lan_only)
            self.channel.recv.side_effect = [b'{"ok":3}', version, b'{"ok":{"code":0,"sizes":[3,0,0]}}', b"xml"]
            with self.subTest(lan_only=lan_only), mock.patch.object(Path, "write_bytes"):
                lan.udp(command, "Wi-Fi", "02:11:22:33:44:55", mock.Mock(), mock.Mock())
                self.assertEqual({"op": "udp", "phase": "recheck", "ports": "1,53", "ipv4": "192.0.2.12",
                                  "link_mac": "02:11:22:33:44:55", "transport": "Wi-Fi"},
                                 json.loads(self.channel.send.call_args.args[0]))

    def test_assessment_radio_reference_and_short_recovery_scan(self) -> None:
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":7}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}',
            b'{"ok":["02:03:04:05:06:07","2437"]}', b'{"ok":null}', b'{"ok":true}',
        ]
        radio: bench_service.BenchRadio
        reference: tuple[str, int] = ("02:11:22:33:44:55", 2437)
        with bench_service.open_radio(self.settings, self.config, self.lan, reference=reference) as radio:
            self.assertEqual("02:03:04:05:06:07", radio.scan(5, channel=2437))
            self.assertEqual(2437, radio.frequency)
            self.assertIsNone(radio.scan(18))
            self.assertIsNone(radio.frequency)
        packets: list[dict[str, Any]] = [json.loads(c.args[0]) for c in self.channel.send.call_args_list]
        self.assertEqual({"op": "reference", "bssid": reference[0], "frequency": 2437}, packets[4])
        self.assertEqual({"op": "scan", "milliseconds": 5000, "channel": "2437"}, packets[5])
        self.assertEqual({"op": "close"}, packets[-1])
        self.assertNotIn("never-send", str(packets))
        self.channel.settimeout.assert_called_with(165)

    def test_assessment_rejects_unconfirmed_reference_or_wrong_channel(self) -> None:
        replies: list[bytes]
        for replies in ([b'{"ok":false}'], [b'{"ok":true}', b'{"ok":["02:03:04:05:06:07","2412"]}']):
            self.channel.recv.side_effect = [
                b'{"ok":3}', b'{"ok":7}', b'{"ok":"wlx1122"}', b'{"ok":true}', *replies, b'{"ok":true}',
            ]
            radio: bench_service.BenchRadio
            with self.assertRaises(InvalidSetup), bench_service.open_radio(
                self.settings, self.config, self.lan, reference=("02:11:22:33:44:55", 2437),
            ) as radio:
                radio.scan(5, channel=2437)
            self.assertEqual({"op": "close"}, json.loads(self.channel.send.call_args.args[0]))

    def assessment_visit(self, *replies: bytes | OSError) -> bench_service.BenchRadio:
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":7}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}', *replies,
        ]
        return self.reservations.enter_context(bench_service.open_radio(
            self.settings, self.config, self.lan, reference=("02:11:22:33:44:55", 2422),
        ))

    def test_retryable_channel_change_keeps_reservation_until_full_scan(self) -> None:
        radio: bench_service.BenchRadio = self.assessment_visit(
            b'{"ok":["02:03:04:05:06:07","2422"]}', b'{"scan_error":"off-channel entry"}',
            b'{"ok":["02:03:04:05:06:07","2412"]}', b'{"ok":true}',
        )
        self.assertEqual("02:03:04:05:06:07", radio.scan(5, channel=2422))
        with self.assertRaisesRegex(bench_service.ScanInterrupted, "off-channel"):
            radio.scan(5, channel=2422)
        self.assertIsNone(radio.frequency)
        self.assertIsNone(radio.client.terminal_error)
        self.assertEqual("02:03:04:05:06:07", radio.scan(18))
        self.assertEqual(2412, radio.frequency)
        self.reservations.close()
        self.assertEqual([{"op": "scan", "milliseconds": 5000, "channel": "2422"},
                          {"op": "scan", "milliseconds": 18000}, {"op": "close"}],
                         [json.loads(c.args[0]) for c in self.channel.send.call_args_list[-3:]])

    def test_verified_terminal_cleanup_preserves_operation_error_and_rechecks_lan(self) -> None:
        radio: bench_service.BenchRadio = self.assessment_visit(b'{"error":"duplicate setup SSID","restored":true}')
        with self.assertRaisesRegex(InvalidSetup, "duplicate setup SSID"):
            radio.scan(5, channel=2422)
        with self.assertRaisesRegex(InvalidSetup, "already ended"):
            radio.scan(18)
        radio.leave()
        self.reservations.close()
        self.assertIs(radio.client.radio_restored, True)
        self.assertEqual(2, self.routes.call_count)
        self.assertEqual(["hello", "assessment", "reserve", "take", "reference", "scan"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])

    def test_ambiguous_terminal_ack_or_lost_reply_never_confirms_cleanup(self) -> None:
        reply: bytes | OSError
        for reply in (b'{"error":"scan failed","restored":false}', b'{"error":"scan failed"}',
                      b'{"error":"scan failed","restored":1}', b'{"error":"scan failed","restored":"true"}',
                      b'{"error":"scan failed","restored":true,"other":false}',
                      b'{"error":"scan failed","restored":false,"restored":true}',
                      ConnectionResetError(), b''):
            with self.subTest(reply=reply):
                self.routes.reset_mock()
                radio: bench_service.BenchRadio = self.assessment_visit(reply)
                with self.assertRaises(InvalidSetup):
                    radio.scan(5)
                with self.assertRaises(bench_service.RadioCleanupError):
                    self.reservations.close()
                self.assertIsNot(radio.client.radio_restored, True)
                self.assertEqual("scan", json.loads(self.channel.send.call_args.args[0])["op"])
                self.assertEqual(2, self.routes.call_count)

    def test_failed_take_also_requires_cleanup_confirmation_and_lan_verification(self) -> None:
        restored: bool
        for restored in (True, False):
            self.routes.reset_mock()
            self.channel.recv.side_effect = [
                b'{"ok":3}', b'{"ok":7}', b'{"ok":"wlx1122"}',
                json.dumps({"error": "cannot take adapter", "restored": restored}).encode(),
            ]
            caught: unittest.case._AssertRaisesContext
            with self.subTest(restored=restored):
                with self.assertRaises(InvalidSetup) as caught, bench_service.open_radio(
                    self.settings, self.config, self.lan, reference=("02:11:22:33:44:55", 2422),
                ):
                    self.fail("failed takeover must not expose a station")
                if restored:
                    self.assertNotIsInstance(caught.exception, bench_service.RadioCleanupError)
                    self.assertIn("cannot take adapter", str(caught.exception))
                else:
                    self.assertIsInstance(caught.exception, bench_service.RadioCleanupError)
                self.assertEqual(2, self.routes.call_count)
                self.assertEqual("take", json.loads(self.channel.send.call_args.args[0])["op"])

    def test_service_and_lan_cleanup_failures_are_both_reported(self) -> None:
        self.routes.side_effect = [mock.Mock(stdout=self.route), subprocess.TimeoutExpired("ip", 5)]
        self.assessment_visit(b'{"error":"bench service could not verify radio restoration"}')
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "radio restoration.*host IPv4 route"):
            self.reservations.close()
        self.assertEqual("close", json.loads(self.channel.send.call_args.args[0])["op"])

    def test_assessment_retry_requires_restoration_and_matching_lan_route(self) -> None:
        reply: bytes
        exc: unittest.case._AssertRaisesContext
        for reply in (b'{"error":"association not verified","restored":false}',
                      b'{"error":"association not verified"}'):
            radio: bench_service.BenchRadio = self.assessment_visit(reply)
            with self.assertRaisesRegex(InvalidSetup, "association not verified") as exc:
                radio.join()
            self.assertNotIsInstance(exc.exception, bench_service.AssociationFailed)
            with self.assertRaises(bench_service.RadioCleanupError):
                self.reservations.close()
        route: bytes
        for route in (self.route, b'[{"dev":"eth1","prefsrc":"192.0.2.5"}]'):
            self.routes.side_effect = [mock.Mock(stdout=self.route), mock.Mock(stdout=route)]
            radio = self.assessment_visit(b'{"error":"association not verified","restored":true}')
            with self.assertRaises(bench_service.AssociationFailed):
                radio.join()
            if route == self.route:
                self.reservations.close()
            else:
                with self.assertRaisesRegex(bench_service.RadioCleanupError, "route changed"):
                    self.reservations.close()
            self.assertEqual("join", json.loads(self.channel.send.call_args.args[0])["op"])

    def test_counted_blocks_and_follow_up_messages_are_bounded(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        self.channel.recv.side_effect = [b"a" * 32768, b"b", b'{"ok":true}']
        self.assertEqual(b"a" * 32768 + b"b", client.read_block(32769, 32769))
        self.assertTrue(client.receive("udp"))
        self.assertEqual(b"", client.read_block(0, 32))
        self.channel.recv.side_effect = [b'{"ok":true}', OSError()]
        self.assertTrue(client.request("udp", ports="1" * 3050))
        with self.assertRaisesRegex(InvalidSetup, "oversized"):
            client.request("udp", ports="1" * 4096)
        with self.assertRaisesRegex(InvalidSetup, "during udp"):
            client.receive("udp")

    def assert_evidence_session_ended(
        self, client: bench_service.BenchClient, failure: InvalidSetup | KeyboardInterrupt,
    ) -> None:
        with self.assertRaisesRegex(InvalidSetup, "already ended"):
            client.confirm("close")
        with self.assertRaisesRegex(InvalidSetup, "already ended"):
            client.receive("next")
        with self.assertRaisesRegex(InvalidSetup, "already ended"):
            client.read_block(1, 1)
        self.channel.send.assert_not_called()
        self.assertIs(client.terminal_error, failure)
        self.assertIsNone(client.radio_restored)

    def test_invalid_evidence_size_ends_session_before_reading(self) -> None:
        size: int
        single_record: bool
        for size, single_record in ((True, False), (-1, False), (33, False), (0, True)):
            with self.subTest(size=size, single_record=single_record):
                client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
                client.radio_restored = True
                self.channel.recv.side_effect = [b'{"ok":true}']
                caught: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(InvalidSetup, "evidence size") as caught:
                    client.read_block(size, 32, single_record=single_record)
                self.assert_evidence_session_ended(client, caught.exception)
                self.channel.recv.assert_not_called()

    def test_invalid_evidence_record_or_io_failure_ends_session(self) -> None:
        record: bytes | OSError
        single_record: bool
        for record, single_record in ((b"", False), (b"abc", False), (b"a", True), (ConnectionResetError(), False)):
            with self.subTest(record=record, single_record=single_record):
                client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
                client.radio_restored = True
                self.channel.recv.reset_mock()
                self.channel.recv.side_effect = [record, b'{"ok":true}']
                caught: unittest.case._AssertRaisesContext
                with self.assertRaises(InvalidSetup) as caught:
                    client.read_block(2, 32, single_record=single_record)
                if isinstance(record, OSError):
                    self.assertIs(caught.exception.__cause__, record)
                self.assert_evidence_session_ended(client, caught.exception)
                self.channel.recv.assert_called_once_with(3)

    def test_timeout_during_evidence_transfer_cannot_confirm_radio_cleanup(self) -> None:
        # The remaining evidence bytes happen to look like a successful close reply.
        pending: bytes = b'{"ok":true}'
        timeout: socket.timeout = socket.timeout()
        radio: bench_service.BenchRadio = self.assessment_visit(b"part", timeout, pending)
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(InvalidSetup, "transfer interrupted") as caught:
            radio.client.read_block(4 + len(pending), 32)
        self.assertIs(caught.exception.__cause__, timeout)
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "Unverified restoration.*transfer interrupted"):
            self.reservations.close()
        self.assertEqual(["hello", "assessment", "reserve", "take", "reference"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(7, self.channel.recv.call_count)
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_large_dhcp_record_is_received_intact_without_reading_the_next_packet(self) -> None:
        size: int
        for size in (40960, 65536):
            with self.subTest(size=size):
                client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
                capture: bytes = b"p" * size
                self.channel.recv.reset_mock()
                self.channel.recv.side_effect = [capture, b'{"ok":true}']
                self.assertEqual(capture, client.read_block(size, 65536))
                self.channel.recv.assert_called_once_with(size + 1)
                self.assertIs(client.receive("next"), True)

    def test_evidence_packet_limit_is_independent_of_the_declared_block_size(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        self.channel.recv.return_value = b"x" * 65537
        with self.assertRaisesRegex(InvalidSetup, "incomplete bench evidence"):
            client.read_block(70000, 70000)
        self.channel.recv.assert_called_once_with(65537)

    def test_interrupted_evidence_read_disables_further_transfers(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        self.channel.recv.side_effect = [b"part", KeyboardInterrupt(), b'{"ok":true}']
        caught: unittest.case._AssertRaisesContext
        with self.assertRaises(KeyboardInterrupt) as caught:
            client.read_block(8, 8)
        self.assert_evidence_session_ended(client, caught.exception)
        self.assertEqual(2, self.channel.recv.call_count)

    def test_block_transfer_rejects_a_missing_or_oversized_final_packet(self) -> None:
        first: bytes = b"a" * 65536
        final: bytes | OSError
        for final in (b"", b"bc", TimeoutError("interrupted")):
            with self.subTest(final=final):
                self.channel.recv.reset_mock()
                self.channel.recv.side_effect = [first, final, b'{"ok":true}']
                client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
                caught: unittest.case._AssertRaisesContext
                with self.assertRaises(InvalidSetup) as caught:
                    client.read_block(len(first) + 1, 65537)
                self.assert_evidence_session_ended(client, caught.exception)
                # One extra byte on each read makes oversized sequenced packets detectable.
                self.assertEqual([mock.call(65537), mock.call(2)], self.channel.recv.call_args_list)

    def test_hotspot_session_rejects_other_destinations_before_any_io(self) -> None:
        radio: bench_service.BenchRadio = bench_service.BenchRadio(bench_service.BenchClient(self.channel), self.adapter)
        radio.lease = self.lease
        session: requests.Session
        send: mock.MagicMock
        with requests.Session() as session, mock.patch.object(HTTPAdapter, "send") as send:
            session.trust_env = False
            radio.bind(session)
            url: str
            for url in ("http://192.0.2.1/", "http://10.10.0.10/", "http://10.10.0.1:8080/"):
                with self.subTest(url=url), self.assertRaisesRegex(InvalidSetup, "destination"):
                    session.get(url, allow_redirects=False)
            send.assert_not_called()
        self.channel.send.assert_not_called()

    def test_hotspot_rejects_a_next_hop_even_on_the_reserved_station(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        radio: bench_service.BenchRadio = bench_service.BenchRadio(client, self.adapter)
        self.channel.recv.return_value = b'{"ok":"10.10.0.3"}'
        self.routes.return_value.stdout = b'[{"dev":"wlx1122","prefsrc":"10.10.0.3","gateway":"10.10.0.2"}]'
        with self.assertRaisesRegex(InvalidSetup, "Unscoped hotspot route"):
            radio.join()
        self.assertIsNone(radio.lease)

    def test_hotspot_rejects_direct_https_before_lease_or_transport_io(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        radio: bench_service.BenchRadio = bench_service.BenchRadio(client, self.adapter)
        radio.lease = self.lease
        session: requests.Session
        send: mock.MagicMock
        with requests.Session() as session, mock.patch.object(HTTPAdapter, "send", return_value=FakeResponse()) as send:
            session.trust_env = False
            radio.bind(session)
            with self.assertRaisesRegex(InvalidSetup, "destination"):
                session.get("https://10.10.0.1/", allow_redirects=False)
            send.assert_not_called()
        self.channel.send.assert_not_called()

    def test_hotspot_rejects_https_redirect_before_second_request(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        radio: bench_service.BenchRadio = bench_service.BenchRadio(client, self.adapter)
        radio.lease = self.lease
        self.channel.recv.return_value = b'{"ok":"10.10.0.3"}'
        redirect: FakeResponse = FakeResponse(302, headers={"Location": "https://example.invalid/setup"})
        redirect.url = "http://10.10.0.1/"
        session: requests.Session
        send: mock.MagicMock
        with requests.Session() as session, mock.patch.object(HTTPAdapter, "send") as send:
            session.trust_env = False
            radio.bind(session)
            send.side_effect = [redirect, FakeResponse()]
            with self.assertRaisesRegex(InvalidSetup, "destination"):
                session.get("http://10.10.0.1/", allow_redirects=True)
            send.assert_called_once()
            self.assertEqual(redirect.url, send.call_args.args[0].url)
        self.channel.send.assert_called_once()
        self.assertEqual({"op": "lease"}, json.loads(self.channel.send.call_args.args[0]))

    def test_interrupted_take_send_cannot_acknowledge_cleanup(self) -> None:
        interrupt: KeyboardInterrupt = KeyboardInterrupt()

        def send(packet: bytes) -> int:
            if json.loads(packet)["op"] == "take":
                raise interrupt
            return len(packet)

        self.channel.send.side_effect = send
        # The last reply may belong to take. It must not be read as a close acknowledgement.
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}']
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "Unverified restoration") as caught, \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("interrupted takeover exposed a station")
        self.assertIs(caught.exception.__cause__, interrupt)
        self.assertEqual(["hello", "reserve", "take"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.channel.recv.call_count)
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_interrupted_leave_receive_does_not_consume_pending_acknowledgement(self) -> None:
        interrupt: KeyboardInterrupt = KeyboardInterrupt()
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}',
            b'{"ok":["02:03:04:05:06:07","2437"]}', b'{"ok":"10.10.0.3"}', interrupt, b'{"ok":true}',
        ]
        self.routes.side_effect = [mock.Mock(stdout=data) for data in
                                   (self.route, b'[{"dev":"wlx1122","prefsrc":"10.10.0.3"}]', self.route)]
        radio: bench_service.BenchRadio
        cancelled: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "Unverified restoration"), \
                bench_service.open_radio(self.settings, self.config, self.lan) as radio:
            self.assertEqual("02:03:04:05:06:07", radio.scan(5))
            radio.join()
            with self.assertRaises(KeyboardInterrupt) as cancelled:
                radio.leave()
            self.assertIs(cancelled.exception, interrupt)
            self.assertIsNone(radio.client.radio_restored)
            with self.assertRaisesRegex(InvalidSetup, "already ended"):
                radio.client.confirm("take")
        self.assertEqual(["hello", "reserve", "take", "scan", "join", "leave"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(6, self.channel.recv.call_count)
        self.assertEqual(3, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_interrupted_close_still_reports_changed_route_and_preserves_cancellation(self) -> None:
        interrupt: KeyboardInterrupt = KeyboardInterrupt()
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', interrupt]
        self.routes.side_effect = [
            mock.Mock(stdout=self.route), mock.Mock(stdout=b'[{"dev":"eth1","prefsrc":"192.0.2.5"}]'),
        ]
        caught: unittest.case._AssertRaisesContext
        expected: str = "Unverified restoration.*route changed"
        with self.assertRaisesRegex(bench_service.RadioCleanupError, expected) as caught, \
                bench_service.open_radio(self.settings, self.config, self.lan):
            pass
        self.assertIs(caught.exception.__cause__, interrupt)
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_operator_cancellation_closes_the_reservation_and_rechecks_lan(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}']
        with self.assertRaises(KeyboardInterrupt), bench_service.open_radio(self.settings, self.config, self.lan):
            raise KeyboardInterrupt
        self.assertEqual(["hello", "reserve", "take", "close"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_operator_cancellation_cannot_hide_a_changed_lan_route(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}']
        self.routes.side_effect = [
            mock.Mock(stdout=self.route), mock.Mock(stdout=b'[{"dev":"eth1","prefsrc":"192.0.2.5"}]'),
        ]
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "route changed"), \
                bench_service.open_radio(self.settings, self.config, self.lan):
            raise KeyboardInterrupt
        self.assertEqual({"op": "close"}, json.loads(self.channel.send.call_args.args[0]))
        self.bench.__exit__.assert_called_once()

    def test_radio_lifecycle_bound_requests_and_credentials_stay_local(self) -> None:
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":null}',
            b'{"ok":["02:03:04:05:06:07","2437"]}', b'{"ok":"10.10.0.3"}',
            b'{"ok":"10.10.0.3"}', b'{"ok":true}', b'{"ok":true}',
        ]
        self.routes.side_effect = [mock.Mock(stdout=data) for data in
                                   (self.route, b'[{"dev":"wlx1122","prefsrc":"10.10.0.3"}]', self.route)]
        radio: bench_service.BenchRadio
        session: requests.Session
        with bench_service.open_radio(self.settings, self.config, self.lan) as radio, requests.Session() as session:
            self.assertEqual(radio.adapter, self.adapter)
            self.assertIsNone(radio.scan(55.0))
            self.assertEqual(radio.scan(2.5), "02:03:04:05:06:07")
            radio.join()
            radio.bind(session)
            adapter: BaseAdapter = session.get_adapter("http://10.10.0.1/")
            assert isinstance(adapter, HTTPAdapter)
            self.assertEqual((self.lease, 0), adapter.poolmanager.connection_pool_kw["source_address"])
            self.assertEqual([(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"wlx1122\0")],
                             adapter.poolmanager.connection_pool_kw["socket_options"])
            target: requests.PreparedRequest = requests.Request("GET", "http://10.10.0.1/auth").prepare()
            send: mock.MagicMock
            with mock.patch.object(HTTPAdapter, "send") as send:
                with self.assertRaisesRegex(InvalidSetup, "proxy"):
                    adapter.send(target, proxies={"http": "http://proxy.invalid"})
                adapter.send(target)
                send.assert_called_once()
                radio.leave()
                with self.assertRaisesRegex(InvalidSetup, "expired"):
                    adapter.send(target)
                send.assert_called_once()
        self.assertEqual([json.loads(c.args[0]) for c in self.channel.send.call_args_list], [
            {"op": "hello"}, {"op": "reserve", "suffix": "EEFF", "adapter": "wlx1122", "ssid": "Lab"},
            {"op": "take"}, {"op": "scan", "milliseconds": 45000}, {"op": "scan", "milliseconds": 2500},
            {"op": "join"}, {"op": "lease"}, {"op": "leave"}, {"op": "close"},
        ])
        self.bench.__exit__.assert_called_once()
        self.probe.__enter__.return_value.setsockopt.assert_called_once_with(
            socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"wlx1122\0",
        )

    def test_changed_next_hop_or_table_fails_cleanup_even_with_same_interface_and_source(self) -> None:
        baseline: bytes = b'[{"dev":"eth0","prefsrc":"192.0.2.5","gateway":"192.0.2.254","table":100}]'
        changed: bytes
        for changed in (baseline.replace(b".254", b".253"), baseline.replace(b"100", b"101"), self.route):
            with self.subTest(changed=changed):
                self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}']
                self.routes.side_effect = [mock.Mock(stdout=baseline), mock.Mock(stdout=changed)]
                with self.assertRaisesRegex(bench_service.RadioCleanupError, "route changed"), \
                        bench_service.open_radio(self.settings, self.config, self.lan):
                    pass

    def test_routed_lan_can_be_reused_only_with_original_next_hop_and_table(self) -> None:
        route: bytes = b'[{"dev":"eth0","prefsrc":"192.0.2.5","gateway":"192.0.2.254","table":"lab"}]'
        self.routes.return_value.stdout = route
        visit: list[bytes] = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}']
        self.channel.recv.side_effect = visit * 2
        first: bench_service.BenchRadio
        with bench_service.open_radio(self.settings, self.config, self.lan) as first:
            target: bench_service.RadioTarget | None = first.target
        self.assertIsNotNone(target)
        with bench_service.open_radio(self.settings, self.config, self.lan, target=target):
            pass
        changed: bytes
        for changed in (route.replace(b".254", b".253"), route.replace(b"lab", b"other")):
            with self.subTest(changed=changed):
                self.channel.send.reset_mock()
                self.channel.recv.side_effect = visit
                self.routes.return_value.stdout = changed
                with self.assertRaisesRegex(InvalidSetup, "changed between"), \
                        bench_service.open_radio(self.settings, self.config, self.lan, target=target):
                    self.fail("changed path accepted")
                self.channel.send.assert_called_once()
                self.assertEqual({"op": "hello"}, json.loads(self.channel.send.call_args.args[0]))

    def test_invalid_or_ambiguous_route_metadata_prevents_reservation(self) -> None:
        fields: dict[str, Any]
        for fields in ({"gateway": True}, {"gateway": "invalid"}, {"table": []}, {"table": False},
                       {"via": {"host": "192.0.2.2"}}, {"nexthops": [{"gateway": "192.0.2.2"}]}):
            with self.subTest(fields=fields):
                self.channel.send.reset_mock()
                self.channel.recv.return_value = b'{"ok":3}'
                self.routes.return_value.stdout = json.dumps([{"dev": "eth0", "prefsrc": self.lan, **fields}]).encode()
                with self.assertRaisesRegex(InvalidSetup, "route"), \
                        bench_service.open_radio(self.settings, self.config, self.lan):
                    self.fail("ambiguous route accepted")
                self.channel.send.assert_called_once()
                self.assertEqual({"op": "hello"}, json.loads(self.channel.send.call_args.args[0]))

    def test_radio_target_pins_lan_without_opening_a_bench_session(self) -> None:
        target: bench_service.RadioTarget = bench_service.radio_target(self.settings, self.config)
        self.assertEqual(bench_service.RadioTarget(
            self.adapter, "192.0.2.1", bench_service.Route("eth0", self.lan), ifindex=7,
        ), target)
        self.resolve.side_effect = OSError("offline")
        self.assertEqual(target, bench_service.radio_target(self.settings, self.config, previous=target))
        self.resolve.assert_called_once()
        self.channel.connect.assert_not_called()
        self.channel.send.assert_not_called()

    def test_radio_target_requires_an_available_adapter_with_a_positive_index(self) -> None:
        self.ifindex.side_effect = [OSError("no such device"), 0]
        reason: str
        for reason in ("unavailable", "invalid index"):
            with self.subTest(reason=reason), self.assertRaisesRegex(bench_service.AdapterChanged, "adapter"):
                bench_service.radio_target(self.settings, self.config)
        self.channel.connect.assert_not_called()

    def test_same_name_replacement_between_radio_visits_blocks_reservation(self) -> None:
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}', b'{"ok":3}',
        ]
        first: bench_service.BenchRadio
        with bench_service.open_radio(self.settings, self.config, self.lan) as first:
            self.assertIsNotNone(first.target)
        self.ifindex.return_value = 8
        with self.assertRaises(bench_service.AdapterChanged), \
                bench_service.open_radio(self.settings, self.config, self.lan, target=first.target):
            self.fail("reserved a replacement adapter")
        self.assertEqual(["hello", "reserve", "take", "close", "hello"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])

    def test_replacement_during_binding_closes_without_take_and_rechecks_route(self) -> None:
        def replace_adapter(*_args: object) -> None:
            self.ifindex.return_value = 8

        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}']
        self.probe.__enter__.return_value.setsockopt.side_effect = replace_adapter
        with self.assertRaises(bench_service.AdapterChanged), \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("took over the replacement adapter")
        self.assertEqual(["hello", "reserve", "close"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_radio_target_rejects_unusable_gateway_addresses_before_route_lookup(self) -> None:
        address: str
        for address in ("10.10.0.1", "127.0.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255"):
            with self.subTest(address=address):
                self.resolve.return_value = [(2, 1, 6, "", (address, 0))]
                with self.assertRaisesRegex(InvalidSetup, "unicast"):
                    bench_service.radio_target(self.settings, self.config)
        self.routes.assert_not_called()
        self.channel.connect.assert_not_called()

    def test_fresh_reservation_rechecks_pinned_route_without_lan_dns(self) -> None:
        visit: list[bytes] = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}']
        self.channel.recv.side_effect = visit * 2
        first: bench_service.BenchRadio
        second: bench_service.BenchRadio
        with bench_service.open_radio(self.settings, self.config, self.lan) as first:
            self.assertEqual(first.target, bench_service.RadioTarget(
                self.adapter, "192.0.2.1", bench_service.Route("eth0", self.lan), ifindex=7,
            ))
        self.resolve.side_effect = OSError("DUT off LAN while hotspot active")
        with bench_service.open_radio(self.settings, self.config, self.lan, target=first.target) as second:
            self.assertEqual(second.target, first.target)
            self.assertIsNot(second.client, first.client)
        self.resolve.assert_called_once()
        self.assertEqual(self.routes.call_count, 4)
        self.assertTrue(all(c.args[0][-1] == "192.0.2.1" for c in self.routes.call_args_list))
        self.assertEqual(self.channel.connect.call_count, 2)
        self.assertEqual(self.bench.__exit__.call_count, 2)
        self.assertEqual([json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list],
                         ["hello", "reserve", "take", "close"] * 2)

    def test_terminal_rejected_join_verifies_route_without_sending_close(self) -> None:
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"error":"association not verified"}',
        ]
        radio: bench_service.BenchRadio
        with bench_service.open_radio(self.settings, self.config, self.lan) as radio:
            with self.assertRaises(bench_service.AssociationFailed):
                radio.join()
            self.assertIsNone(radio.lease)
            with self.assertRaisesRegex(InvalidSetup, "already ended"):
                radio.scan(5.0)
        self.assertEqual([json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list],
                         ["hello", "reserve", "take", "join"])
        self.assertEqual(self.routes.call_count, 2)
        self.bench.__exit__.assert_called_once()

    def test_terminal_join_cannot_hide_route_or_service_restoration_failure(self) -> None:
        message: bytes
        final_route: bytes
        expected: str
        for message, final_route, expected in (
            (b'{"error":"association not verified"}', b'[{"dev":"eth1","prefsrc":"192.0.2.5"}]', "route changed"),
            (b'{"error":"bench service could not verify radio restoration"}', self.route, "could not verify"),
            (b'{"error":"association not verified!"}', self.route, "service error"),
        ):
            self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', message]
            self.routes.side_effect = [mock.Mock(stdout=self.route), mock.Mock(stdout=final_route)]
            radio: bench_service.BenchRadio
            exc: unittest.case._AssertRaisesContext
            with self.subTest(message=message):
                with self.assertRaisesRegex(InvalidSetup, expected) as exc, \
                        bench_service.open_radio(self.settings, self.config, self.lan) as radio:
                    radio.join()
                self.assertNotIsInstance(exc.exception, bench_service.AssociationFailed)
                self.assertEqual(json.loads(self.channel.send.call_args.args[0])["op"], "join")
        self.assertEqual(self.routes.call_count, 6)

    def test_lease_error_is_terminal_even_with_association_error_text(self) -> None:
        self.channel.recv.side_effect = [
            b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":"10.10.0.3"}',
            b'{"error":"association not verified"}',
        ]
        self.routes.side_effect = [mock.Mock(stdout=data) for data in
                                   (self.route, b'[{"dev":"wlx1122","prefsrc":"10.10.0.3"}]', self.route)]
        radio: bench_service.BenchRadio
        with self.assertRaisesRegex(InvalidSetup, "service error"), \
                bench_service.open_radio(self.settings, self.config, self.lan) as radio:
            radio.join()
            try:
                radio.client.request("lease")
            finally:
                radio.leave()
        self.assertEqual([json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list],
                         ["hello", "reserve", "take", "join", "lease"])
        self.assertEqual(self.routes.call_count, 3)

    def test_missing_close_acknowledgement_still_checks_lan_and_fails(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', ConnectionResetError()]
        with self.assertRaisesRegex(InvalidSetup, "close .*ConnectionResetError"), \
                bench_service.open_radio(self.settings, self.config, self.lan):
            pass
        self.assertEqual(self.routes.call_count, 2)
        self.bench.__exit__.assert_called_once()

    def test_changed_adapter_or_lan_path_blocks_new_reservation_before_take(self) -> None:
        self.channel.recv.return_value = b'{"ok":3}'
        target: bench_service.RadioTarget = bench_service.RadioTarget(
            self.adapter, "192.0.2.1", bench_service.Route("eth0", self.lan), ifindex=7,
        )
        self.read.side_effect = ['{"wifi_adapter":"wlan2"}', '{"wifi_adapter":"wlx1122"}']
        self.routes.side_effect = [
            mock.Mock(stdout=self.route), mock.Mock(stdout=b'[{"dev":"eth1","prefsrc":"192.0.2.5"}]'),
        ]
        change: str
        for change in ("adapter", "route"):
            with self.subTest(change=change), self.assertRaisesRegex(InvalidSetup, "changed between"), \
                    bench_service.open_radio(self.settings, self.config, self.lan, target=target):
                pass  # The context must reject the change on entry, before requesting the station.
        self.resolve.assert_not_called()
        self.assertEqual([json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list], ["hello", "hello"])

    def test_broken_pipe_diagnostic_identifies_failed_operation_without_retry(self) -> None:
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        self.channel.send.side_effect = BrokenPipeError()
        with self.assertRaisesRegex(InvalidSetup, "scan .*BrokenPipeError.*journalctl"):
            client.request("scan", milliseconds=1000)
        self.channel.send.assert_called_once()
        self.channel.recv.assert_not_called()

    def test_handshake_and_permissions(self) -> None:
        error: OSError
        expected: str
        for error, expected in ((FileNotFoundError(), "sudo ./ruuvi-bench-service install"),
                                (ConnectionRefusedError(), "missing or inactive"),
                                (PermissionError(), "id -nG"), (TimeoutError(), "systemctl status")):
            self.channel.connect.side_effect = error
            exc: unittest.case._AssertRaisesContext
            with self.assertRaisesRegex(InvalidSetup, expected) as exc, bench_service.bench_connection():
                self.fail("accepted an unavailable service")
            if isinstance(error, PermissionError):
                self.assertNotIn("sudo", str(exc.exception))
        self.channel.connect.side_effect = None
        self.channel.getsockopt.return_value = struct.pack("iII", 1, 1000, 0)
        with self.assertRaisesRegex(InvalidSetup, "not root"), bench_service.bench_connection():
            self.fail("untrusted peer")
        self.channel.send.assert_not_called()
        self.channel.getsockopt.return_value = struct.pack("iII", 1, 0, 1000)
        self.channel.recv.return_value = b'{"ok":2}'
        with self.assertRaisesRegex(InvalidSetup, "dhcp-only"), bench_service.bench_connection(dhcp=True):
            self.fail("wrong protocol")
        self.channel.recv.return_value = b'{"ok":3}'
        with bench_service.bench_connection(dhcp=True):
            self.channel.settimeout.assert_called_with(25)

    def test_unsupported_platform_requires_no_socket_access(self) -> None:
        with mock.patch("lib.bench_service.socket", spec=[]), self.assertRaisesRegex(InvalidSetup, "Linux"), \
                bench_service.bench_connection():
            self.fail("unsupported platform")
        self.channel.connect.assert_not_called()

    def test_protocol_rejects_incomplete_and_invalid_messages(self) -> None:
        message: bytes | OSError
        for message in (b"", b"X" * 1025, b"[1]", b"bad", b'{"ok":true,"ok":false}', b'{"ok":3,"other":0}',
                        b'{"error":"refused"}', b'{"scan_error":"busy"}', TimeoutError()):
            self.channel.recv.side_effect = [message]
            with self.subTest(message=str(message)[:32]), self.assertRaises(InvalidSetup):
                bench_service.BenchClient(self.channel).request("hello")
        client: bench_service.BenchClient = bench_service.BenchClient(self.channel)
        self.channel.recv.side_effect = [b'{"scan_error":"busy"}', b'{"ok":1}']
        with self.assertRaises(bench_service.ScanInterrupted):
            client.request("scan", milliseconds=500)
        with self.assertRaises(InvalidSetup):
            client.confirm("leave")
        self.channel.send.side_effect = None
        self.channel.send.return_value = 0
        with self.assertRaises(InvalidSetup):
            client.request("close")

    def test_radio_requires_only_valid_top_level_adapter(self) -> None:
        settings: str | OSError
        for settings in ('{"configure_button":{"wifi_adapter":"wlan0"}}', '[]', 'bad', FileNotFoundError(),
                         '{"wifi_adapter":"lo"}', '{"wifi_adapter":"wl0","wifi_adapter":"wl1"}',
                         '{"wifi_adapter":"../foo"}'):
            self.read.side_effect = [settings]
            with self.assertRaisesRegex(InvalidSetup, "wifi_adapter"):
                bench_service.saved_adapter(self.settings)

    def test_preflight_fails_closed(self) -> None:
        self.channel.recv.return_value = b'{"ok":3}'
        with self.assertRaisesRegex(InvalidSetup, "wifi_ssid"), bench_service.open_radio(self.settings, CONFIG, self.lan):
            self.fail("missing SSID")
        self.resolve.side_effect = OSError()
        with self.assertRaisesRegex(InvalidSetup, "resolve"), bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("no resolution")
        self.resolve.side_effect = None
        self.resolve.return_value = []
        with self.assertRaisesRegex(InvalidSetup, "one Gateway"), bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("no addresses")
        self.resolve.return_value = [(2, 1, 6, "", ("192.0.2.1", 0))]
        data: bytes
        for data in (b"[]", b"bad", b'[{"dev":"wlx1122","prefsrc":"192.0.2.5"}]',
                     b'[{"dev":"eth0","prefsrc":"192.0.2.6"}]', b'[{"dev":"eth0","flags":["linkdown"]}]'):
            self.routes.return_value.stdout = data
            with self.assertRaises(InvalidSetup), bench_service.open_radio(self.settings, self.config, self.lan):
                pass

    def test_lost_or_malformed_reservation_reply_requires_cleanup_and_lan_verification(self) -> None:
        reply: bytes | OSError
        for reply in (TimeoutError(), ConnectionResetError(), b"", b"not JSON", b'{"ok":"wlx1122","ok":true}',
                      b'{"ok":true,"extra":1}', b'{"error":" "}', b"[" * 1024, b"x" * 1025):
            with self.subTest(reply=repr(reply)[:36]):
                self.channel.reset_mock()
                self.routes.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', reply, b'{"ok":true}']
                self.routes.side_effect = [mock.Mock(stdout=self.route),
                                           mock.Mock(stdout=self.route.replace(b"eth0", b"eth1"))]
                caught: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(bench_service.RadioCleanupError, "Unverified restoration") as caught, \
                        bench_service.open_radio(self.settings, self.config, self.lan):
                    self.fail("ambiguous reservation exposed the station")
                self.assertIn("route changed", str(caught.exception))
                self.assertFalse(caught.exception.route_verified)
                self.assertEqual(["hello", "reserve"],
                                 [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
                self.assertEqual(2, self.channel.recv.call_count)
                self.assertEqual(2, self.routes.call_count)
        self.probe.__enter__.assert_not_called()

    def test_interrupted_reservation_send_or_receive_never_consumes_a_pending_reply(self) -> None:
        interrupt: KeyboardInterrupt = KeyboardInterrupt()

        def interrupt_send(packet: bytes) -> int:
            if json.loads(packet)["op"] == "reserve":
                raise interrupt
            return len(packet)

        sending: bool
        for sending in (True, False):
            with self.subTest(sending=sending):
                self.channel.reset_mock()
                self.routes.reset_mock()
                self.channel.send.side_effect = interrupt_send if sending else len
                self.channel.recv.side_effect = ([b'{"ok":3}', b'{"ok":"wlx1122"}'] if sending else
                                                 [b'{"ok":3}', interrupt, b'{"ok":true}'])
                caught: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(bench_service.RadioCleanupError, "Unverified restoration") as caught, \
                        bench_service.open_radio(self.settings, self.config, self.lan):
                    self.fail("interrupted reservation exposed the station")
                self.assertIs(caught.exception.__cause__, interrupt)
                self.assertEqual(["hello", "reserve"],
                                 [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
                self.assertEqual(1 if sending else 2, self.channel.recv.call_count)
                self.assertEqual(2, self.routes.call_count)
        self.assertEqual(2, self.bench.__exit__.call_count)

    def test_failed_reservation_send_does_not_read_or_request_a_close(self) -> None:
        def fail_send(packet: bytes) -> int:
            if json.loads(packet)["op"] == "reserve":
                raise BrokenPipeError()
            return len(packet)

        self.channel.send.side_effect = fail_send
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":true}']
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "reserve .*BrokenPipeError") as caught, \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("failed reservation exposed the station")
        self.assertTrue(caught.exception.route_verified)
        self.channel.recv.assert_called_once()
        self.assertEqual(["hello", "reserve"], [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_explicit_reservation_rejection_preserves_diagnostic_and_rechecks_lan(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"error":"USB station reservation unavailable"}']
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(InvalidSetup, "USB station reservation unavailable") as caught, \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("rejected reservation exposed the station")
        self.assertNotIsInstance(caught.exception, bench_service.RadioCleanupError)
        self.assertEqual(2, self.routes.call_count)
        self.assertEqual(["hello", "reserve"], [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])

    def test_v3_reservation_cleanup_failure_is_not_a_policy_rejection(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"error":"bench service could not verify radio restoration"}']
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "could not verify radio restoration"), \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("failed cleanup exposed the station")
        self.assertEqual(2, self.routes.call_count)
        self.assertEqual(2, self.channel.send.call_count)

    def test_assessment_reservation_error_requires_explicit_restoration_and_unchanged_lan(self) -> None:
        reply: bytes
        restored: bool
        for reply, restored in ((b'{"error":"reserve failed","restored":true}', True),
                                (b'{"error":"reserve failed","restored":false}', False),
                                (b'{"error":"reserve failed","restored":1}', False),
                                (b'{"error":"","restored":true}', False),
                                (b'{"error":"reserve failed"}', False)):
            with self.subTest(reply=reply):
                self.routes.reset_mock()
                self.channel.reset_mock()
                self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":7}', reply]
                caught: unittest.case._AssertRaisesContext
                with self.assertRaises(InvalidSetup) as caught, bench_service.open_radio(
                    self.settings, self.config, self.lan, reference=("02:11:22:33:44:55", 2422),
                ):
                    self.fail("failed reservation exposed the station")
                if restored:
                    self.assertNotIsInstance(caught.exception, bench_service.RadioCleanupError)
                    self.assertIn("reserve failed", str(caught.exception))
                else:
                    self.assertIsInstance(caught.exception, bench_service.RadioCleanupError)
                self.assertEqual(2, self.routes.call_count)
                self.assertEqual(["hello", "assessment", "reserve"],
                                 [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])

    def test_wrong_adapter_in_successful_reservation_requires_close_before_take(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlan2"}', b'{"ok":true}']
        with self.assertRaisesRegex(InvalidSetup, "Unexpected reserved"), \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("unexpected adapter was accepted")
        self.assertEqual(["hello", "reserve", "close"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.routes.call_count)
        self.probe.__enter__.assert_not_called()

    def test_bind_probe_failure_is_preserved_after_acknowledged_cleanup(self) -> None:
        denied: PermissionError = PermissionError()
        self.probe.__enter__.return_value.setsockopt.side_effect = denied
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}']
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(InvalidSetup, "cannot bind") as caught, \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("failed probe exposed the station")
        self.assertIs(caught.exception.__cause__, denied)
        self.assertEqual(["hello", "reserve", "close"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(3, self.channel.recv.call_count)
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_bind_probe_failure_cannot_hide_unconfirmed_close_or_changed_route(self) -> None:
        self.probe.__enter__.return_value.setsockopt.side_effect = AttributeError()
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', TimeoutError()]
        self.routes.side_effect = [mock.Mock(stdout=self.route), mock.Mock(stdout=self.route.replace(b"eth0", b"eth1"))]
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(bench_service.RadioCleanupError, "close.*TimeoutError.*route changed") as caught, \
                bench_service.open_radio(self.settings, self.config, self.lan):
            self.fail("failed probe exposed the station")
        self.assertIn("cannot bind", str(caught.exception.__context__))
        self.assertEqual(["hello", "reserve", "close"],
                         [json.loads(c.args[0])["op"] for c in self.channel.send.call_args_list])
        self.assertEqual(2, self.routes.call_count)
        self.bench.__exit__.assert_called_once()

    def test_rejects_invalid_scan_lease_and_route(self) -> None:
        radio: bench_service.BenchRadio = bench_service.BenchRadio(bench_service.BenchClient(self.channel), self.adapter)
        self.channel.recv.side_effect = [
            b'{"ok":["bad","2412"]}', b'{"ok":["01:00:00:00:00:01","2412"]}', b'{"ok":["02:12:34:56:78:90","5180"]}',
            b'{"ok":"10.10.0.255"}', b'{"ok":"10.10.0.4"}', b'{"ok":"10.10.0.4"}',
        ]
        with self.assertRaises(InvalidSetup):
            radio.scan(0)
        idx: int
        for idx in range(3):
            with self.subTest(scan=idx), self.assertRaises(InvalidSetup):
                radio.scan(1.0)
        with self.assertRaisesRegex(InvalidSetup, "DHCP"):
            radio.join()
        with self.assertRaisesRegex(InvalidSetup, "route"):
            radio.join()
        session: requests.Session
        with requests.Session() as session:
            with self.assertRaises(InvalidSetup):
                radio.bind(session)
            radio.lease = self.lease
            radio.bind(session)
            with self.assertRaisesRegex(InvalidSetup, "changed"):
                session.get_adapter("http://").send(requests.Request("GET", "http://10.10.0.1/auth").prepare())

    def test_route_restoration_checked_on_exit(self) -> None:
        self.channel.recv.side_effect = [b'{"ok":3}', b'{"ok":"wlx1122"}', b'{"ok":true}', b'{"ok":true}']
        self.routes.side_effect = [mock.Mock(stdout=data) for data in
                                   (self.route, b'[{"dev":"eth1","prefsrc":"192.0.2.5"}]')]
        with self.assertRaisesRegex(InvalidSetup, "route changed"), bench_service.open_radio(self.settings, self.config, self.lan):
            pass
        self.bench.__exit__.assert_called_once()


class SerialDutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.evidence: RecordingEvidence = RecordingEvidence()
        self.port: serial_dut.SerialPort = serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523)
        self.rom: mock.Mock = mock.Mock(spec=serial_dut.Esp32Rom)
        self.rom.read_mac.return_value = (17, 34, 51, 68, 85, 102)
        self.factory: mock.Mock = mock.Mock(return_value=self.rom)
        self.loader: mock.Mock = mock.Mock(return_value=self.factory)

    def test_discovery_selects_only_one_matching_vid(self) -> None:
        other: serial_dut.SerialPort = serial_dut.SerialPort("/dev/ttyACM0", 0x1234, 0x9999)
        missing_usb: serial_dut.SerialPort = serial_dut.SerialPort("/dev/ttyS0", None, None)
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            enumerate_fn=lambda: (missing_usb, self.port, other),
        )
        self.assertEqual(self.port, transport.discover())
        enumeration: mock.Mock = mock.Mock(return_value=(other,))
        with self.assertRaisesRegex(InvalidSetup, "found 0 matches.*ttyACM0"):
            serial_dut.discover_serial_port(enumeration)
        enumeration.return_value = (self.port, serial_dut.SerialPort("/dev/ttyUSB1", 0x1A86, 1))
        with self.assertRaisesRegex(InvalidSetup, "found 2 matches.*ttyUSB0.*ttyUSB1"):
            serial_dut.discover_serial_port(enumeration)
        enumeration.side_effect = OSError("USB enumeration failed")
        with self.assertRaisesRegex(OSError, "USB enumeration failed"):
            serial_dut.discover_serial_port(enumeration)

    def test_preflight_versions_missing_modules_and_default_enumerator(self) -> None:
        importer: mock.Mock = mock.Mock(side_effect=[
            mock.Mock(__version__="4.8.1"), mock.Mock(__version__="3.5"),
        ])
        versions: serial_dut.SerialVersions = serial_dut.preflight_serial(importer)
        self.assertEqual(serial_dut.SerialVersions("4.8.1", "3.5"), versions)
        self.assertEqual([mock.call("esptool"), mock.call("serial")], importer.call_args_list)
        importer.side_effect = ImportError("esptool unavailable")
        with self.assertRaisesRegex(ImportError, "unavailable"):
            serial_dut.preflight_serial(importer)
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(preflight_fn=lambda: versions)
        self.assertEqual(versions, transport.preflight())
        module: mock.Mock = mock.Mock()
        module.comports.return_value = (self.port,)
        importer = mock.Mock(return_value=module)
        self.assertEqual((self.port,), serial_dut.enumerate_ports(importer))
        importer.assert_called_once_with("serial.tools.list_ports")
        module.comports.assert_called_once_with()

    def test_preflight_prefers_imported_esptool_without_a_subprocess(self) -> None:
        importer: mock.Mock = mock.Mock(side_effect=[
            mock.Mock(__version__="4.8.1"), mock.Mock(__version__="3.5"),
        ])
        finder: mock.Mock = mock.Mock()
        command: mock.Mock = mock.Mock()
        result: serial_dut.SerialVersions = serial_dut.preflight_serial(importer, finder, command)
        self.assertEqual(serial_dut.SerialVersions("4.8.1", "3.5"), result)
        finder.assert_not_called()
        command.assert_not_called()

    def test_preflight_accepts_both_path_entry_points_and_records_source(self) -> None:
        executable: str
        for executable in ("esptool", "esptool.py"):
            with self.subTest(executable=executable):
                path: str = f"/opt/esp idf/{executable}"
                importer: mock.Mock = mock.Mock(side_effect=[
                    ModuleNotFoundError("No module named 'esptool'", name="esptool"),
                    mock.Mock(__version__="3.5"),
                ])
                finder: mock.Mock = mock.Mock(side_effect=[path] if executable == "esptool" else [None, path])
                command: mock.Mock = mock.Mock(return_value=subprocess.CompletedProcess(
                    [path, "version"], 0, stdout="esptool.py v3.1-dev\n3.1-dev\n", stderr="",
                ))
                result: serial_dut.SerialVersions = serial_dut.preflight_serial(importer, finder, command)
                self.assertEqual(serial_dut.SerialVersions("3.1-dev", "3.5", path), result)
                self.assertEqual([mock.call("esptool"), mock.call("serial")], importer.call_args_list)
                expected_search: list[mock._Call] = [mock.call("esptool")]
                if executable == "esptool.py":
                    expected_search.append(mock.call("esptool.py"))
                self.assertEqual(expected_search, finder.call_args_list)
                command.assert_called_once_with(
                    [path, "version"], capture_output=True, text=True, timeout=10.0, check=True,
                )

    def test_preflight_reports_missing_module_and_path_executable(self) -> None:
        importer: mock.Mock = mock.Mock(side_effect=ModuleNotFoundError("esptool missing", name="esptool"))
        finder: mock.Mock = mock.Mock(return_value=None)
        command: mock.Mock = mock.Mock()
        with self.assertRaisesRegex(InvalidSetup, "neither esptool nor esptool.py is on PATH"):
            serial_dut.preflight_serial(importer, finder, command)
        command.assert_not_called()

    def test_preflight_does_not_mask_missing_internal_or_pyserial_dependencies(self) -> None:
        importer: mock.Mock = mock.Mock(side_effect=ModuleNotFoundError("reedsolo missing", name="reedsolo"))
        finder: mock.Mock = mock.Mock()
        command: mock.Mock = mock.Mock()
        with self.assertRaisesRegex(ModuleNotFoundError, "reedsolo missing"):
            serial_dut.preflight_serial(importer, finder, command)
        finder.assert_not_called()
        command.assert_not_called()
        importer.side_effect = [mock.Mock(__version__="4.8.1"), ModuleNotFoundError("serial missing", name="serial")]
        with self.assertRaisesRegex(ModuleNotFoundError, "serial missing"):
            serial_dut.preflight_serial(importer, finder, command)
        finder.assert_not_called()
        command.assert_not_called()
        importer.side_effect = [
            ModuleNotFoundError("esptool missing", name="esptool"),
            ModuleNotFoundError("serial missing", name="serial"),
        ]
        finder.return_value = "/opt/esptool.py"
        command.return_value = subprocess.CompletedProcess(["/opt/esptool.py", "version"], 0, stdout="3.1-dev\n")
        with self.assertRaisesRegex(ModuleNotFoundError, "serial missing"):
            serial_dut.preflight_serial(importer, finder, command)

    def test_preflight_rejects_failed_timed_out_or_empty_version_command(self) -> None:
        error: Exception
        for error in (
            OSError("cannot execute"), subprocess.TimeoutExpired(["esptool.py", "version"], 10),
            subprocess.CalledProcessError(1, ["esptool.py", "version"]),
        ):
            with self.subTest(error=error):
                importer: mock.Mock = mock.Mock(side_effect=ModuleNotFoundError("missing", name="esptool"))
                finder: mock.Mock = mock.Mock(return_value="/opt/esptool.py")
                command: mock.Mock = mock.Mock(side_effect=error)
                context: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(InvalidSetup, "esptool version preflight failed") as context:
                    serial_dut.preflight_serial(importer, finder, command)
                self.assertIs(error, context.exception.__cause__)
                importer.assert_called_once_with("esptool")
        command = mock.Mock(return_value=subprocess.CompletedProcess(["esptool.py", "version"], 0, stdout=" \n"))
        with self.assertRaisesRegex(InvalidSetup, "produced no version"):
            serial_dut.preflight_serial(importer, finder, command)

    def test_windows_open_sets_both_states_before_open(self) -> None:
        module: mock.Mock = mock.Mock()
        serial: mock.Mock = module.Serial.return_value

        def inspect_open() -> None:
            self.assertFalse(serial.dtr)
            self.assertFalse(serial.rts)
            self.assertEqual("/dev/ttyUSB0", serial.port)

        serial.open.side_effect = inspect_open
        importer: mock.Mock = mock.Mock(return_value=module)
        with mock.patch.object(os, "name", "nt"):
            self.assertIs(serial, serial_dut.open_serial("/dev/ttyUSB0", 115200, 0.25, importer))
        importer.assert_called_once_with("serial")
        module.Serial.assert_called_once_with(port=None, baudrate=115200, timeout=0.25)
        serial.open.assert_called_once_with()

    def test_posix_open_releases_both_lines_once_and_preserves_explicit_control(self) -> None:
        import fcntl
        import termios

        master: int
        slave: int
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        ioctl: mock.Mock
        with mock.patch.object(fcntl, "ioctl") as ioctl:
            connection: serial_dut.SerialConnection = serial_dut.open_serial(os.ttyname(slave), 115200, 0.25)
            self.addCleanup(connection.close)
            self.assertFalse(connection.dtr or connection.rts)
            mask: bytes = struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS)
            ioctl.assert_called_once_with(mock.ANY, termios.TIOCMBIC, mask)
            descriptor: int = ioctl.call_args.args[0]
            ioctl.reset_mock()
            connection.rts = True
            connection.dtr = True
            connection.rts = False
            connection.dtr = False
            self.assertEqual([
                mock.call(descriptor, termios.TIOCMBIS, struct.pack("I", termios.TIOCM_RTS)),
                mock.call(descriptor, termios.TIOCMBIS, struct.pack("I", termios.TIOCM_DTR)),
                mock.call(descriptor, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_RTS)),
                mock.call(descriptor, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR)),
            ], ioctl.call_args_list)
            connection.close()
            with self.assertRaisesRegex(InvalidSetup, "disconnected during reset"):
                connection.open()

    def test_unsupported_line_control_aborts_before_rom_connection(self) -> None:
        import errno
        import fcntl

        master: int
        slave: int
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"), rom_loader=self.loader,
        )
        port: serial_dut.SerialPort = serial_dut.SerialPort(os.ttyname(slave), 0x1A86, 0x7523)
        with mock.patch.object(fcntl, "ioctl", side_effect=OSError(errno.ENOTTY, "unsupported")), \
                self.assertRaisesRegex(InvalidSetup, "CH340 DTR/RTS"):
            transport.capture(port, self.evidence)
        self.factory.assert_not_called()

    def test_reset_sequence_bounded_reads_raw_evidence_and_close(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        opener: mock.Mock = mock.Mock(return_value=serial)
        clock: mock.Mock = mock.Mock(side_effect=[0.0, 0.0, 0.3, 0.49, 0.5])
        sleep: mock.Mock = mock.Mock()
        command: mock.Mock = mock.Mock(side_effect=AssertionError("unexpected subprocess"))
        preflight: mock.Mock = mock.Mock(return_value=serial_dut.SerialVersions("4.8.1", "3.5"))
        order: mock.Mock = mock.Mock()
        order.attach_mock(opener, "open")
        order.attach_mock(self.factory, "factory")
        order.attach_mock(self.rom, "rom")
        order.attach_mock(serial, "uart")

        def read(size: int) -> bytes:
            self.assertEqual(4096, size)
            self.assertGreater(serial.timeout, 0)
            self.assertLessEqual(serial.timeout, 0.25)
            self.assertIn(("ESPTOOL RESET RESULT", serial_dut.SerialCommandResult(
                0, "MAC: 11:22:33:44:55:66\n", "",
            )), self.evidence.entries)
            return b"boot\xff\r\n"

        serial.read.side_effect = read
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=opener, monotonic=clock, sleep=sleep, preflight_fn=preflight,
            run_command=command, rom_loader=self.loader,
        )
        self.assertEqual(serial_dut.SerialVersions("4.8.1", "3.5"), transport.preflight())
        result: str = transport.capture(self.port, self.evidence, duration=0.5)
        self.assertEqual([
            mock.call.open("/dev/ttyUSB0", 115200, 0.25),
            mock.call.factory(serial, 115200),
            mock.call.rom.connect(mode="default_reset", attempts=3),
            mock.call.rom.read_mac(),
            mock.call.rom.hard_reset(),
            mock.call.uart.read(4096), mock.call.uart.read(4096), mock.call.uart.read(4096),
            mock.call.uart.close(),
        ], order.mock_calls)
        preflight.assert_called_once_with()
        self.loader.assert_called_once_with(preflight.return_value)
        self.assertIn(("ESPTOOL RESET COMMAND", {
            "api": "ESP32ROM", "port": "/dev/ttyUSB0", "baud": 115200, "attempts": 3,
            "sequence": ("default_reset", "read_mac", "hard_reset"),
        }), self.evidence.entries)
        opener.assert_called_once_with("/dev/ttyUSB0", 115200, 0.25)
        sleep.assert_not_called()
        self.assertEqual("boot\\xff\r\n" * 3, result)
        self.assertEqual(3, serial.read.call_count)
        serial.reset_input_buffer.assert_not_called()
        serial.close.assert_called_once_with()
        self.assertIn(("RAW BOOT CONSOLE", result), self.evidence.entries)

    def test_first_boot_bytes_queued_by_reset_survive_until_read(self) -> None:
        import fcntl
        import termios

        master: int
        slave: int
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        port: serial_dut.SerialPort = serial_dut.SerialPort(os.ttyname(slave), 0x1A86, 0x7523)
        banner: bytes = b"rst:0x1 (POWERON_RESET)\r\n"
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"), rom_loader=self.loader,
        )
        self.rom.hard_reset.side_effect = lambda: os.write(master, banner)
        flush: mock.Mock
        with mock.patch.object(fcntl, "ioctl"), mock.patch.object(termios, "tcflush", wraps=termios.tcflush) as flush:
            text: str = transport.capture(port, self.evidence, duration=1.0, stop_when=lambda s: s.endswith("\n"))
            # Only pySerial's initial open can clear the receive queue.
            flush.assert_called_once_with(mock.ANY, termios.TCIFLUSH)
        self.assertEqual(banner.decode(), text)
        self.rom.hard_reset.assert_called_once_with()
        self.assertFalse(self.factory.call_args.args[0].is_open)

    def test_public_reset_does_not_open_serial_capture(self) -> None:
        command: mock.Mock = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout="Hard resetting via RTS pin...\n", stderr="",
        ))
        opener: mock.Mock = mock.Mock()
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=opener, preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
            run_command=command, python_executable="/test/python", rom_loader=self.loader,
        )
        transport.reset(self.port, self.evidence)
        expected_command: list[str] = [
            "/test/python", "-m", "esptool", "--port", "/dev/ttyUSB0", "--baud", "460800", "--before",
            "default_reset", "--after", "hard_reset", "read_mac",
        ]
        command.assert_called_once_with(expected_command, capture_output=True, text=True, timeout=20.0, check=False)
        self.assertIn(("ESPTOOL RESET COMMAND", tuple(expected_command)), self.evidence.entries)
        self.assertIn(("ESPTOOL RESET RESULT", serial_dut.SerialCommandResult(
            0, "Hard resetting via RTS pin...\n", "",
        )), self.evidence.entries)
        opener.assert_not_called()
        self.loader.assert_not_called()

    def test_observe_after_external_reset_reads_without_second_reset(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        serial.read.side_effect = [
            b'I (14319) ruuvi_gateway: ### Start mDNS: Hostname: "RuuviGate',
            b'way9C2C"\n',
        ]
        command: mock.Mock = mock.Mock()
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=mock.Mock(return_value=serial), monotonic=lambda: 0.0,
            run_command=command,
        )
        marker: str = '### Start mDNS: Hostname: "RuuviGateway9C2C"\n'
        text: str = transport.observe(
            self.port, self.evidence, 30.0, stop_when=lambda value: marker in value,
        )
        self.assertIn(marker, text)
        self.assertEqual(2, serial.read.call_count)
        command.assert_not_called()
        serial.close.assert_called_once_with()
        self.assertIn(("RAW BOOT CONSOLE", text), self.evidence.entries)

    def test_capture_early_stop_receives_accumulated_text_and_closes(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        serial.read.side_effect = [b"first\nsec", b"ond\n", AssertionError("read beyond completion")]
        stop: mock.Mock = mock.Mock(side_effect=[False, True])
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=mock.Mock(return_value=serial), monotonic=lambda: 0.0,
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
            rom_loader=self.loader,
        )
        self.assertEqual("first\nsecond\n", transport.capture(self.port, self.evidence, stop_when=stop))
        self.assertEqual([mock.call("first\nsec"), mock.call("first\nsecond\n")], stop.call_args_list)
        self.assertEqual(2, serial.read.call_count)
        self.assertIn(("RAW BOOT CONSOLE", "first\nsecond\n"), self.evidence.entries)
        serial.close.assert_called_once_with()

    def test_capture_incomplete_stop_times_out_and_callback_error_closes(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        serial.read.return_value = b"partial"
        stop: mock.Mock = mock.Mock(return_value=False)
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=mock.Mock(return_value=serial), monotonic=mock.Mock(side_effect=[0.0, 0.0, 30.0]),
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
            rom_loader=self.loader,
        )
        self.assertEqual("partial", transport.capture(self.port, self.evidence, stop_when=stop))
        stop.assert_called_once_with("partial")
        serial.close.assert_called_once_with()
        serial.reset_mock()
        transport.monotonic = lambda: 0.0
        stop.side_effect = ValueError("predicate failed")
        with self.assertRaisesRegex(ValueError, "predicate failed"):
            transport.capture(self.port, self.evidence, stop_when=stop)
        serial.close.assert_called_once_with()
        self.assertIn(("RAW BOOT CONSOLE", "partial"), self.evidence.entries)

    def test_path_reset_uses_resolved_executable(self) -> None:
        command: mock.Mock = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="reset", stderr=""))
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=mock.Mock(),
            preflight_fn=lambda: serial_dut.SerialVersions("3.1-dev", "3.5", "/opt/esp idf/esptool.py"),
            run_command=command,
        )
        transport.reset(self.port, self.evidence)
        command.assert_called_once_with([
            "/opt/esp idf/esptool.py", "--port", "/dev/ttyUSB0", "--baud", "460800", "--before", "default_reset",
            "--after", "hard_reset", "read_mac",
        ], capture_output=True, text=True, timeout=20.0, check=False)

    def test_path_capture_uses_standalone_rom_and_preserves_partial_log_on_read_failure(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        serial.read.side_effect = [b"partial", OSError("read failed")]
        path: str = "/opt/esp idf/esptool.py"
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=mock.Mock(return_value=serial), monotonic=lambda: 0.0,
            preflight_fn=lambda: serial_dut.SerialVersions("3.1-dev", "3.5", path),
        )
        load: mock.Mock
        with mock.patch.object(serial_dut.runpy, "run_path", return_value={"ESP32ROM": self.factory}) as load, \
                self.assertRaisesRegex(OSError, "read failed"):
            transport.capture(self.port, self.evidence)
        load.assert_called_once_with(path)
        self.factory.assert_called_once_with(serial, 115200)
        self.rom.hard_reset.assert_called_once_with()
        serial.close.assert_called_once_with()
        self.assertIn(("RAW BOOT CONSOLE", "partial"), self.evidence.entries)

    def test_incompatible_path_tool_stops_before_opening_uart(self) -> None:
        opener: mock.Mock = mock.Mock()
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=opener, preflight_fn=lambda: serial_dut.SerialVersions("3.1-dev", "3.5", "/opt/esptool"),
        )
        namespace: dict[str, None]
        for namespace in ({}, {"ESP32ROM": None}):
            with self.subTest(namespace=namespace), \
                    mock.patch.object(serial_dut.runpy, "run_path", return_value=namespace), \
                    self.assertRaisesRegex(InvalidSetup, "ESP32ROM"):
                transport.capture(self.port, self.evidence)
        opener.assert_not_called()

    def test_capture_requires_available_timeout_before_open_even_after_preflight(self) -> None:
        opener: mock.Mock = mock.Mock()
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=opener, rom_loader=self.loader, preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
        )
        with mock.patch.object(threading, "main_thread", return_value=mock.Mock()), \
                self.assertRaisesRegex(InvalidSetup, "main thread"):
            transport.preflight()
        self.loader.assert_not_called()
        transport.preflight()
        arm: mock.Mock
        with mock.patch.object(signal, "getitimer", return_value=(0.3, 0.0)), \
                mock.patch.object(signal, "setitimer") as arm:
            with self.assertRaisesRegex(InvalidSetup, "unused real-time"):
                transport.capture(self.port, self.evidence)
            arm.assert_not_called()
        opener.assert_not_called()

    def test_rom_errors_release_loader_and_close_without_accepting_console(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=mock.Mock(return_value=serial), rom_loader=self.loader,
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
        )
        stage: str
        error: BaseException
        for stage, error in (("connect", OSError("no loader")), ("read_mac", SystemExit(1)),
                             ("hard_reset", OSError("lost USB")), ("read_mac", KeyboardInterrupt())):
            with self.subTest(stage=stage, error=error):
                serial.reset_mock()
                rom: mock.Mock = mock.Mock(spec=serial_dut.Esp32Rom)
                rom.read_mac.return_value = (17, 34, 51, 68, 85, 102)
                self.factory.return_value = rom
                getattr(rom, stage).side_effect = error
                with self.assertRaises(KeyboardInterrupt if isinstance(error, KeyboardInterrupt) else InvalidSetup):
                    transport.capture(self.port, self.evidence)
                rom.hard_reset.assert_called_once_with()
                serial.read.assert_not_called()
                serial.close.assert_called_once_with()
                self.assertEqual("ESPTOOL RESET RESULT", self.evidence.entries[-1][0])
                result: serial_dut.SerialCommandResult = self.evidence.entries[-1][1]
                self.assertIsNone(result.return_code)
                self.assertIn(type(error).__name__, result.stderr)
        self.factory.return_value = self.rom
        self.rom.read_mac.return_value = (1, 2)
        with self.assertRaisesRegex(InvalidSetup, "invalid ESP32 read_mac"):
            transport.capture(self.port, self.evidence)
        self.rom.hard_reset.assert_called_once_with()

    def _capture_transport(self, serial: mock.Mock) -> serial_dut.SerialTransport:
        return serial_dut.SerialTransport(
            open_fn=mock.Mock(return_value=serial), rom_loader=self.loader,
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
        )

    def test_rom_factory_failure_restores_timer_without_attempting_recovery(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = self._capture_transport(serial)
        previous: int | Callable[..., None] | None = signal.getsignal(signal.SIGALRM)
        self.factory.side_effect = OSError("ROM initialization failed")
        with self.assertRaisesRegex(InvalidSetup, "ROM initialization failed"):
            transport.capture(self.port, self.evidence)
        self.rom.hard_reset.assert_not_called()
        serial.read.assert_not_called()
        serial.close.assert_called_once_with()
        self.assertEqual((0.0, 0.0), signal.getitimer(signal.ITIMER_REAL))
        self.assertIs(previous, signal.getsignal(signal.SIGALRM))
        self.assertNotIn("Recovery failed", self.evidence.entries[-1][1].stderr)

    def test_reset_timeout_keeps_partial_output_and_restores_timer(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = self._capture_transport(serial)
        previous: int | Callable[..., None] | None = signal.getsignal(signal.SIGALRM)

        def timeout() -> None:
            print("reading")
            print("diagnostic", file=sys.stderr)
            signal.raise_signal(signal.SIGALRM)

        self.rom.read_mac.side_effect = timeout
        timer: mock.Mock
        clock: mock.Mock
        with mock.patch.object(serial_dut, "time") as clock, mock.patch.object(signal, "setitimer") as timer:
            clock.monotonic.return_value = 100.0
            with self.assertRaisesRegex(InvalidSetup, "timed out during ROM exchange"):
                transport.capture(self.port, self.evidence)
            self.assertEqual([
                mock.call(signal.ITIMER_REAL, 18.0), mock.call(signal.ITIMER_REAL, 0),
                mock.call(signal.ITIMER_REAL, 2.0), mock.call(signal.ITIMER_REAL, 0),
            ], timer.call_args_list)
        self.assertIs(previous, signal.getsignal(signal.SIGALRM))
        self.rom.hard_reset.assert_called_once_with()
        serial.close.assert_called_once_with()
        serial.read.assert_not_called()
        result: serial_dut.SerialCommandResult = self.evidence.entries[-1][1]
        self.assertIn("reading", result.stdout)
        self.assertIn("diagnostic", result.stderr)
        self.assertIn("timed out", result.stderr)

    def test_real_rom_alarm_still_interrupts_slow_recovery_and_closes_uart(self) -> None:
        previous: int | Callable[..., None] | None = signal.getsignal(signal.SIGALRM)
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = self._capture_transport(serial)
        events: list[str] = []

        def stall(operation: str) -> None:
            events.append(operation)
            print(f"started {operation}")
            # A finite fallback keeps this regression bounded even if the alarm is missing.
            time.sleep(1.0)
            events.append(f"finished {operation}")

        stage: str
        for stage in ("connect", "read_mac"):
            with self.subTest(stage=stage), mock.patch.object(serial_dut, "RESET_TIMEOUT_SECONDS", 0.4):
                events.clear()
                serial.reset_mock()
                rom: mock.Mock = mock.Mock(spec=serial_dut.Esp32Rom)
                self.factory.return_value = rom
                getattr(rom, stage).side_effect = lambda operation=stage, **_: stall(operation)
                rom.hard_reset.side_effect = lambda: stall("recovery")
                caught: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(InvalidSetup, "timed out") as caught:
                    transport.capture(self.port, self.evidence)
                self.assertEqual([stage, "recovery"], events)
                self.assertIn("ROM exchange", str(caught.exception.__cause__))
                rom.hard_reset.assert_called_once_with()
                serial.read.assert_not_called()
                serial.close.assert_called_once_with()
                self.assertEqual((0.0, 0.0), signal.getitimer(signal.ITIMER_REAL))
                self.assertIs(previous, signal.getsignal(signal.SIGALRM))
                result: serial_dut.SerialCommandResult = self.evidence.entries[-1][1]
                self.assertIsNone(result.return_code)
                self.assertIn(f"started {stage}", result.stdout)
                self.assertIn("started recovery", result.stdout)
                self.assertIn("timed out during ROM exchange", result.stderr)
                self.assertIn("timed out during hard_reset", result.stderr)

    def test_failed_recovery_preserves_original_error_or_cancellation(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = self._capture_transport(serial)
        self.rom.hard_reset.side_effect = OSError("cannot release RTS")
        self.rom.read_mac.side_effect = OSError("read failed")
        caught: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(InvalidSetup, "read failed") as caught:
            transport.capture(self.port, self.evidence)
        self.assertIs(self.rom.read_mac.side_effect, caught.exception.__cause__)
        result: serial_dut.SerialCommandResult = self.evidence.entries[-1][1]
        self.assertIn("read failed", result.stderr)
        self.assertIn("cannot release RTS", result.stderr)

        self.rom.read_mac.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            transport.capture(self.port, self.evidence)
        self.assertEqual(2, self.rom.hard_reset.call_count)
        self.assertEqual(2, serial.close.call_count)
        serial.read.assert_not_called()

    def test_late_rom_return_caps_or_skips_recovery_at_the_original_deadline(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = self._capture_transport(serial)
        clock: mock.Mock = mock.Mock()
        elapsed: float

        def late_mac() -> tuple[int, ...]:
            # Model delayed signal delivery or a tool that returns after swallowing the first alarm.
            clock.monotonic.return_value = elapsed
            return 17, 34, 51, 68, 85, 102

        self.rom.read_mac.side_effect = late_mac
        timer: mock.Mock
        for elapsed in (19.75, 20.0):
            with self.subTest(elapsed=elapsed), mock.patch.object(serial_dut, "time", clock), \
                    mock.patch.object(signal, "setitimer") as timer:
                serial.reset_mock()
                self.rom.hard_reset.reset_mock()
                clock.monotonic.return_value = 0.0
                with self.assertRaisesRegex(InvalidSetup, "timed out during ROM exchange"):
                    transport.capture(self.port, self.evidence)
                if elapsed < 20.0:
                    self.rom.hard_reset.assert_called_once_with()
                    self.assertIn(mock.call(signal.ITIMER_REAL, 0.25), timer.call_args_list)
                else:
                    self.rom.hard_reset.assert_not_called()
                    self.assertIn("timed out during hard_reset", self.evidence.entries[-1][1].stderr)
                serial.read.assert_not_called()
                serial.close.assert_called_once_with()

    def test_slow_hard_reset_after_successful_mac_read_is_not_retried(self) -> None:
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport: serial_dut.SerialTransport = self._capture_transport(serial)
        self.rom.hard_reset.side_effect = lambda: time.sleep(1.0)
        with mock.patch.object(serial_dut, "HARD_RESET_TIMEOUT_SECONDS", 0.1), \
                self.assertRaisesRegex(InvalidSetup, "timed out during hard_reset"):
            transport.capture(self.port, self.evidence)
        self.rom.hard_reset.assert_called_once_with()
        serial.close.assert_called_once_with()
        serial.read.assert_not_called()
        result: serial_dut.SerialCommandResult = self.evidence.entries[-1][1]
        self.assertIn("MAC: 11:22:33:44:55:66", result.stdout)
        self.assertIsNone(result.return_code)
        self.assertEqual((0.0, 0.0), signal.getitimer(signal.ITIMER_REAL))

    def test_reset_errors_prevent_open_and_preserve_command_output(self) -> None:
        error: Exception
        expected: serial_dut.SerialCommandResult
        for error, expected in (
            (OSError("cannot execute"), serial_dut.SerialCommandResult(None, "", "")),
            (subprocess.TimeoutExpired("esptool", 20, output=b"partial\xff", stderr=b"timeout"),
             serial_dut.SerialCommandResult(None, "partial\\xff", "timeout")),
            (subprocess.CalledProcessError(2, "esptool", output="partial", stderr="failed"),
             serial_dut.SerialCommandResult(2, "partial", "failed")),
        ):
            opener: mock.Mock = mock.Mock()
            command: mock.Mock = mock.Mock(side_effect=error)
            transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
                open_fn=opener, run_command=command,
                preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
            )
            context: unittest.case._AssertRaisesContext
            with self.subTest(error=error):
                with self.assertRaisesRegex(InvalidSetup, "read_mac/reset failed") as context:
                    transport.reset(self.port, self.evidence)
                self.assertIs(error, context.exception.__cause__)
                self.assertIn(("ESPTOOL RESET RESULT", expected), self.evidence.entries)
                opener.assert_not_called()
        command.side_effect = None
        command.return_value = subprocess.CompletedProcess([], 2, stdout="download mode", stderr="connection failed")
        with self.assertRaisesRegex(InvalidSetup, "exited with status 2"):
            transport.reset(self.port, self.evidence)
        self.assertIn(("ESPTOOL RESET RESULT", serial_dut.SerialCommandResult(
            2, "download mode", "connection failed",
        )), self.evidence.entries)
        opener.assert_not_called()

    def test_invalid_capture_and_observe_durations_do_not_touch_hardware(self) -> None:
        opener: mock.Mock = mock.Mock()
        command: mock.Mock = mock.Mock()
        preflight: mock.Mock = mock.Mock()
        clock: mock.Mock = mock.Mock()
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=opener, run_command=command, preflight_fn=preflight, monotonic=clock,
        )
        duration: Any
        operation: Callable[..., str]
        operations: tuple[Callable[..., str], ...] = (transport.capture, transport.observe)
        durations: tuple[Any, ...] = (None, "1", "invalid", True, False, 1 + 2j, [], {},
                                      0, -1, float("inf"), float("-inf"), float("nan"))
        for operation in operations:
            for duration in durations:
                with self.subTest(operation=operation, duration=duration), \
                        self.assertRaisesRegex(InvalidSetup, "duration must be finite and positive"):
                    operation(self.port, self.evidence, duration)
        opener.assert_not_called()
        command.assert_not_called()
        preflight.assert_not_called()
        clock.assert_not_called()
        self.assertEqual([], self.evidence.entries)

    def test_open_failure_and_logging_failure(self) -> None:
        opener: mock.Mock = mock.Mock(side_effect=OSError("port busy"))
        command: mock.Mock = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="reset", stderr=""))
        transport: serial_dut.SerialTransport = serial_dut.SerialTransport(
            open_fn=opener, run_command=command, rom_loader=self.loader,
            preflight_fn=lambda: serial_dut.SerialVersions("4.8.1", "3.5"),
        )
        with self.assertRaisesRegex(OSError, "port busy"):
            transport.capture(self.port, self.evidence)
        command.reset_mock()
        with mock.patch.object(self.evidence, "write", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            transport.capture(self.port, self.evidence)
        command.assert_not_called()
        self.assertEqual(1, opener.call_count)
        serial: mock.Mock = mock.Mock(spec=serial_dut.SerialConnection)
        transport.open_fn = mock.Mock(return_value=serial)
        transport.monotonic = mock.Mock(side_effect=[0.0, 30.0])
        with mock.patch.object(self.evidence, "write", side_effect=[None, None, None, OSError("disk full")]), \
                self.assertRaisesRegex(OSError, "disk full"):
            transport.capture(self.port, self.evidence)
        serial.close.assert_called_once_with()


class NetScanTests(unittest.TestCase):
    def test_progress_tail_uses_last_complete_record(self) -> None:
        first: bytes = b'<taskprogress task="UDP Scan" time="100" percent="12"/>'
        latest: bytes = b'<taskprogress task="Service scan" time="135" percent="50.2" etc="180"/>'
        partial: bytes = b'<taskprogress task="Service scan" time="140" percent="60"'
        self.assertIsNone(netscan.parse_progress_tail(partial))
        self.assertEqual(netscan.ScanProgress("Service scan", 50.2, 135, 45),
                         netscan.parse_progress_tail(first + latest + partial))

    def test_progress_tail_keeps_valid_progress_without_a_usable_estimate(self) -> None:
        record: bytes = b'<taskprogress task="UDP Scan" time="100" percent="50"'
        estimate: bytes
        for estimate in (b"", b' etc="99"', b' remaining="-1"', b' remaining="4294967295"'):
            with self.subTest(estimate=estimate):
                self.assertEqual(netscan.ScanProgress("UDP Scan", 50, 100, None),
                                 netscan.parse_progress_tail(record + estimate + b"/>"))
        self.assertEqual(netscan.ScanProgress("UDP Scan", 50, 100, 20),
                         netscan.parse_progress_tail(record + b' remaining="20" etc="150"/>'))

    def test_progress_tail_rejects_malformed_or_out_of_range_records(self) -> None:
        fields: bytes
        for fields in (b'', b'time="1"', b'time="bad" percent="1"', b'time="1" percent="NaN"',
                       b'time="1" percent="-1"', b'time="1" percent="101"', b'time="-1" percent="5"',
                       b'time="4294967296" percent="5"', b'time="1" percent="2" remaining="bad"',
                       b'time="1" time="2" percent="50"'):
            with self.subTest(fields=fields):
                self.assertIsNone(netscan.parse_progress_tail(b'<taskprogress task="UDP Scan" ' + fields + b'/>'))

    def test_shared_progress_displays_only_known_phases_and_local_estimates(self) -> None:
        self.assertEqual("TCP scan in progress | elapsed 01:01:01 | waiting for Nmap ETA",
                         netscan.scan_progress_text("TCP", None, 3661))
        self.assertEqual("UDP Nmap task 75.0% | elapsed 00:00:30 | ETA pending",
                         netscan.scan_progress_text("UDP", netscan.ScanProgress("private", 75, 100, None), 30))
        self.assertRegex(netscan.scan_progress_text("Wi-Fi TCP", netscan.ScanProgress("Connect Scan", 50, 140, 60), 30),
                         r"Wi-Fi TCP port scan 50.0% .* ~00:01:00 left \| ETA \d\d:\d\d:\d\d local")

    def test_wifi_recheck_summary_preserves_unresolved_and_original_records(self) -> None:
        policy: netscan.WifiRecheckPolicy = netscan.WifiRecheckPolicy()
        pending: frozenset[int] = frozenset({80})
        ambiguous: netscan.ScanResult = netscan.parse_nmap_xml(
            self.xml(state="filtered"), "tcp", pending, 1.0, (),
        )
        definite: netscan.ScanResult = netscan.parse_nmap_xml(
            self.xml(state="closed"), "tcp", pending, 1.0, (),
        )
        self.assertEqual((1, 0), policy.remaining_counts("Wi-Fi", pending, (ambiguous, definite)))
        self.assertEqual((0,), policy.remaining_counts("Wi-Fi", pending, (definite, ambiguous)))
        self.assertEqual((1, 1), policy.remaining_counts("Wi-Fi", pending, (ambiguous, ambiguous, definite)))
        self.assertEqual(frozenset({80}), ambiguous.filtered_ports)
        self.assertEqual(frozenset({80}), pending)

    def test_wifi_recheck_summary_applies_only_to_bounded_wifi_records(self) -> None:
        policy: netscan.WifiRecheckPolicy = netscan.WifiRecheckPolicy(rounds=1, limit=1)
        pending: frozenset[int] = frozenset({80})
        result: netscan.ScanResult = netscan.parse_nmap_xml(self.xml(), "tcp", pending, 1.0, ())
        self.assertEqual((0,), policy.remaining_counts("Wi-Fi", pending, (result,)))
        self.assertEqual((), policy.remaining_counts("Wi-Fi", frozenset(), (result,)))
        self.assertEqual((), policy.remaining_counts("Wi-Fi", frozenset({80, 81}), (result,)))
        self.assertEqual((), policy.remaining_counts("Ethernet", pending, (result,)))
        self.assertEqual((), policy.remaining_counts(None, pending, (result,)))
        rounds: int
        limit: int
        for rounds, limit in ((0, 1), (3, 1), (1, 0), (1, 513), (True, 1), (1, False)):
            with self.subTest(rounds=rounds, limit=limit), self.assertRaisesRegex(netscan.ScanError, "bounds"):
                netscan.WifiRecheckPolicy(rounds, limit)

    @staticmethod
    def xml(protocol: str = "tcp", specification: str = "80", state: str = "open",
            service: str = "http") -> str:
        return (
            f'<nmaprun><scaninfo protocol="{protocol}" services="{specification}" numservices="1"/>'
            f'<host><status state="up"/><ports><port protocol="{protocol}" portid="80">'
            f'<state state="{state}" reason="reply"/><service name="{service}"/>'
            '</port></ports></host><runstats><finished exit="success"/></runstats></nmaprun>'
        )

    def test_resolve_prefers_ipv4_and_rejects_failure_or_ipv6_only(self) -> None:
        records: list[tuple[int, int, int, str, tuple[str, int]]] = [
            (socket.AF_INET6, 0, 0, "", ("::1", 0)),
            (socket.AF_INET, 0, 0, "", ("192.0.2.1", 0)),
        ]
        resolved: netscan.ResolvedHost = netscan.resolve_host("gateway.local", resolver=lambda *a, **k: records)
        self.assertEqual(("192.0.2.1", ("::1", "192.0.2.1")), (resolved.ip, resolved.addresses))
        with self.assertRaisesRegex(netscan.ScanError, "no IPv4"):
            netscan.resolve_host("gateway.local", resolver=lambda *a, **k: records[:1])
        def unavailable(*_args: Any, **_kwargs: Any) -> list[tuple[int, int, int, str, tuple[str, int]]]:
            raise OSError("no mDNS")
        with self.assertRaisesRegex(netscan.ScanError, "enable host mDNS"):
            netscan.resolve_host("gateway.local", resolver=unavailable)

    def test_nmap_version_presence_and_privilege(self) -> None:
        def version(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 0, stdout="Nmap version 7.95 ( nmap.org )", stderr="")
        info: netscan.NmapInfo = netscan.check_nmap(
            (7, 40), runner=version, find_executable=lambda name: "/bin/nmap", privilege=lambda: False,
        )
        self.assertEqual(("/bin/nmap", (7, 95), False), (info.path, info.version, info.has_raw_privilege))
        commands: list[tuple[str, ...]] = []
        def probed(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            commands.append(tuple(command))
            if "--version" in command:
                return version(command)
            return subprocess.CompletedProcess(command, 0, stdout="<nmaprun/>", stderr="")
        ready: netscan.NmapInfo = netscan.check_nmap(
            (7, 40), runner=probed, find_executable=lambda name: "/bin/nmap",
        )
        self.assertTrue(ready.has_raw_privilege)
        self.assertEqual(("--privileged", "-sU"), commands[1][1:3])
        self.assertEqual("127.0.0.1", commands[1][-1])
        def rejected(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "--version" in command:
                return version(command)
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="requires root privileges")
        denied: netscan.NmapInfo = netscan.check_nmap(
            (7, 40), runner=rejected, find_executable=lambda name: "/bin/nmap",
        )
        self.assertFalse(denied.has_raw_privilege)
        self.assertIn("requires root privileges", denied.privilege_error)
        with self.assertRaisesRegex(netscan.ScanError, "apt-get install nmap"):
            netscan.check_nmap((7, 40), find_executable=lambda name: None)
        with self.assertRaisesRegex(netscan.ScanError, "older"):
            netscan.check_nmap((7, 40), runner=lambda c, **k: subprocess.CompletedProcess(
                c, 0, stdout="Nmap version 7.39", stderr=""), find_executable=lambda n: "nmap")
        with self.assertRaisesRegex(netscan.ScanError, "unparseable"):
            netscan.check_nmap((7, 40), runner=lambda c, **k: subprocess.CompletedProcess(
                c, 1, stdout="broken", stderr=""), find_executable=lambda n: "nmap")
        with self.assertRaisesRegex(netscan.ScanError, "failed"):
            netscan.check_nmap((7, 40), runner=lambda c, **k: (_ for _ in ()).throw(OSError("no exec")),
                               find_executable=lambda n: "nmap")

    def test_parse_xml_states_totals_and_rejections(self) -> None:
        result: netscan.ScanResult = netscan.parse_nmap_xml(
            self.xml(), "tcp", frozenset({80}), 1.5, ("nmap",),
        )
        self.assertEqual(frozenset({80}), result.open_ports)
        self.assertEqual("http", result.observations[0].service)
        udp: netscan.ScanResult = netscan.parse_nmap_xml(
            self.xml("udp", "80", "open|filtered", "unknown"), "udp", frozenset({80}), 2.0, ("nmap",),
        )
        self.assertEqual((frozenset({80}), 1), (udp.open_filtered, udp.open_filtered_count))
        with_extra: str = (
            '<nmaprun><scaninfo protocol="udp" services="80-82" numservices="3"/>'
            '<host><status state="up"/><ports><extraports state="open|filtered" count="2"/>'
            '<port protocol="udp" portid="80"><state state="open"/></port>'
            '</ports></host><runstats><finished exit="success"/></runstats></nmaprun>'
        )
        expanded: netscan.ScanResult = netscan.parse_nmap_xml(
            with_extra, "udp", frozenset({80, 81, 82}), 0.0, (),
        )
        self.assertEqual(frozenset({81, 82}), expanded.open_filtered)
        mixed_groups: str = (
            '<nmaprun><scaninfo protocol="tcp" services="80-82" numservices="3"/>'
            '<host><status state="up"/><ports><extraports state="closed" count="1"/>'
            '<extraports state="filtered" count="1"/>'
            '<port protocol="tcp" portid="80"><state state="open"/><service name="http"/></port>'
            '</ports></host><runstats><finished exit="success"/></runstats></nmaprun>'
        )
        mixed: netscan.ScanResult = netscan.parse_nmap_xml(
            mixed_groups, "tcp", frozenset({80, 81, 82}), 0.0, (),
        )
        self.assertEqual(frozenset({80}), mixed.open_ports)
        self.assertEqual((1, 1), (mixed.closed_count, mixed.filtered_count))
        self.assertEqual((frozenset(), frozenset()), (mixed.closed_ports, mixed.filtered_ports))
        self.assertEqual((netscan.ExtraportsGroup("closed", 1), netscan.ExtraportsGroup("filtered", 1)),
                         mixed.extraports)
        udp_mixed_groups: str = (
            '<nmaprun><scaninfo protocol="udp" services="5353-5355" numservices="3"/>'
            '<host><status state="up"/><ports><extraports state="closed" count="1"/>'
            '<extraports state="closed|filtered" count="1"/>'
            '<port protocol="udp" portid="5353"><state state="open"/><service name="zeroconf"/></port>'
            '</ports></host><runstats><finished exit="success"/></runstats></nmaprun>'
        )
        udp_mixed: netscan.ScanResult = netscan.parse_nmap_xml(
            udp_mixed_groups, "udp", frozenset({5353, 5354, 5355}), 0.0, (),
        )
        self.assertEqual(frozenset({5353}), udp_mixed.open_ports)
        self.assertEqual((1, 1), (udp_mixed.closed_count, udp_mixed.closed_filtered_count))
        self.assertEqual((frozenset(), frozenset()), (udp_mixed.closed_ports, udp_mixed.closed_filtered))
        self.assertEqual((netscan.ExtraportsGroup("closed", 1),
                          netscan.ExtraportsGroup("closed|filtered", 1)), udp_mixed.extraports)
        udp_single: netscan.ScanResult = netscan.parse_nmap_xml(
            udp_mixed_groups.replace('<extraports state="closed" count="1"/>', '')
            .replace('state="closed|filtered" count="1"', 'state="closed|filtered" count="2"'),
            "udp", frozenset({5353, 5354, 5355}), 0.0, (),
        )
        self.assertEqual(frozenset({5354, 5355}), udp_single.closed_filtered)
        udp_explicit: netscan.ScanResult = netscan.parse_nmap_xml(
            self.xml("udp", "80", "closed|filtered"), "udp", frozenset({80}), 0.0, (),
        )
        self.assertEqual((frozenset({80}), 1),
                         (udp_explicit.closed_filtered, udp_explicit.closed_filtered_count))
        for bad in (
            "<broken", self.xml().replace('exit="success"', 'exit="error"'),
            self.xml().replace('state="up"', 'state="down"'),
            self.xml().replace('<host>', '<host timedout="true">'),
            self.xml().replace('services="80"', 'services="81"'),
            self.xml().replace('numservices="1"', 'numservices="2"'),
            self.xml().replace('portid="80"', 'portid="81"'),
            self.xml().replace('state="open"', 'state="mystery"'),
            self.xml().replace('<state state="open" reason="reply"/>', ''),
            with_extra.replace('count="2"', 'count="1"'),
            with_extra.replace('state="open|filtered"', 'state="unknown"'),
            mixed_groups.replace('state="filtered" count="1"', 'state="filtered" count="2"'),
            udp_mixed_groups.replace('state="closed|filtered" count="1"', 'state="closed|filtered" count="2"'),
            mixed_groups.replace('state="filtered" count="1"', 'state="closed|filtered" count="1"'),
        ):
            with self.subTest(bad=bad), self.assertRaises(netscan.ScanError):
                protocol: str = "udp" if 'protocol="udp"' in bad else "tcp"
                requested: frozenset[int] = (
                    frozenset({80, 81, 82}) if 'services="80-82"' in bad else
                    frozenset({5353, 5354, 5355}) if 'services="5353-5355"' in bad else frozenset({80})
                )
                netscan.parse_nmap_xml(bad, protocol, requested, 0.0, ())
        with self.assertRaises(netscan.ScanError):
            netscan.parse_nmap_xml(self.xml("tcp", "80", "open|filtered"), "tcp", frozenset({80}), 0.0, ())
        complete: str = self.xml("udp")
        no_ports: str = complete[:complete.index('<ports>')] + complete[complete.index('</ports>') + len('</ports>'):]
        with self.assertRaisesRegex(netscan.ScanError, "host scan may have timed out"):
            netscan.parse_nmap_xml(no_ports, "udp", frozenset({80}), 0.0, ())

    def test_scan_commands_and_failure_modes(self) -> None:
        commands: list[tuple[str, ...]] = []
        def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            commands.append(tuple(command))
            protocol: str = "udp" if "-sU" in command else "tcp"
            Path(command[command.index("-oX") + 1]).write_text(self.xml(protocol), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        tcp: netscan.ScanResult = netscan.run_tcp_connect_scan(
            "192.0.2.1", "80", runner=run, host_timeout=60, max_retries=1, clock=lambda: 2.0,
        )
        self.assertEqual(frozenset({80}), tcp.open_ports)
        self.assertIn("-sT", commands[0])
        paced_tcp: netscan.ScanResult = netscan.run_tcp_connect_scan(
            "192.0.2.1", "80", runner=run, host_timeout=60, scan_delay_ms=5,
        )
        self.assertEqual(frozenset({80}), paced_tcp.open_ports)
        self.assertEqual("5ms", commands[-1][commands[-1].index("--scan-delay") + 1])
        udp: netscan.ScanResult = netscan.run_udp_scan(
            "192.0.2.1", "80", runner=run, host_timeout=60, has_raw_privilege=True,
        )
        self.assertEqual(frozenset({80}), udp.open_ports)
        self.assertEqual(("--privileged", "-sU"), commands[2][1:3])
        self.assertIn("--defeat-icmp-ratelimit", commands[2])
        retried: netscan.ScanResult = netscan.run_udp_scan(
            "192.0.2.1", "80", runner=run, host_timeout=60, max_retries=0,
            has_raw_privilege=True, enumerate_ports=True, scan_delay_ms=25,
            defeat_icmp_ratelimit=False, service_detection=False,
        )
        self.assertEqual(frozenset({80}), retried.open_ports)
        self.assertIn("-d3", commands[3])
        self.assertEqual("25ms", commands[3][commands[3].index("--scan-delay") + 1])
        self.assertNotIn("--defeat-icmp-ratelimit", commands[3])
        self.assertNotIn("-sV", commands[3])
        def compressed(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            xml: str = (
                '<nmaprun><scaninfo protocol="udp" services="80" numservices="1"/>'
                '<host><status state="up"/><ports><extraports state="closed|filtered" count="1"/>'
                '</ports></host><runstats><finished exit="success"/></runstats></nmaprun>'
            )
            Path(command[command.index("-oX") + 1]).write_text(xml, encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        with self.assertRaisesRegex(netscan.ScanError, "did not enumerate indeterminate"):
            netscan.run_udp_scan("192.0.2.1", "80", runner=compressed,
                                 has_raw_privilege=True, enumerate_ports=True)
        with self.assertRaisesRegex(netscan.ScanError, "CAP_NET_RAW"):
            netscan.run_udp_scan("192.0.2.1", "80", runner=run, has_raw_privilege=False)
        with self.assertRaisesRegex(netscan.ScanError, "finite"):
            netscan.run_udp_scan("192.0.2.1", "80", runner=run,
                                 has_raw_privilege=True, scan_delay_ms=0)
        with self.assertRaisesRegex(netscan.ScanError, "finite"):
            netscan.run_tcp_connect_scan("192.0.2.1", "80", runner=run, host_timeout=0)
        with self.assertRaisesRegex(netscan.ScanError, "invalid scan port range"):
            netscan.run_tcp_connect_scan("192.0.2.1", "1-1000000", runner=run)
        with self.assertRaisesRegex(netscan.ScanError, "invalid scan port range"):
            netscan.run_tcp_connect_scan("192.0.2.1", "abc", runner=run)
        with self.assertRaisesRegex(netscan.ScanError, "timed out"):
            netscan.run_tcp_connect_scan("192.0.2.1", "80", runner=lambda c, **k: (
                _ for _ in ()).throw(subprocess.TimeoutExpired(c, k["timeout"])))
        def failed(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            Path(command[command.index("-oX") + 1]).write_text(self.xml(), encoding="utf-8")
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="error")
        with self.assertRaisesRegex(netscan.ScanError, "exited 1"):
            netscan.run_tcp_connect_scan("192.0.2.1", "80", runner=failed)
        def failed_without_xml(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="requires root privileges")
        with self.assertRaisesRegex(netscan.ScanError, "exited 1: requires root privileges"):
            netscan.run_udp_scan("192.0.2.1", "80", runner=failed_without_xml, has_raw_privilege=True)

    def test_raw_privilege_follows_effective_capability(self) -> None:
        with mock.patch("lib.netscan.os.geteuid", return_value=0):
            self.assertTrue(netscan.raw_socket_privilege())
        with mock.patch("lib.netscan.os.geteuid", return_value=1000), \
                mock.patch.object(Path, "read_text", return_value="Name:\ttest\nCapEff:\t0000000000002000\n"):
            self.assertTrue(netscan.raw_socket_privilege())
        with mock.patch("lib.netscan.os.geteuid", return_value=1000), \
                mock.patch.object(Path, "read_text", return_value="CapEff:\t0000000000000000\n"):
            self.assertFalse(netscan.raw_socket_privilege())
        with mock.patch("lib.netscan.os.geteuid", return_value=1000), \
                mock.patch.object(Path, "read_text", side_effect=OSError("no proc")):
            self.assertFalse(netscan.raw_socket_privilege())

    def test_scan_rejects_invalid_limits_before_creating_files_or_running(self) -> None:
        scan: Callable[..., netscan.ScanResult]
        parameter: str
        value: float
        for scan in (netscan.run_tcp_connect_scan, netscan.run_udp_scan):
            for parameter in ("host_timeout", "max_retries", "scan_delay_ms"):
                for value in (float("nan"), float("inf"), float("-inf"), -1, 1.5, True):
                    with self.subTest(scan=scan.__name__, parameter=parameter, value=value):
                        # Dynamic kwargs deliberately exercise malformed public API inputs.
                        kwargs: dict[str, Any] = {parameter: value}
                        if scan is netscan.run_udp_scan:
                            kwargs["has_raw_privilege"] = True
                        runner: mock.Mock = mock.Mock()
                        directory: mock.MagicMock
                        with mock.patch("lib.netscan.tempfile.TemporaryDirectory") as directory, \
                                self.assertRaisesRegex(netscan.ScanError, "finite"):
                            scan("192.0.2.1", "80", runner=runner, **kwargs)
                        runner.assert_not_called()
                        directory.assert_not_called()

    def test_mdns_rejects_invalid_timeout_before_opening_socket(self) -> None:
        timeout: Any
        for timeout in (None, "3", "invalid", True, False, 1 + 2j, [], {},
                        0.0, -1.0, float("nan"), float("inf"), float("-inf")):
            with self.subTest(timeout=timeout):
                factory: mock.Mock = mock.Mock()
                with self.assertRaisesRegex(netscan.ScanError, "finite and positive"):
                    netscan.probe_mdns("192.0.2.1", timeout=timeout, socket_factory=factory)
                factory.assert_not_called()

    def test_mdns_response_timeout_and_malformed(self) -> None:
        class Socket:
            def __init__(self, packet: bytes | None, source: str = "192.0.2.1",
                         source_port: int = 5353) -> None:
                self.packet: bytes | None = packet
                self.source: str = source
                self.source_port: int = source_port
                self.sent: tuple[bytes, tuple[str, int]] | None = None
                self.closed: bool = False
                self.timeout: float = 0.0
            def settimeout(self, timeout: float) -> None:
                self.timeout = timeout
            def sendto(self, data: bytes, address: tuple[str, int]) -> int:
                self.sent = (data, address)
                return len(data)
            def recvfrom(self, size: int) -> tuple[bytes, tuple[str, int]]:
                if size < 4096:
                    raise AssertionError("mDNS receive buffer is too small")
                if self.packet is None:
                    raise socket.timeout()
                return self.packet, (self.source, self.source_port)
            def close(self) -> None:
                self.closed = True
        response: bytes = (
            b"\x00\x00\x84\x00\x00\x00\x00\x01\x00\x00\x00\x00"
            b"\x09_services\x07_dns-sd\x04_udp\x05local\x00\x00\x0c\x00\x01"
            b"\x00\x00\x00\x01\x00\x12\x05_http\x04_tcp\x05local\x00"
        )
        channel: Socket = Socket(response)
        answer: netscan.MdnsAnswer | None = netscan.probe_mdns(
            "192.0.2.1", socket_factory=lambda *a: channel,
        )
        self.assertEqual(("192.0.2.1", 5353), channel.sent[1] if channel.sent else None)
        self.assertIn(b"\x09_services\x07_dns-sd\x04_udp\x05local", channel.sent[0] if channel.sent else b"")
        self.assertTrue(channel.closed)
        self.assertEqual("_http._tcp.local", answer.name if answer else None)
        self.assertIsNone(netscan.probe_mdns("192.0.2.1", socket_factory=lambda *a: Socket(None)))
        self.assertIsNone(netscan.probe_mdns("192.0.2.1", socket_factory=lambda *a: Socket(response, "192.0.2.2")))
        self.assertIsNone(netscan.probe_mdns("192.0.2.1", socket_factory=lambda *a: Socket(response, source_port=9999)))
        self.assertIsNone(netscan.probe_mdns(
            "192.0.2.1", socket_factory=lambda *a: Socket(response.replace(b"\x05_http", b"\x05_mqtt")),
        ))
        with self.assertRaisesRegex(netscan.ScanError, "timeout"):
            netscan.probe_mdns("192.0.2.1", timeout=0)
        with self.assertRaisesRegex(netscan.ScanError, "truncated"):
            netscan.probe_mdns("192.0.2.1", socket_factory=lambda *a: Socket(response[:-2]))
        malformed: bytes
        for malformed in (response.replace(b"_services", b"\xffservices"),
                          response.replace(b"_http", b"\xffhttp")):
            with self.subTest(packet=malformed):
                channel = Socket(malformed)
                failure: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(netscan.ScanError, "non-ASCII mDNS label") as failure:
                    netscan.probe_mdns("192.0.2.1", socket_factory=lambda *a, current=channel: current)
                self.assertIsInstance(failure.exception.__cause__, UnicodeDecodeError)
                self.assertTrue(channel.closed)

    def test_mdns_transport_errors_are_typed_and_close_socket(self) -> None:
        operation: str
        for operation in ("create", "settimeout", "sendto", "recvfrom", "close"):
            with self.subTest(operation=operation):
                error: OSError = OSError(f"{operation} failed")
                channel: mock.Mock = mock.Mock(spec=netscan.DatagramSocket)
                channel.recvfrom.return_value = (b"", ("192.0.2.1", 5353))
                factory: mock.Mock = mock.Mock(return_value=channel)
                if operation == "create":
                    factory.side_effect = error
                else:
                    getattr(channel, operation).side_effect = error
                caught: unittest.case._AssertRaisesContext
                with self.assertRaisesRegex(netscan.ScanError, "mDNS probe failed for 192.0.2.1") as caught:
                    netscan.probe_mdns("192.0.2.1", socket_factory=factory)
                self.assertIs(error, caught.exception.__cause__)
                if operation == "create":
                    channel.close.assert_not_called()
                else:
                    channel.close.assert_called_once_with()

    def test_mdns_receive_timeout_remains_no_answer_and_closes_socket(self) -> None:
        channel: mock.Mock = mock.Mock(spec=netscan.DatagramSocket)
        channel.recvfrom.side_effect = socket.timeout("no answer")
        factory: mock.Mock = mock.Mock(return_value=channel)
        self.assertIsNone(netscan.probe_mdns("192.0.2.1", socket_factory=factory))
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
        channel.close.assert_called_once_with()


class FlashDutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root: Path = Path(self.temporary.name)
        self.log: EvidenceLog = EvidenceLog.create(self.root, "flash", lambda: NOW)
        self.addCleanup(self._close_log)

    def _close_log(self) -> None:
        if not self.log._stream.closed:
            self.log.finish("TEST")

    def test_partition_table_and_csv_strict_records(self) -> None:
        record: bytes = (b"\xaa\x50\x00\x10" + (0x100000).to_bytes(4, "little")
                         + (0x400000).to_bytes(4, "little") + b"ota_0".ljust(16, b"\x00") + b"\x00" * 4)
        table: bytes = (record + b"\xff" * (flash_dut.PARTITION_TABLE_SIZE - len(record)))
        expected: tuple[flash_dut.Partition, ...] = (
            flash_dut.Partition("ota_0", 0, 0x10, 0x100000, 0x400000),
        )
        self.assertEqual(expected, flash_dut.parse_partition_table(table))
        failure: unittest.case._AssertRaisesContext
        with self.assertRaisesRegex(InvalidSetup, "non-ASCII partition name at 0x0") as failure:
            flash_dut.parse_partition_table(table[:12] + b"\xff" + table[13:])
        self.assertIsInstance(failure.exception.__cause__, UnicodeDecodeError)
        checksum: bytes = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(record).digest()
        checked_table: bytes = (record + checksum).ljust(flash_dut.PARTITION_TABLE_SIZE, b"\xff")
        self.assertEqual(expected, flash_dut.parse_partition_table(checked_table))
        damaged_checksum: bytearray = bytearray(checked_table)
        damaged_checksum[48] ^= 1
        with self.assertRaisesRegex(InvalidSetup, "MD5"):
            flash_dut.parse_partition_table(bytes(damaged_checksum))
        malformed_checksum: bytearray = bytearray(checked_table)
        malformed_checksum[34] = 0
        with self.assertRaisesRegex(InvalidSetup, "MD5"):
            flash_dut.parse_partition_table(bytes(malformed_checksum))
        extra_entry: bytearray = bytearray(checked_table)
        extra_entry[64] = 0
        with self.assertRaisesRegex(InvalidSetup, "invalid partition entry magic at 0x40"):
            flash_dut.parse_partition_table(bytes(extra_entry))
        second_checksum: bytes = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(record + checksum).digest()
        with self.assertRaisesRegex(InvalidSetup, "more than one MD5"):
            flash_dut.parse_partition_table(
                (record + checksum + second_checksum).ljust(flash_dut.PARTITION_TABLE_SIZE, b"\xff"),
            )
        with self.assertRaisesRegex(InvalidSetup, "length"):
            flash_dut.parse_partition_table(table[:-1])
        with self.assertRaisesRegex(InvalidSetup, "magic"):
            flash_dut.parse_partition_table(b"\x00" + table[1:])
        with self.assertRaisesRegex(InvalidSetup, "duplicate"):
            flash_dut.parse_partition_table(record + record + b"\xff" * (flash_dut.PARTITION_TABLE_SIZE - 64))
        with self.assertRaisesRegex(InvalidSetup, "no entries"):
            flash_dut.parse_partition_table(b"\xff" * flash_dut.PARTITION_TABLE_SIZE)
        csv_path: Path = self.root / "partitions.csv"
        csv_path.write_text("# comment\nota_0, app, ota_0, 0x100000, 4M,\n", encoding="utf-8")
        self.assertEqual(expected, flash_dut.parse_partition_csv(csv_path))
        csv_path.write_text("ota_0, bad, ota_0, 0x100000, 4M,\n", encoding="utf-8")
        with self.assertRaisesRegex(InvalidSetup, "cannot parse"):
            flash_dut.parse_partition_csv(csv_path)
        csv_path.write_text("\nota_0, app, ota_0, 0x100000, 4096K,\n", encoding="utf-8")
        self.assertEqual(expected, flash_dut.parse_partition_csv(csv_path))
        with self.assertRaisesRegex(InvalidSetup, "cannot parse"):
            flash_dut.parse_partition_csv(self.root / "missing.csv")

    def test_partition_csv_rejects_negative_offsets_and_nonpositive_sizes(self) -> None:
        csv_path: Path = self.root / "ranges.csv"
        offset: str
        size: str
        cases: tuple[tuple[str, str], ...] = (
            ("-1", "4K"), ("-0x1000", "4K"), ("-1K", "4K"), ("-1M", "4K"),
            ("0", "0"), ("0x1000", "0x0"), ("0x1000", "0K"),
            ("0x1000", "-1"), ("0x1000", "-4K"), ("0x1000", "-1M"),
        )
        for offset, size in cases:
            with self.subTest(offset=offset, size=size):
                csv_path.write_text(
                    f"nvs,data,nvs,0,4K,\nota_0,app,ota_0,{offset},{size},\n", encoding="utf-8",
                )
                with self.assertRaisesRegex(InvalidSetup, "partition ota_0 requires a non-negative offset and positive size"):
                    flash_dut.parse_partition_csv(csv_path)
        csv_path.write_text("ota_0,app,ota_0,0,1,encrypted\n", encoding="utf-8")
        self.assertEqual((flash_dut.Partition("ota_0", 0, 0x10, 0, 1, flags=1),),
                         flash_dut.parse_partition_csv(csv_path))

    def test_partition_flags_affect_binary_and_csv_layout_comparison(self) -> None:
        record: bytes = (b"\xaa\x50\x00\x10" + (0x100000).to_bytes(4, "little")
                         + (0x400000).to_bytes(4, "little") + b"ota_0".ljust(16, b"\x00"))
        plain: tuple[flash_dut.Partition, ...] = (
            flash_dut.Partition("ota_0", 0, 0x10, 0x100000, 0x400000),
        )
        csv_path: Path = self.root / "flags.csv"
        suffix: str
        for suffix in ("", ",", ",  "):
            with self.subTest(flags=suffix):
                csv_path.write_text(f"ota_0,app,ota_0,0x100000,4M{suffix}\n", encoding="utf-8")
                self.assertEqual(plain, flash_dut.parse_partition_csv(csv_path))
        encrypted: tuple[flash_dut.Partition, ...] = (
            flash_dut.Partition("ota_0", 0, 0x10, 0x100000, 0x400000, flags=1),
        )
        for suffix in ("encrypted", " encrypted ", "encrypted:encrypted", ":encrypted:"):
            with self.subTest(flags=suffix):
                csv_path.write_text(f"ota_0,app,ota_0,0x100000,4M,{suffix}\n", encoding="utf-8")
                self.assertEqual(encrypted, flash_dut.parse_partition_csv(csv_path))
                self.assertNotEqual(plain, flash_dut.parse_partition_csv(csv_path))
        flags: int
        for flags in (0, 1, 2, 0x80000001):
            with self.subTest(binary_flags=flags):
                table: bytes = (record + flags.to_bytes(4, "little")).ljust(flash_dut.PARTITION_TABLE_SIZE, b"\xff")
                parsed: tuple[flash_dut.Partition, ...] = flash_dut.parse_partition_table(table)
                self.assertEqual(flags, parsed[0].flags)
                self.assertEqual(flags == 0, parsed == plain)
                self.assertEqual(flags == 1, parsed == encrypted)
        for suffix in ("unknown", "encrypted:unknown", "1"):
            with self.subTest(flags=suffix):
                csv_path.write_text(f"ota_0,app,ota_0,0x100000,4M,{suffix}\n", encoding="utf-8")
                with self.assertRaisesRegex(InvalidSetup, "cannot parse partition CSV"):
                    flash_dut.parse_partition_csv(csv_path)

    def test_partition_terminator_requires_erased_type_and_subtype(self) -> None:
        record: bytes = (b"\xaa\x50\x00\x10" + (0x100000).to_bytes(4, "little")
                         + (0x400000).to_bytes(4, "little") + b"ota_0".ljust(16, b"\x00") + bytes(4))
        expected: tuple[flash_dut.Partition, ...] = (
            flash_dut.Partition("ota_0", 0, 0x10, 0x100000, 0x400000),
        )
        checksum: bytes = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(record).digest()
        prefix: bytes
        trailing: bytes
        type_id: int
        subtype: int
        for prefix in (record, record + checksum):
            # Only the first four terminator bytes matter, even after an MD5 record.
            for trailing in (bytes(28), bytes(range(28)), b"\xff" * 28):
                with self.subTest(prefix_length=len(prefix), trailing=trailing):
                    table: bytes = (prefix + b"\xff" * 4 + trailing).ljust(flash_dut.PARTITION_TABLE_SIZE, b"\xa5")
                    self.assertEqual(expected, flash_dut.parse_partition_table(table))
            for type_id, subtype in ((0, 0xFF), (0xFF, 0), (0, 0)):
                with self.subTest(prefix_length=len(prefix), type_id=type_id, subtype=subtype):
                    malformed: bytes = (prefix + b"\xff\xff" + bytes((type_id, subtype)) + bytes(28)).ljust(
                        flash_dut.PARTITION_TABLE_SIZE, b"\xff",
                    )
                    with self.assertRaisesRegex(InvalidSetup, f"invalid partition table terminator at 0x{len(prefix):x}"):
                        flash_dut.parse_partition_table(malformed)

    def test_partition_table_requires_terminator_with_and_without_md5(self) -> None:
        indices: range = range(flash_dut.PARTITION_TABLE_SIZE // 32)
        records: list[bytes] = [
            b"\xaa\x50\x01\x02" + (0x10000 + index * 0x1000).to_bytes(4, "little")
            + (0x1000).to_bytes(4, "little") + f"part{index}".encode("ascii").ljust(16, b"\x00") + bytes(4)
            for index in indices
        ]
        full_table: bytes = b"".join(records)
        with self.assertRaisesRegex(InvalidSetup, "no terminating entry"):
            flash_dut.parse_partition_table(full_table)
        prefix: bytes = b"".join(records[:-1])
        checksum: bytes = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(prefix).digest()
        with self.assertRaisesRegex(InvalidSetup, "no terminating entry"):
            flash_dut.parse_partition_table(prefix + checksum)
        self.assertEqual(95, len(flash_dut.parse_partition_table(prefix + b"\xff" * 32)))
        prefix = b"".join(records[:-2])
        checksum = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(prefix).digest()
        self.assertEqual(94, len(flash_dut.parse_partition_table(prefix + checksum + b"\xff" * 32)))

    def test_otadata_zero_sequence_matches_unsigned_bootloader_slot_selection(self) -> None:
        index: int
        for index in (0, 1):
            with self.subTest(index=index):
                raw: bytearray = bytearray(b"\xff" * flash_dut.OTADATA_SIZE)
                offset: int = index * flash_dut.SECTOR_SIZE
                raw[offset:offset + 4] = bytes(4)
                raw[offset + 24:offset + 28] = (2).to_bytes(4, "little")
                # ESP-IDF's seeded CRC of four zero bytes is UINT32_MAX.
                raw[offset + 28:offset + 32] = b"\xff" * 4
                selected: flash_dut.OtaSelection = flash_dut.decode_otadata(bytes(raw))
                self.assertEqual("ota_1", selected.active_slot)
                self.assertTrue(selected.entries[index].valid)
                self.assertFalse(selected.entries[1 - index].valid)
                state: int
                for state in (3, 4):
                    raw[offset + 24:offset + 28] = state.to_bytes(4, "little")
                    with self.assertRaisesRegex(InvalidSetup, "no valid OTA slot"):
                        flash_dut.decode_otadata(bytes(raw))
                raw[offset + 24:offset + 28] = (2).to_bytes(4, "little")
                raw[offset + 28] ^= 1
                with self.assertRaisesRegex(InvalidSetup, "no valid OTA slot"):
                    flash_dut.decode_otadata(bytes(raw))
                raw[offset + 28] ^= 1
                other: int = (1 - index) * flash_dut.SECTOR_SIZE
                raw[other:other + 4] = (1).to_bytes(4, "little")
                raw[other + 24:other + 28] = (2).to_bytes(4, "little")
                raw[other + 28:other + 32] = (0x4743989A).to_bytes(4, "little")
                self.assertEqual("ota_0", flash_dut.decode_otadata(bytes(raw)).active_slot)

    def test_otadata_validity_and_selection(self) -> None:
        raw: bytearray = bytearray(b"\xff" * flash_dut.OTADATA_SIZE)
        raw[:4] = b"\x01\x00\x00\x00"
        raw[24:28] = (2).to_bytes(4, "little")
        raw[28:32] = (0x4743989A).to_bytes(4, "little")
        self.assertEqual("ota_0", flash_dut.decode_otadata(bytes(raw)).active_slot)
        wrong_crc: bytearray = bytearray(raw)
        wrong_crc[28:32] = (0x66074786).to_bytes(4, "little")
        with self.assertRaisesRegex(InvalidSetup, "no valid OTA slot"):
            flash_dut.decode_otadata(bytes(wrong_crc))
        with self.assertRaisesRegex(InvalidSetup, "length"):
            flash_dut.decode_otadata(bytes(raw[:-1]))
        raw[flash_dut.SECTOR_SIZE:flash_dut.SECTOR_SIZE + 32] = raw[:32]
        second: int = flash_dut.SECTOR_SIZE
        raw[second:second + 4] = (2).to_bytes(4, "little")
        raw[second + 28:second + 32] = (0x55F63774).to_bytes(4, "little")
        self.assertEqual("ota_1", flash_dut.decode_otadata(bytes(raw)).active_slot)
        raw[second:second + 32] = raw[:32]
        self.assertEqual("ota_0", flash_dut.decode_otadata(bytes(raw)).active_slot)
        raw[:4] = b"\xff" * 4
        raw[flash_dut.SECTOR_SIZE:flash_dut.SECTOR_SIZE + 4] = b"\xff" * 4
        with self.assertRaisesRegex(InvalidSetup, "no valid OTA slot"):
            flash_dut.decode_otadata(bytes(raw))

    def test_otadata_equal_valid_sequences_select_the_shared_slot(self) -> None:
        sequence: int
        crc: int
        slot: str
        for sequence, crc, slot in ((1, 0x4743989A, "ota_0"), (2, 0x55F63774, "ota_1")):
            with self.subTest(sequence=sequence):
                raw: bytearray = bytearray(b"\xff" * flash_dut.OTADATA_SIZE)
                index: int
                for index in range(2):
                    offset: int = index * flash_dut.SECTOR_SIZE
                    raw[offset:offset + 4] = sequence.to_bytes(4, "little")
                    raw[offset + 24:offset + 28] = (2).to_bytes(4, "little")
                    raw[offset + 28:offset + 32] = crc.to_bytes(4, "little")
                selected: flash_dut.OtaSelection = flash_dut.decode_otadata(bytes(raw))
                self.assertEqual(slot, selected.active_slot)
                self.assertEqual((
                    flash_dut.OtaEntry(0, sequence, 2, crc, True),
                    flash_dut.OtaEntry(1, sequence, 2, crc, True),
                ), selected.entries)

    def test_invalid_flash_ranges_preserve_files_and_do_not_run_esptool(self) -> None:
        runner: mock.Mock = mock.Mock()
        tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=runner,
        )
        existing: Path = self.root / "backup.bin"
        chunk: Path = self.root / "backup.bin.chunk"
        existing.write_bytes(b"existing backup")
        chunk.write_bytes(b"existing chunk")
        missing: Path = self.root / "missing" / "backup.bin"
        path: Path
        offset: int
        size: int
        for path in (existing, missing):
            for offset, size in ((-0x1000, 0x1000), (-1, 1), (0, -1), (0, 0)):
                with self.subTest(operation="read", path=path, offset=offset, size=size), \
                        self.assertRaisesRegex(InvalidSetup, "non-negative offset and positive size"):
                    tool.read(offset, size, path)
            for offset in (-0x1000, -1):
                with self.subTest(operation="write", path=path, offset=offset), \
                        self.assertRaisesRegex(InvalidSetup, "non-negative offset"):
                    tool.write(offset, bytes(0x1000), path)
        self.assertEqual(b"existing backup", existing.read_bytes())
        self.assertEqual(b"existing chunk", chunk.read_bytes())
        self.assertFalse(missing.parent.exists())
        runner.assert_not_called()

    def test_esptool_command_read_write_and_transport_failures(self) -> None:
        commands: list[list[str]] = []

        def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            self.assertFalse(kwargs["check"])
            self.assertEqual(
                flash_dut.FLASH_READ_TIMEOUT if "read_flash" in command else flash_dut.FLASH_TIMEOUT,
                kwargs["timeout"],
            )
            if command[-1] == "chip_id":
                return subprocess.CompletedProcess(command, 0, "Chip ID: 1234", "")
            if command[-1] == "flash_id":
                return subprocess.CompletedProcess(command, 0, "Detected flash size: 16MB", "")
            if "read_flash" in command:
                Path(command[-1]).write_bytes(b"\x45" * int(command[-2], 16))
            return subprocess.CompletedProcess(command, 0, "ok", "")

        tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log,
            run_command=run, python_executable="python3.8",
        )
        self.assertEqual(("Chip ID: 1234", "Detected flash size: 16MB"), tool.identify())
        self.assertEqual(b"\x45" * 0x1000, tool.read(0x100000, 0x1000, self.root / "read.bin"))
        tool.write(0x100000, b"\x46" * 0x1000, self.root / "write.bin")
        self.assertEqual(["python3.8", "-m", "esptool", "--chip", "esp32", "--port", "/dev/ttyUSB0"],
                         commands[0][:7])
        self.assertIn("--before", commands[0])
        self.assertIn("--after", commands[0])
        self.assertEqual("460800", commands[0][commands[0].index("--baud") + 1])
        self.assertEqual("no_reset", commands[-1][commands[-1].index("--after") + 1])
        large_timeouts: list[float] = []

        def run_large(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            large_timeouts.append(kwargs["timeout"])
            if "read_flash" in command:
                Path(command[-1]).write_bytes(b"\x45" * int(command[-2], 16))
            return subprocess.CompletedProcess(command, 0, "ok", "")

        large_tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log,
            run_command=run_large,
        )
        large_data: bytes = large_tool.read(0x100000, 0x400000, self.root / "large-read.bin")
        large_tool.write(0x600000, large_data, self.root / "large-write.bin")
        self.assertEqual(
            [flash_dut.FLASH_READ_TIMEOUT]
            * (0x400000 // flash_dut.FLASH_READ_CHUNK_SIZE)
            + [flash_dut.FlashTool._transfer_timeout(0x400000)], large_timeouts,
        )
        self.assertGreater(large_timeouts[-1], 0x400000 * 10 / flash_dut.FLASH_BAUD)
        with self.assertRaisesRegex(InvalidSetup, "aligned"):
            tool.write(0x100001, b"\x00", self.root / "bad.bin")
        failing: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5", "/usr/bin/esptool.py"), self.log,
            run_command=lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "error"),
        )
        with self.assertRaisesRegex(InvalidSetup, "returned 1"):
            failing.command("chip_id")
        self.assertIn("/usr/bin/esptool.py", self.log.path.read_text(encoding="utf-8"))
        def bad_output(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(
                flash_dut.FLASH_READ_TIMEOUT if "read_flash" in command else flash_dut.FLASH_TIMEOUT,
                kwargs["timeout"],
            )
            if "read_flash" in command:
                Path(command[-1]).write_bytes(b"X")
            return subprocess.CompletedProcess(command, 0, "missing", "")

        malformed: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log,
            run_command=bad_output,
        )
        with self.assertRaisesRegex(InvalidSetup, "did not report"):
            malformed.identify()
        with self.assertRaisesRegex(InvalidSetup, "failed after 3 attempts"):
            malformed.read(0x100000, 0x1000, self.root / "short.bin")
        transport: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log,
            run_command=mock.Mock(side_effect=OSError("unplugged")),
        )
        with self.assertRaisesRegex(InvalidSetup, "unplugged"):
            transport.command("chip_id")

    def test_esptool_exceptions_record_partial_output_before_raising(self) -> None:
        error: OSError | subprocess.SubprocessError
        return_code: int | None
        stdout: str
        stderr: str
        cases: tuple[tuple[OSError | subprocess.SubprocessError, int | None, str, str], ...] = (
            (subprocess.TimeoutExpired("esptool", 30, output=b"partial \xe2\x82", stderr=b"warning \xff"),
             None, "partial \\xe2\\x82", "warning \\xff"),
            (subprocess.TimeoutExpired("esptool", 30, output="partial é", stderr="warning"),
             None, "partial é", "warning"),
            (subprocess.TimeoutExpired("esptool", 30), None, "", ""),
            (subprocess.CalledProcessError(7, "esptool", output=b"started", stderr=b"failed"),
             7, "started", "failed"),
            (OSError("unplugged"), None, "", ""),
        )
        operation: str
        for operation in ("read_flash", "write_flash"):
            for error, return_code, stdout, stderr in cases:
                with self.subTest(operation=operation, error=type(error).__name__, stdout=stdout):
                    recording: RecordingEvidence = RecordingEvidence()
                    runner: mock.Mock = mock.Mock(side_effect=error)
                    tool: flash_dut.FlashTool = flash_dut.FlashTool(
                        serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
                        serial_dut.SerialVersions("4.8.1", "3.5"), recording, run_command=runner,
                    )
                    caught: unittest.case._AssertRaisesContext
                    with self.assertRaisesRegex(InvalidSetup, "esptool .* failed") as caught:
                        tool.command(operation, "0x1000", "image.bin")
                    self.assertIs(error, caught.exception.__cause__)
                    self.assertEqual(["ESPTOOL COMMAND", "ESPTOOL RESULT", "ESPTOOL FAILURE"],
                                     [label for label, _ in recording.entries])
                    self.assertEqual(flash_dut.FlashCommandResult(
                        (operation, "0x1000", "image.bin"), return_code, stdout, stderr,
                    ), recording.entries[1][1])
                    runner.assert_called_once()

    def test_flash_read_retries_transient_corruption_and_reports_exhaustion(self) -> None:
        attempts: int = 0

        def flaky(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            nonlocal attempts
            self.assertFalse(kwargs["check"])
            self.assertEqual(flash_dut.FLASH_READ_TIMEOUT, kwargs["timeout"])
            attempts += 1
            self.assertEqual("460800" if attempts == 1 else "115200",
                             command[command.index("--baud") + 1])
            path: Path = Path(command[-1])
            self.assertFalse(path.exists())
            if attempts == 1:
                path.write_bytes(b"partial")
                return subprocess.CompletedProcess(command, 2, "Corrupt data", "")
            path.write_bytes(b"\x42" * 0x1000)
            return subprocess.CompletedProcess(command, 0, "ok", "")

        tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=flaky,
        )
        self.assertEqual(b"\x42" * 0x1000, tool.read(0x8000, 0x1000, self.root / "retry.bin"))
        self.assertEqual(2, attempts)
        self.assertIn("FLASH READ ATTEMPT FAILED", self.log.path.read_text(encoding="utf-8"))
        self.assertIn("FLASH READ BAUD FALLBACK", self.log.path.read_text(encoding="utf-8"))

        exhausted_calls: int = 0
        resets: int = 0

        def always_corrupt(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            nonlocal exhausted_calls, resets
            self.assertFalse(kwargs["check"])
            if command[-1] == "read_mac":
                resets += 1
                return subprocess.CompletedProcess(command, 0, "Hard resetting via RTS pin", "")
            exhausted_calls += 1
            return subprocess.CompletedProcess(command, 2, "Corrupt data", "")

        exhausted: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=always_corrupt,
        )
        with self.assertRaisesRegex(InvalidSetup, "failed after 3 attempts"):
            exhausted.read(0x8000, 0x1000, self.root / "exhausted.bin")
        self.assertEqual(flash_dut.FLASH_READ_ATTEMPTS, exhausted_calls)
        self.assertEqual(1, resets)
        self.assertIn("FLASH READ RECOVERY RESET", self.log.path.read_text(encoding="utf-8"))

        reset_fails: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log,
            run_command=lambda command, **kwargs: subprocess.CompletedProcess(command, 2, "Corrupt data", ""),
        )
        with self.assertRaisesRegex(InvalidSetup, "gateway reset also failed"):
            reset_fails.read(0x8000, 0x1000, self.root / "reset-fails.bin")

    def test_flash_read_rewinds_one_sector_and_clears_retries_after_progress(self) -> None:
        source: bytes = bytes(range(256)) * (0x30000 // 256)
        backup: Path = self.root / "resumed.bin"
        backup.write_bytes(b"previous backup")
        offsets: list[int] = []
        failures: dict[int, int] = {0x10000: 1, 0x1F000: 1, 0x1E000: 1}

        def read_chunk(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(b"previous backup", backup.read_bytes())
            self.assertIn("read_flash", command)
            address: int = int(command[-3], 16)
            size: int = int(command[-2], 16)
            position: int = address - 0x100000
            offsets.append(position)
            self.assertLessEqual(size, flash_dut.FLASH_READ_CHUNK_SIZE)
            if failures.get(position, 0):
                failures[position] -= 1
                return subprocess.CompletedProcess(
                    command, 2, "", "A fatal error occurred: Corrupt data, expected 0x1000 bytes "
                    "but received 0xff0 bytes",
                )
            Path(command[-1]).write_bytes(source[position:position + size])
            return subprocess.CompletedProcess(command, 0, "ok", "")

        tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=read_chunk,
        )
        self.assertEqual(source, tool.read(0x100000, len(source), backup))
        self.assertEqual(source, backup.read_bytes())
        self.assertFalse(backup.with_name("resumed.bin.chunk").exists())
        self.assertEqual([0, 0x10000, 0xF000, 0x1F000, 0x1E000, 0x1E000, 0x2E000], offsets)
        self.assertEqual({0x10000: 0, 0x1F000: 0, 0x1E000: 0}, failures)

    def test_failed_flash_reads_preserve_existing_backup(self) -> None:
        backup: Path = self.root / "recovery.bin"
        mode: str
        for mode in ("first chunk", "later chunk", "changed overlap", "changed overlap reset failure"):
            with self.subTest(mode=mode):
                backup.write_bytes(b"previous backup")
                attempts: int = 0
                resets: int = 0

                def run(command: list[str], failure_mode: str = mode, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                    nonlocal attempts, resets
                    self.assertEqual(b"previous backup", backup.read_bytes())
                    if command[-1] == "read_mac":
                        resets += 1
                        self.assertEqual("hard_reset", command[command.index("--after") + 1])
                        if failure_mode == "changed overlap reset failure":
                            return subprocess.CompletedProcess(command, 2, "", "reset failed")
                        return subprocess.CompletedProcess(command, 0, "reset", "")
                    attempts += 1
                    if ((failure_mode != "first chunk" and attempts == 1)
                            or (failure_mode.startswith("changed overlap") and attempts > 2)):
                        Path(command[-1]).write_bytes(
                            (b"x" if attempts == 1 else b"y") * int(command[-2], 16),
                        )
                        return subprocess.CompletedProcess(command, 0, "ok", "")
                    return subprocess.CompletedProcess(command, 2, "Corrupt data", "")

                tool: flash_dut.FlashTool = flash_dut.FlashTool(
                    serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
                    serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=run,
                )
                expected_error: str = ("flash contents changed during chunked read at 0xf000"
                                       if mode.startswith("changed overlap") else "failed after 3 attempts")
                if mode == "changed overlap reset failure":
                    expected_error += "; gateway reset also failed"
                with self.assertRaisesRegex(InvalidSetup, expected_error):
                    tool.read(0, 0x20000, backup)
                self.assertEqual(1, resets)
                if mode.startswith("changed overlap"):
                    self.assertEqual(3, attempts)
                self.assertEqual(b"previous backup", backup.read_bytes())
                self.assertFalse(backup.with_name("recovery.bin.chunk").exists())
                self.assertEqual([], list(self.root.glob(".recovery.bin.*")))

    def test_backup_replacement_is_atomic_and_failures_preserve_old_file(self) -> None:
        backup: Path = self.root / "atomic.bin"
        data: bytes = b"x" * 0x1000

        def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(b"previous backup", backup.read_bytes())
            Path(command[-1]).write_bytes(data)
            return subprocess.CompletedProcess(command, 0, "ok", "")

        tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=run,
        )
        mode: str
        for mode in ("write failure", "replace failure", "success"):
            with self.subTest(mode=mode):
                backup.write_bytes(b"previous backup")

                def write(path: Path, content: bytes, failure_mode: str = mode) -> int:
                    stream: BinaryIO
                    with path.open("wb") as stream:
                        if failure_mode == "write failure" and path.name == backup.name:
                            stream.write(b"partial")
                            raise OSError("disk full")
                        return stream.write(content)

                def publish(path: Path, target: Path, failure_mode: str = mode) -> Path:
                    self.assertEqual(backup, target)
                    self.assertEqual(data, path.read_bytes())
                    self.assertEqual(b"previous backup", target.read_bytes())
                    self.assertEqual(target.parent, path.parent.parent)
                    if failure_mode == "replace failure":
                        raise OSError("replace failed")
                    os.replace(path, target)
                    return target

                with mock.patch.object(Path, "write_bytes", write), mock.patch.object(Path, "replace", publish):
                    if mode == "success":
                        self.assertEqual(data, tool.read(0, len(data), backup))
                    else:
                        with self.assertRaises(OSError):
                            tool.read(0, len(data), backup)
                self.assertEqual(data if mode == "success" else b"previous backup", backup.read_bytes())
                self.assertEqual([], list(self.root.glob(".atomic.bin.*")))

    def test_flash_read_timeout_retries_at_safe_baud(self) -> None:
        bauds: list[str] = []

        def time_out_once(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(flash_dut.FLASH_READ_TIMEOUT, kwargs["timeout"])
            bauds.append(command[command.index("--baud") + 1])
            if len(bauds) == 1:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"read started", stderr=b"partial \xff")
            Path(command[-1]).write_bytes(b"\x45" * 0x1000)
            return subprocess.CompletedProcess(command, 0, "ok", "")

        tool: flash_dut.FlashTool = flash_dut.FlashTool(
            serial_dut.SerialPort("/dev/ttyUSB0", 0x1A86, 0x7523),
            serial_dut.SerialVersions("4.8.1", "3.5"), self.log, run_command=time_out_once,
        )
        self.assertEqual(b"\x45" * 0x1000, tool.read(0x8000, 0x1000, self.root / "timeout.bin"))
        self.assertEqual(["460800", "115200"], bauds)
        lines: list[str] = self.log.path.read_text(encoding="utf-8").splitlines()
        results: list[dict[str, Any]] = [
            json.loads(line.partition("ESPTOOL RESULT: ")[2]) for line in lines if "ESPTOOL RESULT: " in line
        ]
        self.assertEqual(2, len(results))
        self.assertIsNone(results[0]["return_code"])
        self.assertEqual("read started", results[0]["stdout"])
        self.assertEqual("partial \\xff", results[0]["stderr"])
        self.assertEqual(0, results[1]["return_code"])


if __name__ == "__main__":
    unittest.main()
