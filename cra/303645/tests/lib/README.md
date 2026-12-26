# CRA Functional-Test Library

This package contains shared infrastructure for the Python functional tests in
[`cra/303645/tests`](../README.md). Its purpose is to keep configuration parsing, evidence logging,
HTTP protocol handling, authentication, and common data models consistent across live-DUT tests.

The package supports Python 3.8. It is internal to this repository rather than a separately
published Python package. It is governed by the subtree instructions in
[`../AGENTS.md`](../AGENTS.md); a second `AGENTS.md` is intentionally unnecessary here.

## Architecture

The package is split by responsibility:

| Module           | Responsibility                                                                                                   |
|------------------|------------------------------------------------------------------------------------------------------------------|
| `bench_service.py` | Linux bench socket, LAN evidence, radio reservations and interface-bound hotspot HTTP                          |
| `config.py`      | Strict `.env` and generated default-configuration loading and validation                                         |
| `errors.py`      | Shared setup, connection, protocol, and authentication-mode exceptions                                           |
| `evidence.py`    | Exclusive timestamped evidence logs, structured records, HTTP transcripts, exceptions, and final verdicts        |
| `gateway.py`     | Gateway HTTP client, authentication modes, Basic and Digest authorization, and interactive ECDH authentication   |
| `http_api.py`    | Gateway endpoint names, canonical HTTP methods, statuses, headers, schemes, and the firmware API route inventory |
| `models.py`      | DUT configuration, test results, and console progress reporting                                                  |
| `netscan.py`      | LAN acquisition, progress parsing and NTP capture results                                                       |
| `webresource.py` | Unauthenticated public HTTPS fetching, bounded redirects, transport errors, and immutable observations           |
| `serial_dut.py`  | CH340 discovery, serial-tool preflight, and bounded reset/console capture with injectable hardware and clocks    |
| `flash_dut.py`   | Injectable esptool flash reads/writes and strict ESP32 partition-table and OTA metadata decoding                 |

`GatewayClient` is the main runtime boundary. It prepares requests, writes request and response
evidence, translates `requests` transport failures into library exceptions, and implements the
gateway authentication flows. Functional-test scripts build their test-specific assertions and
state transitions on top of this client.

This README describes reusable API contracts and helper behavior. For each future test runner,
document concrete procedures, capture deadlines, expected observations, verdict rules and
live-run findings in its matching `cra/303645/tasks/task_<id>.md` specification.

## Public API

### Configuration

- `load_dut_config(path)` requires `gw_id`, `gw_mac`, and `gw_hostname` in a local `.env` file and
  accepts optional `gw_fw` as a full `vX.Y.Z-dev` or `vX.Y.Z-prod` release tag with ASCII digits. Empty `gw_fw`
  becomes `None`. `gw_mac` is the nRF52 identity MAC, not an ESP32 network-interface MAC.
  Optional `wifi_ssid` and `wifi_password` must be supplied together: 1–32 and 8–63 UTF-8
  bytes respectively, without NUL characters. Their values after `=` are literal, preserving
  whitespace, `#`, and `=` without quote handling or expansion. Absent fields become `None`;
  runners decide whether the pair is required. Unknown, duplicate, missing required, and
  malformed values raise `InvalidConfig`. Errors do not echo credential values.
- `validate_hostname(value)` accepts DNS names, IPv4 addresses, and IPv6 addresses without a URL
  scheme, port, path, credentials, or surrounding whitespace.
- `load_ui_default_config(path=...)` reads the generated gateway UI defaults as a JSON object.
  Omit the path (or pass `None`) to prefer the repository-root
  `gw_cfg_default/gw_cfg_default_gen_ui.json`, then fall back to
  `gw_cfg_default_gen_ui.json` beside the test scripts, one directory above `lib/`.
  This supports standalone/Windows copies without depending on the current working
  directory. Copy the portable reference from the matching firmware checkout;
  defaults are never inferred from live DUT state. An explicit path never falls
  back, and an existing malformed repository reference is an error even if a
  portable copy exists. Missing automatic candidates report where to copy the file.
- `default_config_values(fields, path=...)` selects required fields from those defaults and rejects
  missing fields, using the same path-selection rules.
- `FACTORY_RESET_MESSAGE` and `AUTHENTICATION_DEFAULT_FIELDS` define shared functional-test policy.
  The recovery message requires the red LED completion signal (200 ms on/200 ms off) after boot-time
  erasure, warns about lost local settings, and treats about 11 seconds as typical elapsed time.
  Releasing CONFIGURE after this signal triggers another restart, after which the configuration
  hotspot opens.
  Runners decide when reset advice is appropriate and include it in evidence and terminal output.

### Models

- `DutConfig` stores the gateway ID, nRF52 MAC, and hostname. Its `base_url` property formats DNS,
  IPv4, and bracketed IPv6 URLs. Optional `gw_fw`, `wifi_ssid`, and `wifi_password` follow
  the original three fields; `wifi_password` is excluded from the dataclass representation.
- `RunResult` carries the process exit code, verdict, per-check outcomes, route coverage, and an
  optional recovery message.
- `ProgressReporter` emits numbered progress messages through an injected output callback.
  It counts phases, not result explanations. Runners should use a separate output callback for
  concise PASS/FAIL/ERROR reasons and mirror those lines with `EvidenceLog.write_line()`; neither
  `RunResult` nor `EvidenceLog.exception()` automatically prints a diagnostic to the terminal.

Ethernet and Wi-Fi use their own ESP32 MACs, which are absent from `.env`. A packet-capture caller
must identify the active link MAC from the verified DUT IP and an on-link ARP/neighbor observation
or equivalent trusted capture context; it must not substitute `DutConfig.gw_mac`. A future ESP32
Bluetooth interface must be identified separately as well. See the
[DUT configuration guidance](../README.md#dut-configuration) for the DHCP capture precondition.

### Evidence

- `EvidenceLog.create(log_dir, filename_prefix, now=...)` creates a timestamped file using exclusive
  creation. A numeric suffix prevents collisions.
- `write()` and `write_line()` record structured or plain evidence and flush immediately.
  A top-level `DutConfig` passed to `write()` has its Wi-Fi password redacted in metadata.
  HTTP transcripts and runner-specific manifests retain their existing complete-evidence contract;
  they can contain provisioned Wi-Fi credentials.
- `write_http_request()` and `write_http_response()` record complete HTTP exchanges by default.
  The bench client validator overrides response logging locally to record only HTTP status,
  encoding and byte counts. Its 1 MiB limits apply separately to the wire and decoded bodies.
- `exception()` records an exception and traceback.
- `finish()` uses one injected end timestamp for all terminal record prefixes and values, records
  duration and overall verdict, flushes, and closes the log.
- `AssertionEvidence`, `MechanismResultEvidence`, `RouteResultEvidence`, and
  `HashComparisonEvidence` are structured evidence records.

Evidence logs can contain credentials, authentication material, configuration values, and HTTP
bodies. Store and share them with the same care as DUT credentials.

### Gateway HTTP and authentication

- `GatewayCfgDesc`, `GatewayCfgLanAuthType`, and `AuthMech` contain shared gateway protocol names.
  `GatewayCfgDesc` also names Wi-Fi credential fields, the storage-presence mapping, and
  HTTP/MQTT/remote-config target and authentication fields. `GatewayStorageFile` names the
  HTTP/MQTT/statistics/remote-config client certificate/key files and server
  certificates used by data-creation tests. These are protocol descriptors, not a route
  inventory or a promise that stored contents can be read: current TLS storage uses NVS
  strings, for which `GET /extra_cfg` returns 403; callers can inspect `storage.<filename>`.
  `gateway.py` re-exports `GatewayApi` for backward compatibility.
- `GatewayClient.new_session()` disables Requests' environment settings (`trust_env=False`),
  including automatic `.netrc` authentication and environment proxies, so host settings cannot
  silently change the authentication under test.
- The session factory is `Callable[[], requests.Session]`; `new_session()` and the
  authentication models carry concrete `requests.Session` objects. Request, challenge,
  and login responses are `requests.Response` objects. Host-side transport fixtures
  subclass these Requests types and override sending so they never contact a DUT.
  Dynamic JSON bodies and decoded payloads remain typed as `Any` at the protocol boundary.
- `GatewayClient.request()` sends a request with fixed timeouts and redirects disabled by default.
  It accepts either `json_body` or `data`, but never both.
- `response_json()` validates JSON decoding and, optionally, the top-level Python type.
- `authorization_header_basic()` and `authorization_header_digest()` construct authorization
  headers. `calculate_digest_ha1()` exposes the shared HA1 calculation.
- `parse_interactive_challenge()` and `parse_digest_challenge()` validate authentication challenge
  parameters and require a space or tab after the case-insensitive authentication scheme token.
- `request_interactive_challenge()`, `submit_interactive_authentication()`, and
  `authenticate_interactive()` implement the gateway interactive authentication sequence and ECDH
  key derivation. Gateway ECDH public keys at the point at infinity are rejected with
  `GatewayProtocolError` before deriving shared key material.
- `GatewayClient.derive_ecdh(request, response)` validates the Gateway public key and returns
  the same `EcdhEvidence` used by interactive login. A setup hotspot can return the key without
  a LAN login challenge or session cookie. The [uplink fixture](../uplink_bench.py) uses this
  helper only after checking identity. It sends the encrypted provisioning body through the
  same bound session. Keep the plaintext, derived key and shared secret out of setup evidence.
- `build_encrypted_json(aes_key, payload, iv_generate=secrets.token_bytes)` returns an immutable
  `EncryptedJsonEnvelope` containing the exact UTF-8 plaintext and the Base64 `encrypted`, `iv`,
  and `hash` fields. It uses compact JSON, AES-256-CBC/PKCS7 and SHA-256 of the plaintext, matching
  Web-UI CryptoJS. The key must have 32 bytes and the injected IV generator must return 16 bytes.
  Nonfinite JSON numbers are rejected. `json_body()` returns only the three wire-envelope fields.
- `post_encrypted_json(session, path, envelope)` logs the envelope and sends it with
  `Ruuvi-Ecdh-Encrypted: true`, using normal request evidence, timeouts and disabled redirects.
  Callers own endpoint selection, authorization, mutation scope, acceptance checks and restoration.
- `calculate_interactive_response(username, password, challenge)` returns immutable
  `AuthCalculationEvidence` with HA1 input/output and the challenge-bound response. The login builder
  uses this calculation. Complete login results expose it as optional `calculation` for compatibility
  with existing manually constructed results.
- Parsed challenges and complete login results expose optional immutable `EcdhEvidence` through
  `ecdh`: both uncompressed P-256 public keys, the 32-byte shared X coordinate, and its SHA-256 AES
  key. Existing constructors remain valid. Live client results include these observations.
- `captured_requests` retains immutable `CapturedRequest` snapshots of method, URL, header pairs
  and body bytes before sending, including attempts whose response is lost. Mutable `bytearray`
  bodies are copied into immutable bytes. A body of `b""` means
  no request body; `None` marks an unsupported streaming body which is left unconsumed to preserve
  existing transport behavior. Evidence-dependent callers must reject incomplete captures.
  Capture includes all requests through that client, including recovery; it does not inspect a
  browser or make any TLS claim. These records contain secrets and belong only in local evidence.

For runtime device identification, authenticated `GatewayApi.CONFIG` (`GET /ruuvi.json`) exposes
`GatewayCfgDesc.FW_VER`, `NRF52_FW_VER`, and `GW_MAC`. Callers can reuse an authenticated configuration
response that already contains these fields. `/status.json` is network status, not the outbound
HTTP statistics report: its schema must not be inferred from `ruuvi_gw_status.schema.json`.

`GatewayApi.METRICS` (`GET /metrics`) returns Prometheus text rather than JSON. Use
`GatewayClient.request()` with the existing authenticated session so requests/responses retain
normal evidence, timeout, and redirect handling; do not use the unauthenticated public-resource
helper in `webresource.py`. The `ruuvigw_info` sample exposes `mac`, `esp_fw`, and `nrf_fw` labels.
Callers select the required observations, validate device identity, parse metrics, and compare
values across sources according to their task specification. The HTTP transport records and
returns responses without assigning a compliance verdict.

### Public web resources

`fetch_public_resource(url, evidence, *, allowed_hosts, connect_timeout, read_timeout,
max_redirects, user_agent, session_factory=requests.Session, max_response_bytes=4194304,
total_timeout=60.0, monotonic=time.monotonic)` uses a fresh caller-supplied session
and closes it after the fetch. It disables environment authentication/proxies, clears initial
credentials/cookies/parameters, and always sends `verify=True` with finite positive timeouts.
Connect, read, and total timeouts must be numeric `int` or `float` values; booleans and other
types are rejected as `InvalidSetup` before opening a session.
`max_redirects` must be a non-negative integer; invalid limits are rejected before opening the
session. Zero permits the initial request but no subsequent request to an allowed redirect target.
Responses are streamed with a 4 MiB per-response decoded-body limit and a 60-second transfer
deadline shared by the whole redirect chain. Both limits can be overridden; the size must be a
positive integer and the timeout finite and positive. The injected monotonic clock supports
offline deadline tests. Responses use 64 KiB buffered reads. During network-body acquisition, a
deadline timer shuts down a duplicate socket handle if the total budget expires, interrupting
blocked reads even while a peer keeps sending small amounts of data. The timer is cancelled and
joined and the duplicate handle is closed on every exit. Connect/header acquisition retains
Requests' timeouts, capped by the time remaining when its request starts. Cached responses and
in-memory test streams use the same size/deadline checks without a network timer; other streamed
transports must expose a socket descriptor or the fetch fails as incomplete. Only complete,
bounded bodies are cached and passed to the response evidence writer.
Limit failures raise `WebResourceConnectionError` as incomplete fetches, preserving the last
complete observation rather than reporting a truncated body as successfully fetched. Every
response is closed on success or failure, including redirects.
It uses `EvidenceLog` to record requests before transmission and responses before interpretation.
No DUT configuration is loaded. Case-specific URLs, host sets, and acceptable statuses stay in runners.

The immutable `PublicResourceResult` records the last response's status, URL, scheme, host,
headers, cookies, content type, byte length, TLS verification, any authentication challenge, and
the complete tuple of immutable `RedirectHop(status, from_url, to_url)` records. It contains no
compliance verdict. Redirects 301/302/303/307/308 are resolved explicitly; a missing/malformed
Location is a protocol error. Relative destinations are resolved against the current URL.
URL-validation diagnostics explain the rejection without including the supplied URL or userinfo.
Unsafe URL-parser exception chains are suppressed so terminal messages and exception tracebacks
cannot repeat those credentials. This also applies to malformed redirect destinations. Complete
HTTP response evidence and redirect observations still retain their original URLs and headers;
keep those local artifacts protected as described under Evidence.

An off-host or non-HTTPS redirect is recorded but not followed: `stopped_at_redirect=True`,
`final_url` still identifies the last response actually received, and the attempted destination
appears in the final redirect hop. Callers must inspect both the response and redirect observations.
`WebResourceConnectionError`, `WebResourceProtocolError`, and `WebResourceRedirectError` derive
from `WebResourceError` / `InvalidSetup`. Their optional `observation` retains the last complete
response and known redirects when later transport/protocol/loop/overflow failures prevent completion.
This lets runners preserve earlier failed checks while reporting an overall ERROR. Transient HTTP
status classification and all accessibility assertions remain the runner's responsibility.

### Linux bench service

[`bench_service.py`](bench_service.py) connects to the
[installed Linux service](../../../../integration_tests/bench_service.md) as the test operator.
Importing the module opens no socket. The service handles privileged host operations for the
Gateway and adapter selected at installation. The runner keeps Gateway credentials, HTTP
sessions, UART access, evidence interpretation and verdicts local.

The [`BenchServiceTests` suite](../test_lib.py) uses simulated sockets, routes and HTTP
sessions. To run just these client tests from `cra/303645/tests/`, use the following command.

```bash
.venv/bin/python -m unittest --verbose test_lib.BenchServiceTests
```

The [CRA client validator](../README.md#validate-the-cra-bench-client) exercises this module
against the installed service. Use `--check` for the socket and synthetic DHCP only. Use
`--live` for the three [pre-take visits](../README.md#pre-take-checks), cancellation,
hotspot visit and LAN recovery. Use `--live --case pre-take` to exercise only the
reservation failures and reacquisition, without taking over the adapter. Its
[offline tests](../test_validate_bench_service_client.py) exercise the same client through
fake transport boundaries and run separately from the library coverage suite.

#### Connections and evidence

Use a fresh `bench_connection()` context for each radio reservation, LAN acquisition or DHCP
capture. It checks that the peer on `/run/ruuvi-bench.sock` runs as root before sending
settings, negotiates protocol v3 and yields a `BenchClient`. Missing or incompatible services
produce [installation guidance](../../../../integration_tests/bench_service.md#install-or-update).
For permission errors, check the operator’s
[group and socket access](../../../../integration_tests/bench_service.md#socket-activation-and-access).

- `request(operation, **fields)` sends one control message and validates the reply.
  `receive(operation)` reads a follow-up message. `read_block(size, limit)` validates the
  declared size and reads exactly that many bytes across sequenced packets. Each record
  must fit within both the 65,536-byte limit and the remaining byte count. DHCP capture
  uses `single_record=True` to require one nonempty record of exactly `size` bytes.
- `read_block()` raises `InvalidSetup` and ends the session if the size or a record is
  invalid, a read times out or another I/O error occurs. The client rejects
  further requests and reads, including `confirm("close")`, because unread evidence can
  look like an acknowledgement. Exit the context and use a fresh connection for any retry.
  During a radio visit, `open_radio()` still checks the LAN route and raises
  `RadioCleanupError` for unverified restoration even if the caller caught the read error.
- `bench_connection(dhcp=True)` selects the DHCP timeout and installation guidance.
  `dhcp_check` tests the service tool with synthetic input and ends that connection.
  Use [`ServiceDhcpCapture.open()`](#dhcp-capture) for an actual capture.
- `BenchLan(gateway, lan_only=True)` uses the Gateway's nRF52 MAC to negotiate LAN v6 on
  a LAN-only or full installation. After verifying the Gateway identity, use `target(ipv4)`
  to obtain its on-link MAC. With `lan_only=False`, the client negotiates full assessment v7
  and the runner supplies the verified link MAC. `tools()` checks the service tools.
- `BenchLan.udp()` translates a supported profile into a service request. The executable,
  arbitrary options and output path stay local. The client reads bounded evidence and reports
  progress through the callback. `netscan.parse_progress_tail()` returns a `ScanProgress`
  for the latest complete record or `None` if it cannot be parsed. An incomplete final tag
  is ignored. Progress alone cannot establish coverage.
- `ServiceNtpCapture(lan, link_mac, parse_port)` implements the `netscan.NtpCapture` protocol.
  It confirms readiness in `start(dut_ip, host_ip)`.
  Wait for that confirmation before changing Gateway settings. `collect(25)` uses the supplied
  parser and returns a `netscan.NtpCaptureResult` with the source port, stdout and stderr.
  Call `stop()` in a `finally` block even if startup fails.

#### DHCP capture

Use `ServiceDhcpCapture.open(hostname=config.gw_hostname, gw_mac=config.gw_mac)` as a context
manager after verifying the Gateway. It works with a full, LAN-only or DHCP-only installation
that has a Gateway hostname. Each capture owns a fresh protocol v3 connection.

1. The client checks the root peer and resolves one Gateway LAN IPv4 address. It sends only
   that address and the configured nRF52 identity MAC with `dhcp_start`. The service checks
   the installed policy and selects the on-link interface and Ethernet MAC.
2. The context yields `capture` only after the service confirms readiness and the client
   validates the interface name and a nonzero unicast Ethernet MAC distinct from the nRF52
   identity. The runner can record `capture.address`, `capture.interface` and
   `capture.ethernet_mac` before performing its own reset or UART observation.
3. Call `capture.stop()` once inside the context. It sends `dhcp_stop` and returns raw bytes
   only if one complete record matches the declared size of 1 to 65,536 bytes. A split,
   truncated or oversized record raises `InvalidSetup`. Parsing and verdicts belong to the
   runner.

Leaving the context without stopping closes the socket and aborts the capture, including
on cancellation or a runner exception. A failed stop cannot be retried. The handle cannot
be used to collect data after exit. The service limits an active capture to 60 seconds.

#### Radio sessions and recovery

Use `radio_target(settings, config)` to read the top-level `wifi_adapter`, resolve one Gateway
LAN IPv4 address and record its independent route before any reservation. This returns a
`RadioTarget` with `address`, `adapter`, `ifindex` and `route`. Pass `previous=target` to recheck
the adapter name, Linux interface index and route without repeating DNS while the Gateway
is off the LAN. A missing or replaced station raises `AdapterChanged` even if its name is
reused. Stop the run and verify the original station before retrying.

After verifying the Gateway on the LAN, use `open_radio(settings, config, lan_source)` as a
context manager. Supply the host LAN source address and pass `target=target` to enforce the
baseline from the initial check or an earlier `radio.target`. After reservation the client
tests interface binding and rechecks the index immediately before `take`. A mismatch
requires an acknowledged close. The uplink fixture also checks the index before the
reference AP refresh. The client compares the LAN interface, source address, next hop
and routing table before each pinned reservation and again at cleanup.
Release the reservation before waiting for operator input. The service closes idle radio
sessions after 15 minutes and limits each worker to 65 minutes.

- `BenchRadio.scan(seconds)` returns the setup BSSID or `None` after a completed scan.
  `ScanInterrupted` allows another scan in the same reservation and cannot establish absence.
  Supplying `reference=(bssid, frequency_mhz)` to `open_radio` selects v7 for channel-specific
  recovery checks. A single-channel miss cannot establish hotspot closure.
- Call `join()` after a match. The hotspot must be directly reachable through the reserved
  station using the leased address. Call `bind(session)` on a fresh session. The adapter
  checks the lease and binds HTTP to that address and interface. Only requests to
  `http://10.10.0.1/` and its paths are allowed. Proxies, direct HTTPS requests and
  redirects to HTTPS are rejected before contacting the destination. Keep LAN sessions
  separate. Call `leave()` before another scan.
- Ctrl+C between operations allows a normal close. If Ctrl+C interrupts a send or receive,
  the client stops using that connection. A pending reply cannot confirm cleanup.
  `open_radio()` still checks the LAN route and raises `RadioCleanupError` with the
  original `KeyboardInterrupt` as its cause. Verify host networking before retrying.
- `open_radio()` checks the original LAN route on exit from the first `reserve` attempt.
  If the reply is lost, malformed or interrupted, the worker may already hold the lock.
  The client discards that connection without sending `close` or reading a pending reply
  and raises `RadioCleanupError`. After a successful reservation it requires an acknowledged
  close even if the adapter name or bind probe fails before `take`.
- An explicit v3 reservation rejection preserves the service diagnostic. The v3 worker
  reports cleanup failure separately. A terminal v7 error must explicitly confirm restoration.
  A changed or unverifiable route also raises `RadioCleanupError`. Its `route_verified` flag
  records whether the original LAN route matched at cleanup. A true value says nothing
  about service restoration. Only retry an `AssociationFailed` after exiting the context
  with verified cleanup. Restore any Gateway settings separately in the runner.

The [shared uplink workflow](../README.md#shared-ethernet-and-wi-fi-tests) pins the adapter,
LAN route and reference access point across setup visits. The service checks the reference
during each full observation. A miss on one channel or an interrupted observation cannot
establish closure. Require two consecutive completed full observations with the hotspot absent
before returning to LAN measurements. A changed setup BSSID blocks further writes.

### LAN scan acquisition

`lib.netscan` provides verdict-free network acquisition for full-range interface tests.
`resolve_host()` selects the first IPv4 address and retains all resolved addresses; failures are
`ScanError` setup errors. `check_nmap()` checks executable presence and a parseable minimum version,
then probes Nmap's own UDP privilege with a bounded one-port loopback scan. A capability on Python
alone does not transfer to the Nmap child process. Its executable lookup, subprocess, and privilege
check are injectable.

`run_tcp_connect_scan()` uses nmap `-sT -sV`; `run_udp_scan()` uses `--privileged -sU -sV` with
`--defeat-icmp-ratelimit`. Both accept an optional per-host `scan_delay_ms` for Nmap
`--scan-delay`. Host timeout and scan delay must be positive integers; retries must be a
non-negative integer. Invalid limits, including non-finite numbers, raise `ScanError` before
creating temporary files or launching Nmap. Both scans use an outer subprocess timeout,
preserve a nonzero Nmap exit diagnostic even when XML is
absent, and parse completed nmap XML. `ScanResult` is immutable and
retains the exact command, raw XML, elapsed time, confirmed-open ports, state counts, explicit port
observations, and typed `ExtraportsGroup` records. Nmap can compress multiple closed, filtered,
`open|filtered`, or `closed|filtered` groups without listing their individual port IDs. In that case, the corresponding
port sets contain only explicitly listed ports; counts still cover the full requested range.
The optional `enumerate_ports=True` mode adds Nmap `-d3` so indeterminate port IDs remain available
for coverage evidence; it rejects a result that still compresses an indeterminate group. Optional
`defeat_icmp_ratelimit` and `service_detection` settings let callers choose scan behavior without
changing the default scan command.
With `--defeat-icmp-ratelimit`, Nmap labels nonresponsive UDP ports `closed|filtered`; this is as
indeterminate for listener absence as `open|filtered` and never a confirmed closed port. Incomplete
port coverage, timeout, malformed XML, and missing UDP
privilege raise `ScanError`. The subprocess and monotonic clock are injectable.

`probe_mdns()` sends a direct DNS-SD PTR query for `_services._dns-sd._udp.local` to UDP 5353. It
returns a typed answer only when the requested IP replies from UDP 5353 and advertises `_http._tcp`.
Timeout returns `None`, which callers must interpret against their scan coverage. Timeouts must
be finite, positive `int` or `float` values; booleans and other types raise `ScanError` before
opening a socket, as do non-finite or nonpositive values. Malformed non-ASCII DNS labels
also raise `ScanError`. Socket creation and I/O failures become `ScanError`, and opened sockets
are closed even on timeout or failure. Its socket factory is injectable.

`duration_text(seconds)` formats elapsed time as `HH:MM:SS`. Use
`scan_progress_text(label, status, elapsed)` with `parse_progress_tail()` to show a known phase
and a local finish estimate when available. Missing progress and unrecognized phases have
generic messages. Progress does not establish coverage.

`WifiRecheckPolicy.remaining_counts(transport, pending, records)` summarizes completed
Wi-Fi evidence without running external tools. It returns the unresolved count after each
record, considers at most two rounds and stops at zero. Only definite observations reduce
the count. The input records are unchanged. An empty tuple means there was no applicable
record, including for Ethernet, empty inputs or a batch above the limit of 512.

The library does not map findings to IXIT entries or decide a case verdict. Direct helper contracts
are tested in `test_lib.py` without launching nmap or contacting the network.

### Serial discovery and capture

`SerialPort(device, vid, pid)` and `SerialVersions(esptool, pyserial, esptool_source=...)` are
immutable records. The optional source field preserves two-argument construction.
`preflight_serial(importer=..., find_executable=..., run_command=...)` first tries importing
esptool in the running Python environment. If that module is absent, it searches `PATH` for
`esptool`, then `esptool.py`, and runs the resolved executable with only `version`, a 10-second
timeout, captured output, and no shell. This supports ESP-IDF's standalone script even when its
directory is not on Python's import path. It records the last output line as the version and the
executable path as its source; imported packages are labeled `Python module: esptool`.
Missing dependencies inside an installed esptool are not hidden by this fallback. Failed, timed-out,
or empty-output version commands remain setup errors. Pyserial must still import in the running
Python environment because discovery and capture use its API directly. Module imports, executable
lookup, and subprocess execution are injectable. Preflight never enumerates or resets hardware.
Imports are deferred until use, so importing the helper never touches a DUT.
`discover_serial_port(enumerate_fn=...)` selects exactly one bridge with `CH340_VID = 0x1A86`;
zero or multiple matches raise `InvalidSetup` listing the matches and all enumerated ports.
The default enumerator uses `serial.tools.list_ports.comports()`.

`SerialTransport.preflight()` also checks that the selected tool exposes the Python
`ESP32ROM` API and caches its constructor. The PATH fallback loads the selected standalone
Python script (such as ESP-IDF 4.2.5's `esptool.py`) without invoking its CLI entry point.
A launcher that only exposes a command cannot share a serial connection. If preflight
reports this error, install the [project requirements](../requirements.txt) in the active
interpreter. Run boot capture in the main thread on a POSIX host with `ITIMER_REAL` free.
The transport uses that timer for the reset deadline and restores the previous alarm handler.

#### Reset and capture

Verify the task's identity and baseline requirements, use `discover()` to select the single
CH340 and start any packet capture or other observers first. The bench must support
esptool reset wiring. Call `capture(port, evidence, duration=30.0, *, stop_when=None)`
for the entire operation.

1. `open_serial(port, baud, timeout)` opens the UART once at 115200 baud. On Linux the port
   is exclusive. During open the pySerial 3.5 control hooks clear DTR and RTS together
   with one `TIOCMBIC`. Releasing DTR alone while RTS is active can briefly pull EN low.
   Driver transitions at open remain possible. A control-line error or a reconnect attempt
   aborts acquisition.
2. The transport passes the open connection to esptool's `ESP32ROM`. It connects with
   `default_reset` (up to three attempts), reads the ESP32 MAC and calls `hard_reset()`
   to start the application. The 20-second reset budget reserves two seconds for
   `hard_reset()`. ROM setup, connection and the MAC read share the first 18 seconds.
   Once the ROM object exists, the transport also attempts to leave download mode after
   an error, timeout or cancellation. It arms a fresh alarm for at most two seconds,
   limited to the time left before the original deadline. If no time remains, it skips
   the reset attempt and reports that recovery timed out.
   It never flashes or erases a partition. The ESP32 MAC cannot replace the nRF52
   `gw_mac` from the authenticated HTTP identity check.
3. Read the same UART immediately after the hard reset. There is no reopen, additional
   reset, sleep or receive-buffer flush. pySerial clears queued input during open, which
   is why opening a new reader at this point could lose the first boot banner.

`ESPTOOL RESET TOOL` and `ESPTOOL RESET COMMAND` identify the source, API operations,
port, baud rate and attempt limit before acquisition. `ESPTOOL RESET RESULT` records
`SerialCommandResult(return_code, stdout, stderr)`. For the in-process API, zero means
the reset sequence completed. A failure records `None`, partial output and the error.
If recovery also fails, the log records both errors and the caller receives the original
failure or cancellation. Check that the Gateway has resumed normal operation before retrying.
The caller must still verify the required boot evidence. Treat missing or incomplete
startup evidence as an acquisition error. Waiting longer cannot fix ROM download mode.

#### Standalone operations and read limits

- `observe(port, evidence, duration=30.0, *, stop_when=None)` opens the port for passive
  observation and issues no esptool reset.
- `reset(port, evidence)` is a reset-only subprocess for callers that need no console.
  It runs the selected PATH executable or `sys.executable -m esptool` with
  `--port <port> --baud 460800 --before default_reset --after hard_reset read_mac`,
  without a shell, with a 20-second timeout. Evidence includes the exact command, exit
  code and output, including partial output on error. Use `capture()` whenever the boot
  console matters.

Both reading methods validate a finite positive numeric duration before opening the
port or resetting. Each read is bounded by 250 ms and the remaining window.
`stop_when` receives cumulative decoded text after each read. Check complete lines to
avoid truncating a value split across chunks. A true result ends capture immediately.
Without a predicate, reads continue until the deadline. The transport logs
`RAW BOOT CONSOLE` even after a partial read failure and closes the port on every exit.
Runners interpret banners, compare versions and decide verdicts.

Enumeration, serial opening, tool preflight, the ROM loader (`rom_loader`), monotonic
time, subprocess execution and the Python executable are injectable. The legacy `sleep`
parameter remains unused. `PortInfo`, `SerialConnection` and `Esp32Rom` describe the
interfaces. Direct tests in [test_lib.py](../test_lib.py) use fake ROM calls and private
pseudo-terminals with mocked control lines to check reset order, the first boot bytes,
timeouts, evidence and cleanup. Runner tests cover their own observations and verdicts.

For a hardware check, follow the [UART validation procedure](../README.md#validating-uart-boot-capture).
[validate_uart_boot_capture.py](../validate_uart_boot_capture.py) exercises the public
`SerialTransport` methods, including interrupted capture and reacquisition. Its
[offline tests](../test_validate_uart_boot_capture.py) drive the same transport with
simulated ROM calls, USB discovery and serial reads.

### ESP32 flash access

`flash_dut.FlashTool` uses the serial preflight's selected esptool source and CH340 port. Its
subprocess runner is injectable. Every `chip_id`, `flash_id`, `read_flash`, and `write_flash`
command explicitly uses `--baud 460800`. UART boot capture remains at 115200 baud. Reads use `--before default_reset --after hard_reset`;
writes use `--after no_reset` so
the caller can attach UART capture before an explicit hard reset. Every command has a finite
timeout and evidence of the exact command and result. Command exceptions also record a structured
result with any available return code and partial stdout/stderr before raising `InvalidSetup`.
Byte output is decoded as UTF-8 with `backslashreplace`; unavailable output becomes an empty
string and an unavailable return code becomes `None`. Each flash read command has a 30-second
timeout; write timeouts scale with transfer size. `read()` assembles a partition from complete
64 KiB esptool reads. An existing backup remains in place throughout acquisition and validation.
The complete replacement is written to a temporary directory beside the backup and atomically
renamed over it; acquisition, validation, or replacement failures leave the old backup intact.
Temporary replacement files are cleaned up on success or failure.
On corrupt data, a short read, or a read timeout, it retries at 115200 baud.
After a failed or short read, it resumes one 4 KiB sector before the last saved boundary and checks
overlapping bytes. It permits three failures without new progress, clears that count when new bytes
are saved, and writes the final backup only after the requested byte count is complete;
`write()` requires complete 4 KiB aligned sectors because
esptool erases flash by sector. Both methods reject negative offsets, and `read()` requires a
positive size. Invalid ranges raise `InvalidSetup` before touching files or invoking esptool.
Policy about permitted partitions remains with the caller.
After all read attempts fail or overlapping bytes disagree, `read()` makes a best-effort
`read_mac` hard reset before raising `InvalidSetup`, preserving the existing backup.
Reset failure is reported alongside the original read failure.

`parse_partition_table()` validates the ESP-IDF MD5 record when present and converts the
on-device binary table to immutable `Partition` records, rejecting non-ASCII names as `InvalidSetup`;
`parse_partition_csv()` does the same for the repository layout, rejecting negative offsets and
non-positive sizes as `InvalidSetup`. Zero is a valid offset. Callers compare the full tuples
before writing. `Partition.flags` preserves the complete 32-bit binary flags word and participates
in equality; its default is zero for existing constructors. CSV flags accept `encrypted` (bit 0)
in a colon-separated list, matching ESP-IDF v4.2.5; omitted or empty flags mean zero, and unknown
flag names raise `InvalidSetup`. A binary terminator must have magic, type, and subtype all erased
(`0xff` across its first four bytes); malformed or missing terminators raise `InvalidSetup`.
The terminator must fit within the table, including after an optional MD5 record. Its remaining
28 bytes and all bytes after the terminator are ignored, matching the bootloader with or without
MD5. Invalid checksums and multiple MD5 records raise `InvalidSetup`.
`decode_otadata()` validates both OTA selection entries' sequence, state, and
ESP-IDF seeded CRC (`zlib.crc32(sequence_bytes, 0xFFFFFFFF)`),
then selects the highest valid sequence, retaining entry 0 on a tie as the pinned bootloader does.
CRC-valid sequence zero is accepted; subtracting one wraps as a 32-bit unsigned value and
selects `ota_1` in this two-slot layout. Sequence `UINT32_MAX` and INVALID/ABORTED states remain invalid.
Equal valid sequences select the same OTA slot. No valid entry raises `InvalidSetup`. Direct parser and tool tests
live in `test_lib.py`.

### HTTP inventory and errors

- `GatewayApi`, `HttpMethod`, `HttpStatus`, `HttpHeader`, and `HttpAuthScheme` centralize endpoint
  paths and HTTP vocabulary in `http_api.py`.
  Named statuses cover all common firmware responses documented in `docs/http_api.md`, including
  400, 409, 502, 503, and 504.
  `HttpStatus.C_404_NOT_FOUND` represents unavailable routes; runners decide where it is expected
  (for example, hotspot-only `/info.json` on LAN after authorization succeeds). Authentication
  runs before dispatch: in default mode, missing/Basic/Digest credentials without an authorized
  cookie produce 302; a rejected bearer produces 401. Neither denial reaches the route
  availability check, so 404 is not a substitute for an authentication-denial status.
- `ApiRoute`, `API_INVENTORY`, and `EXPECTED_API_INVENTORY` define the canonical 26-route firmware
  API matrix.
- `InvalidSetup` is the common setup-error base class. `InvalidConfig`,
  `GatewayConnectionError`, `GatewayProtocolError`, and `GatewayAuthenticationModeError` provide
  more specific failure categories.

## Usage

Run examples from `cra/303645/tests` so the `lib` package is importable.

Load the DUT configuration:

```python
from pathlib import Path

from lib.config import load_dut_config

config = load_dut_config(Path(".env"))
print(config.base_url)
```

Create and finish an evidence log:

```python
from pathlib import Path

from lib.evidence import AssertionEvidence, EvidenceLog

log = EvidenceLog.create(Path("logs"), "test_example")
try:
    log.write("ASSERTION", AssertionEvidence("gateway responded", "PASS", 200))
finally:
    log.finish("PASS")
```

Use the gateway client with an interactive login:

```python
from pathlib import Path

from lib.config import load_dut_config
from lib.evidence import EvidenceLog
from lib.gateway import GatewayClient

config = load_dut_config(Path(".env"))
log = EvidenceLog.create(Path("logs"), "interactive_login")
verdict = "ERROR"
try:
    client = GatewayClient(config, log)
    result = client.authenticate_interactive("Admin", config.gw_id)
    verdict = "PASS" if result.login_response.status_code == 200 else "FAIL"
finally:
    log.finish(verdict)
```

## Unit tests

Always run `cra/303645/tests/.venv/bin/ruff check cra/303645/tests` from the repository root before
changes and before handoff, even for library documentation changes. Fix all findings and require a
clean final check; see [`../AGENTS.md`](../AGENTS.md) for the annotation and exception-handling
conventions. Ruff does not replace the dedicated unit tests and coverage gate below.

The root command automatically discovers `cra/303645/tests/pyproject.toml`. To select
it explicitly from the repository root while preserving relative settings, use
`(cd cra/303645/tests && .venv/bin/ruff check --config pyproject.toml .)`.
See [Required linting](../README.md#required-linting) for working-directory semantics
and configuration-discovery verification.

The dedicated library test module is [`../test_lib.py`](../test_lib.py). Locating it outside `lib/`
is intentional and follows normal Python project structure: `lib/` contains reusable runtime code,
while its tests live in the enclosing test project. This also prevents test helpers from becoming
part of the library API.

Set up the Python 3.8 environment and run the library tests:

```bash
cd cra/303645/tests
python3.8 -m venv .venv
.venv/bin/python -m pip install --requirement requirements.txt
.venv/bin/python -m unittest --verbose test_lib.py
```

The unit tests are deterministic and do not contact a DUT or the network. HTTP sessions, random
bytes, clocks, and protocol responses are injected or faked.

## Code coverage

Measure statement and branch coverage for `lib/` using only its dedicated unit tests:

```bash
cd cra/303645/tests
.venv/bin/python -m coverage erase
.venv/bin/python -m coverage run --branch --source=lib -m unittest test_lib.py
.venv/bin/python -m coverage report --show-missing
```

Generate a browsable HTML report when investigating missed lines or branches:

```bash
.venv/bin/python -m coverage html
```

Open `htmlcov/index.html` locally. The report artifacts `.coverage` and `htmlcov/` should not be
committed.

The GitHub Actions workflow [`../../../../.github/workflows/cra-python-tests.yml`](../../../../.github/workflows/cra-python-tests.yml)
runs branch coverage and applies `coverage report --fail-under=95`. `coverage.py` exits with a
nonzero status if total coverage is below 95%, so the workflow job and its required status check
fail.

The threshold is a guardrail rather than a substitute for useful assertions. New tests should
exercise behavior and failure handling rather than adding calls solely to execute lines.

## Extending the library

Keep additions reusable across more than one functional test. Preserve backward compatibility for
existing scripts, use dependency injection for network, randomness, clocks, or subprocesses, and
add direct library tests only to `test_lib.py`. Scenario-specific orchestration and compliance
assertions belong in the corresponding `test_<id>.py` and `test_test_<id>.py` pair.
