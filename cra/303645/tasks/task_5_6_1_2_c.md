# Task: Automate ETSI Test Case 5.6-1-2, Unit c

**MAC identity for this task:** `.env` `gw_mac` is the nRF52 identity MAC checked against
authenticated `/ruuvi.json`; it is not the ESP32 Ethernet or Wi-Fi MAC, nor any future ESP32
Bluetooth MAC. For link-layer observations, obtain the active interface MAC from the verified DUT IP
and an on-link ARP/neighbor entry or equivalent trusted context; do not filter frames on `.env`
`gw_mac`. See [DUT configuration](../tests/README.md#dut-configuration).

## Current implementation contract

Read the [automation definitions](../Functional_Test_Automation_Assessment.md#status-vocabulary-and-legend),
[test README](../tests/README.md), [CRA test rules](../tests/AGENTS.md), and
[shared-library API](../tests/lib/README.md) before implementing this task. Unit c uses a
**HYBRID** workflow. The operator opens the setup hotspot when prompted, and the runner
collects evidence and determines the verdicts. Offline tests verify the runner's behavior.
Functional evidence requires a live DUT.

- Use Python 3.8 and explicit, accurate annotations for every variable, parameter, return value,
  constant, attribute, fixture, and local binding. Follow the rules for loop, unpacking, context,
  exception, and comprehension bindings in the CRA test rules. Use postponed annotations while
  keeping runtime type expressions compatible with Python 3.8; do not use broad types to evade
  typing.
- Use shared protocol/configuration descriptors and immutable dataclasses for stable records;
  dictionaries belong at real JSON/header/XML mapping boundaries. Use f-strings for dynamic text.
- Keep imports free of network/hardware access; guard `main()` with `if __name__ == "__main__"`.
  Inject sessions, randomness, clocks, output, work directories, and applicable hardware/subprocess
  boundaries.
- Reuse `EvidenceLog`, `ProgressReporter`, and `RunResult`. Log requests before sending and
  responses before interpreting. Print `Open log file: <path>` once and mirror each
  `[Step N out of M]` line into evidence with its UTC timestamp; keep secrets off the console.
  Preserve per-check outcomes in final evidence, not only the overall verdict.
- Put direct shared-library tests only in `test_lib.py`; case suites test their runner's sequencing,
  assertions, recovery, evidence, and exit codes. Import only the matching runner, never another
  case's runner or implementation tests. Reuse applicable offline fixtures from
  [`test_support/fake_gateway.py`](../tests/test_support/fake_gateway.py); shared fixture contract
  tests belong in `test_test_support.py`, and fixtures must stay outside `lib/`.
- Extend reusable APIs backward-compatibly and update `lib/README.md` for changes. Related
  `test_lib.py`, shared-fixture tests, and guidance updates are part of the deliverable when needed;
  preserve unrelated tests, firmware, assessment/IXIT documents, and user changes.
- Return 0 for PASS, 1 for an observed assertion FAIL, and 2 for setup, transport, protocol, or
  recovery ERROR. Incomplete required checks cannot yield PASS. Preserve earlier per-check FAIL
  evidence when a later ERROR prevents completion. Offline tests verify implementation, not ETSI
  compliance; only execution against the specified real target supplies functional evidence.

## Mandatory factory-default precondition and recovery

Before test-specific probes, scans, resets, or mutations, load `.env` through
`load_dut_config(Path(".env"))`, authenticate as `Admin`/`gw_id` through `GatewayClient`, and read
`GET /ruuvi.json`. Select every configuration field relevant to this task with
`default_config_values()` from
[`gw_cfg_default_gen_ui.json`](../../../gw_cfg_default/gw_cfg_default_gen_ui.json). Always include
`lan_auth_type`, `lan_auth_user`, `lan_auth_api_key_use`, and `lan_auth_api_key_rw_use` for
authentication checks. Compare the public representation directly by type and value; do not derive
defaults from saved secrets, duplicate default constants, or change the DUT to manufacture its
baseline.

A non-200 default login must mark the shared `FACTORY_RESET_MESSAGE` before raising setup ERROR.
Catch Basic/Digest `GatewayAuthenticationModeError` even when interactive login raises before
returning. Retain recovery advice in both `RunResult.recovery_message` and terminal/evidence output.
Once configuration is available, validate any exposed MAC before default fields: a wrong or
malformed identity is ERROR without reset advice. If MAC is absent, a non-default baseline is ERROR
without reset advice for an unverified device. Missing, wrongly typed, or non-default required
fields stop the run before probes or mutations; only a verified identity permits baseline reset
advice.

Use the shared reset instruction: back up needed settings; local configuration, credentials, tokens,
and uploaded certificates/private keys are erased and connectivity is interrupted, while cloud
accounts and forwarded data remain. Hold CONFIGURE through the initial restart until repeating red
200 ms on/200 ms off signals boot-time erase completion, then release. Release triggers another
restart, after which the configuration hotspot opens. About eleven seconds is observed elapsed time,
not a fixed threshold; the five-second restart timer alone does not prove erasure.

## DUT regression and state-preservation requirements

- Use `GatewayClient.new_session()` with `trust_env=False`, finite timeouts, and disabled redirects
  for negative probes. Keep baseline/authorized sessions separate from unauthenticated and bearer
  probes. Reuse shared challenge, Basic/Digest, ECDH, and checked-JSON helpers.
- Compare decoded values by type and equality, never string/object identity. Each configuration
  validator needs independently JSON-decoded equal, unequal, missing, and wrong-type fixtures,
  including boolean/integer equality traps.
- Complete safer probes across all schemes in a prepared state before potentially mutating probes,
  including positive reads where applicable. Abort negative probes on unexpected authorization
  success; still run mandatory final verification/restoration. Keep progress phases distinct by
  authentication mode. Empty bodies do not make destructive handlers safe.
- Verify route-specific expectations against [the HTTP API](../../../docs/http_api.md) and handlers.
  Use only the task's required routes; do not inherit a predecessor's matrix count. If an inventory
  check is required, cover length, uniqueness, canonical membership, and completed coverage. For LAN
  `GET /info.json`, authentication precedes dispatch: missing/Basic/Digest credentials without an
  authorized cookie return 302 in default mode, and rejected bearer tokens return `401`. The
  hotspot-only 404 occurs only after authorization succeeds; reject it in negative probes.
- Track the active mechanism/check explicitly. Defer PASS until all its controls finish; a later
  failure replaces that mechanism's PASS without erasing another mechanism's completed PASS.
  Provisioning, read-back, and required login controls form setup; exceptions there are ERROR.
  Attribute rejected security assertions and final hash failures to the responsible check.
- Before mutation, obtain two stable authenticated configuration reads and retain the full baseline.
  Send only fields within this task's mutation scope. Partial JSON parsing can rewrite omitted
  fields; copying the current configuration does not guarantee preservation. Authentication-only
  changes must omit unrelated MQTT fields. Detect side effects with complete configuration
  comparisons; never normalize them away or add unrelated fields merely to hide a mismatch. An RW
  authorization-only probe uses exactly `POST /ruuvi.json` with `{}` and hash verification.
- Save candidate recovery credentials before each possibly applied change and retain prior
  candidates until verified. Restore and verify after partial setup, failures, and exceptions. A
  changed or unverifiable final state outside the requested lab provisioning prevents PASS.
  Unverified restoration requires an overall ERROR with operator recovery advice. Retain
  any proven security FAIL in its own outcome.
- Host tests must validate complete login bodies independently, including password response, session
  cookie, and outstanding challenge; consume successful challenges and reject missing, stale,
  replayed, or cross-session submissions. Include a full run through the real client and fake HTTP
  transport. Model Basic/Digest setup challenges faithfully.
- Assert exact prepared request order, scheme, method, path, body, session, and redirect settings
  against independent expectations. Cover late safer-phase failures, immediate aborts, partial
  mutation, recovery candidates, failed restoration, final mismatches, and evidence/outcomes. Direct
  parsing, crypto, and evidence-serialization tests remain in `test_lib.py`.

## Objective

Create a Python functional test for **ETSI EN 303 645 / ETSI TS 103 701 test case 5.6-1-2, Test Unit
c: Undocumented Logical Interfaces (Network Scanning)**.

The test must run against a physical Ruuvi Gateway and prove, by active network discovery, that in
the **initialized operational state** the DUT exposes **only the logical network interfaces declared
as enabled in [`IXIT 28-LogIntf`](../ixit_28-LogIntf.md)** — the Port 80 HTTP server and
the Port 5353 mDNS responder — and that **every interface declared _Disabled_ or _Transient_ is genuinely not
listening**. Every open socket found by the scan must map to an _enabled_ IXIT 28 entry; every open
socket without such an entry, and any transient/disabled interface that is unexpectedly active, must
be reported as a finding.

Use [`cra/303645/tests/lib`](../tests/lib/README.md) as the primary implementation reference. Follow
the structure, execution contract, and user experience of the existing tasks
[`task_5_1_5_2_b.md`][brute-force-task] and [`task_5_1_1_2_b.md`][password-task] and reuse the
shared modules in [`cra/303645/tests/lib`](../tests/lib/README.md) rather than duplicating
configuration, logging, model, result, or error-classification code. Treat `nmap`, firmware, and
IXIT sources as behavioral references rather than implementation templates.

## Relationship to test 5.5-5-2 Unit B (shared scan helper, distinct normative units)

This unit and **5.5-5-2 Unit B** ([`task_5_5_5_2_b.md`](task_5_5_5_2_b.md)) both rely on full-range
network port scanning and comparison against `IXIT 28-LogIntf`, and both are permitted to share one
scanning helper. **They are distinct normative units and must remain two separate test scripts with
their own verdicts and evidence logs.** Do not merge them.

- **This unit (5.6-1-2 c)** belongs to provision **5.6-1** (_Unused Network and Logical Interfaces
  Are Disabled_). Its focus is **minimization and disablement**: the scan confirms that no
  undocumented logical interface exists and that interfaces IXIT 28 marks _Disabled_
  (`LogIntf-Custom-HTTP-Telemetry`, `LogIntf-Custom-Stream-Telemetry`) or _Transient/On-demand_
  (`LogIntf-Hotspot-DHCP-Server`, `LogIntf-Hotspot-DNS-Server`, `LogIntf-WiFi-WPS-Client`) are **not
  listening** in the initialized, non-hotspot state. It is paired with 5.6-1-2 Unit a (interface
  status matching, HYBRID) and Unit b (undocumented _physical_ interfaces, MANUAL) — those are out
  of scope here. This unit's comparison set is the full **enabled** IXIT 28 set, with
  `IXIT 15-PhyIntf` as physical-interface context. Source:
  [`Self_Assessment_Test_Group_5_6-1.md`](../Self_Assessment_Test_Group_5_6-1.md), test case 5.6-1-2
  (lines 57-79), Unit c row (line 72), summary line 89.
- **5.5-5-2 Unit B** belongs to provision **5.5-5** (_Auth/Authz for security-relevant configuration
  functions_). Its focus is that **no undocumented listener can carry a security-relevant
  configuration/management function**, cross-referencing `IXIT 13-SoftServ`. Same scanning
  mechanism, different normative question and comparison model.

Implement a shared, backward-compatible helper (see _Shared scanning helper_). Whichever task is
implemented first creates `lib/netscan.py`; the second reuses it without changing its behavior. Each
test keeps its own comparison model, assertions, verdict aggregation, and host-side tests. Do not
let one unit's expectations leak into the other's runner.

## Deliverables

1. Create `cra/303645/tests/test_5_6_1_2_c.py`, compatible with Python 3.8, taking **no command-line
   arguments**.
2. Create `cra/303645/tests/test_test_5_6_1_2_c.py` with deterministic host-side implementation
   tests. These mock-based tests are **not** ETSI compliance evidence.
3. Add or reuse the shared scanning helper `cra/303645/tests/lib/netscan.py` with injectable
   subprocess/resolver/mDNS/clock so host tests never invoke real `nmap`, DNS, or mDNS. Extend
   `cra/303645/tests/lib/` only where a generally reusable, backward-compatible helper is required.
4. Update `cra/303645/tests/requirements.txt` only if a new dependency is unavoidable. `nmap` is a
   system binary, not a pip package.

Do not modify firmware behavior or any self-assessment/IXIT source document.

## Normative source and interpretation

The source is [`Self_Assessment_Test_Group_5_6-1.md`](../Self_Assessment_Test_Group_5_6-1.md), test
case 5.6-1-2, **Test Unit c** (line 72) calls for comprehensive port scanning
(`nmap -p 1-65535 -sV -sU`) across Ethernet and Wi-Fi. The documented initialized listeners are
TCP/80 (`LogIntf-HTTP-Server`) and UDP/5353 (`LogIntf-mDNS-Responder`); no SSH, Telnet, or
diagnostic listener is expected.

Unit c is **HYBRID** because the WPS positive control, Wi-Fi setup and Ethernet recovery
require operator assistance. At each [setup prompt](#operator-sequence-and-recovery),
the operator briefly presses **CONFIGURE** if the hotspot is closed, then confirms with
**Enter**. The operator also selects equipment if several candidates match. The runner
compares the full-range scans with IXIT 28, identifies the dynamic SNTP source port from
outbound traffic and evaluates WPS separately from the LAN checks.

### Expected network-surface model (initialized, non-hotspot state)

Build the expected model programmatically and record it in the evidence log:

| Transport  | Port(s)                          | IXIT 28 declaration                                                                                                                                                                | Expectation on LAN, initialized state                                                                               |
| :--------- | :------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------ |
| TCP        | 80                               | `LogIntf-HTTP-Server` — **Enabled** ([IXIT 28](../ixit_28-LogIntf.md))                                                                                                             | **Open** — documented HTTP listener                                                                                 |
| TCP        | all others                       | none enabled                                                                                                                                                                       | **Closed** — any other open TCP port (incl. SSH/Telnet/diagnostic) → FAIL                                           |
| UDP        | 53/67/68                         | DNS/DHCP **clients** — outbound only ([IXIT 28](../ixit_28-LogIntf.md))                                                                                                            | Remote service ports; no persistent inbound server socket                                                           |
| UDP        | dynamic source 49152-65535 → 123 | SNTP **client** — outbound request to server UDP/123 ([IXIT 28](../ixit_28-LogIntf.md))                                                                                            | The local source port is boot-randomized, may change after reboot or SNTP restart, and is not an inbound NTP server |
| UDP        | 53/67/68                         | Hotspot DHCP/DNS **servers** — **Transient/On-demand** ([IXIT 28](../ixit_28-LogIntf.md))                                                                                          | **Not listening** (hotspot inactive) → active here would be a FAIL finding                                          |
| Wi-Fi mgmt | —                                | `LogIntf-WiFi-WPS-Client` — **Transient/On-demand** ([IXIT 28](../ixit_28-LogIntf.md))                                                                                             | Not active; out of nmap scope (802.11 mgmt) — note as a coverage limitation                                         |
| Client     | user-config                      | `LogIntf-Custom-HTTP-Telemetry`, `LogIntf-Custom-Stream-Telemetry` — **Disabled by default** ([IXIT 28](../ixit_28-LogIntf.md))                                                    | Outbound clients, disabled — no inbound listener                                                                    |
| UDP        | 5353 (mDNS)                      | `LogIntf-mDNS-Responder` — **Enabled** ([IXIT 28](../ixit_28-LogIntf.md)); firmware `start_mdns()` advertises `_http._tcp` ([`main/main_loop.c`](../../../main/main_loop.c#L485)). | **Open** — documented discovery responder; see _mDNS handling_                                                      |

The distinctive emphasis of **this** unit (vs 5.5-5-2 B) is the **disablement check**: PASS requires
not only "no undocumented open socket" but also positive evidence that the _Transient_/_Disabled_
interfaces are inactive in the initialized state (hotspot DHCP/DNS servers on UDP 53/67/68 not
listening; no custom-telemetry inbound listener). Assert these explicitly from the scan results.

### mDNS handling

As with 5.5-5-2 B: the firmware runs the documented mDNS responder on **UDP 5353**, advertising
`_http._tcp` (`start_mdns()`). The `.local` hostname resolution this suite depends on is served by
that responder. The test must:

- Confirm the responder deterministically via a direct mDNS query to UDP 5353 (definitive positive,
  immune to UDP `open|filtered` ambiguity).
- Record it and compare it to `LogIntf-mDNS-Responder`. A confirmed `_http._tcp` response is a
  **PASS contribution**. Explicitly closed 5353/udp with no direct answer is a **FAIL** for a
  missing enabled interface; an open scan result without a confirming answer, or indeterminate UDP
  state without an answer, is **ERROR**.

## IXIT declaration prerequisite and safe partial writes

[IXIT 28](../ixit_28-LogIntf.md) lists 16 logical interfaces. It declares the mDNS responder
on UDP/5353 and the SNTP client with a dynamic local source port and server destination UDP/123.
Before scanning or mutation, the runner checks the complete ID inventory and each summary row's
role/port, protocol, access and status against the reviewed model. Per-interface SHA-256 digests
also pin the whitespace-normalized Description, Access and Status fields. A missing, duplicate,
renamed, unexpected or changed declaration produces a setup **ERROR**.

The offline suite starts each case with a copy of the checked-in IXIT. Negative cases change that
copy to verify rejection. Changes to the authoritative fields require review before updating the
expected rows or digests.

Perform a separate [WPS observation](#wps-observation) for `LogIntf-WiFi-WPS-Client` on one
monitored channel during each initialized transport. Each LAN verdict uses the original 12 checks.

When targeted hotspot probes conclusively resolve ambiguous UDP 53/67/68 to closed or open,
remove those ports from each unresolved ambiguity set and its count, including `closed|filtered`,
before the SNTP-only comparison. Retain original scan observations and the independently resolved
ports alongside the unresolved values in evidence. A confirmed open hotspot port still FAILs its
security checks; unresolved hotspot ambiguity still prevents PASS.

Before scanning, capture, or mutation, require public factory-default `http_data_format` and
`http_auth` along with `use_http` and `http_url`, using the generated defaults. Firmware exposes
`use_http=true` for the cloud-only default as a compatibility representation; the same URL with
custom format or authentication can enable outbound custom HTTP telemetry. Inbound listener scans
cannot establish that this outbound client is disabled. Reject missing, wrongly typed, or unequal
values as setup **ERROR**, leaving custom-telemetry checks NOT RUN and configuration unchanged.

Before any partial configuration POST, including the empty object used to finish setup,
require factory-default `mqtt_data_format` from the generated defaults,
and require `mqtt_prefix` = `ruuvi/<verified gw_mac>/` and `mqtt_client_id` = `<verified gw_mac>`.
These last two defaults are device-derived in `gw_cfg_default.c`; derive them from the
verified response MAC in canonical uppercase, independently of valid `.env` MAC letter case. Missing, wrong-type or custom
values are setup **ERROR** before mutation, even with MQTT disabled: the firmware resets these
omitted fields on every partial POST. Do not add unrelated MQTT fields to the task's write scope.
Also gate `scan_default` and its PHY/channel defaults: the scan parser resets those omitted
fields when default scanning is enabled. Keep full baseline comparisons after the change and restoration. The fake gateway models these
parser resets and success tests verify preservation of the unrelated fields.

Record each confirmed TCP or UDP finding immediately as FAIL for its affected checks, including
custom telemetry or hotspot disablement. Later acquisition failures retain these FAIL outcomes
while making the overall verdict ERROR. Test both the open-listener and targeted-hotspot loops.
Test the actual tcpdump wrapper offline with mocked process, pipe, readiness and clock boundaries,
including split readiness, early exit, startup/capture timeouts, malformed output and kill cleanup.

Resolve the configured hostname once, record all returned addresses and the selected IPv4, and
create the HTTP client with that IPv4 literal before authentication. Identity verification, NTP
writes/restoration, packet capture, mDNS and scans must all use that same endpoint; later DNS
answers must not redirect HTTP to another device. Preserve the original configured hostname and
selected HTTP base URL in evidence.

## Tooling preconditions and privilege model

The full workflow requires Linux root privileges for adapter management and capture.
The following `nmap` requirements also apply.

1. **Locate** `nmap` (`shutil.which`); absent → **ERROR** (precondition: `apt-get install nmap`).
2. **Version** `>= 7.40` (stable `-oX`, `-sV`, `--defeat-icmp-ratelimit`); parse `nmap --version`;
   older/unparseable → **ERROR**.
3. **Privilege**: TCP connect scan (`-sT`) needs no privilege and is definitive. UDP scan (`-sU`)
   needs `root`/`CAP_NET_RAW`; **unprivileged UDP cannot distinguish `closed` from `filtered`** and
   cannot support a completeness claim. Without privilege, the UDP portion is **ERROR** with a
   documented precondition, **never a silent PASS**.

Do not silently narrow coverage to avoid a privilege or timeout condition; return an explicit ERROR
with the documented precondition instead.

## Scan strategy

Scan the **resolved LAN IP** with `-Pn -n --reason -oX`, parsing `nmap` **XML** in the helper.

### TCP (full range, definitive)

- `nmap -sT -Pn -n --reason -sV -p 1-65535 -oX <file> <ip>`.
- Expected open set: **exactly `{80/tcp}`**, fingerprinting as HTTP. Any other open TCP port (e.g.
  `22/tcp` SSH, `23/tcp` Telnet) → FAIL.
- **False-positive handling:** re-confirm each unexpected open TCP port with an independent probe
  (second `nmap -sT -sV` of that port, or a `socket` connect + short read) before recording a FAIL
  finding.

### UDP (source-declared full range, privileged, honest interpretation)

- Target the **full `1-65535` UDP range** to match the source, using
  `nmap -sU -sV -Pn -n --reason -d3 --defeat-icmp-ratelimit -p 1-65535 -oX <file> <ip>` with small,
  documented `--max-retries` and a **finite `--host-timeout`** (named production constant) plus an
  outer subprocess timeout. Requires privilege.
- Require Nmap's `-d3` XML enumeration behavior. In the
  [7.40 release source, `PortList::isIgnoredState()`](https://github.com/nmap/nmap/blob/eb0ba33394e93107a7b6497c5005878d6caf5f46/portlist.cc#L834)
  returns false when debugging exceeds 2; the
  [XML output path](https://github.com/nmap/nmap/blob/eb0ba33394e93107a7b6497c5005878d6caf5f46/output.cc#L770)
  emits each port when its state is not ignored. This is a deliberate enumeration mechanism,
  not a claim that arbitrary debug output contains parseable port states. The runner uses the
  shared helper's `enumerate_ports=True` contract and checks completed XML, including full-range
  totals. An installation or wrapper that still compresses indeterminate states is unsupported:
  report ERROR, restore NTP configuration, and use a standard Nmap build honoring `-d3` before
  retrying. Never infer individual IDs from multiple compressed state groups, silently drop their
  counts, or mark compressed ambiguity closed. No additional full-range scan or per-port process
  is needed.
- **If the UDP scan cannot complete within the budget → ERROR** (an incomplete scan is not proof of
  absence). Do not silently reduce the range; any reduced range must be an explicitly logged,
  documented limitation, never a hidden default.
- **Honest interpretation (mandatory):** `nmap` marks non-responding UDP ports `open|filtered`. A
  sweep of `open|filtered` does **not** prove "no UDP service." Only a **confirmed `open`** UDP port
  (ideally with an `-sV` service match) counts as a discovered listener; an undeclared
  confirmed-open UDP port → FAIL. `open|filtered` and `closed|filtered` ports are recorded as
  **indeterminate**, never as evidence that those ports are closed. Unresolved indeterminacy is
  ERROR.
- Before the UDP scan, capture an outbound NTP client request from the verified DUT to the test host
  with `tcpdump`. Start capture before temporarily setting `ntp_server1` to the host IPv4 address;
  read back the change. The captured source port must be `closed|filtered` in the full scan and
  the only unresolved port after independent checks. No fixed port, earlier capture, or server
  UDP/123 substitutes for this same-run correlation. Restore `ntp_server1` and verify the
  full original configuration afterward, including
  after a lost POST response, capture failure, or scan error.
- **Deterministic positive probe** for the known responder: send a direct mDNS query to UDP 5353 and
  record the answer; feed it to the IXIT 28 comparison.
- **Disablement evidence:** explicitly assert that hotspot DHCP/DNS server ports (UDP 53/67/68) are
  not confirmed-open in the initialized state, and record this as part of the minimization verdict
  (subject to the same `open|filtered` honesty rule — use a targeted deterministic DHCP/DNS server
  probe if a definitive positive/negative is needed, otherwise report indeterminacy rather than
  asserting a false negative).

### Retries and stability

The runner uses the same verified gateway IPv4 address throughout each transport check.
Both full scans cover ports 1–65535 and allow one Nmap retry. The Wi-Fi pass leaves
more time between probes to reduce load on the gateway.

| Transport | Minimum scan delay | TCP host timeout | UDP host timeout |
| --- | ---: | ---: | ---: |
| Ethernet | 5 ms | 600 s | 1,800 s |
| Wi-Fi | 7.5 ms (8 ms in Nmap) | 2,700 s | 3,600 s |

Nmap [truncates fractional milliseconds](https://github.com/nmap/nmap/blob/master/nbase/nbase_misc.c#L325).
The runner rounds the 7.5 ms minimum up to 8 ms for Wi-Fi scans, rechecks and confirmations.
At that spacing each full Wi-Fi scan takes at least about 8 minutes 44 seconds before
retries and service detection. Each subprocess has a further 30 seconds to finish.

The runner requests Nmap timing updates every 30 seconds during scans. For example,

```text
Wi-Fi TCP port scan 40.0% | elapsed 00:12:00 | ~00:18:00 left | ETA 15:32:10 local
```

Elapsed time covers the current Nmap invocation. The percentage, time left and local
finish time refer to the current phase. Service detection may start a new percentage
after the port scan. If Nmap has no estimate, the runner shows `ETA pending`. After
45 seconds without a fresh timing record it reports elapsed time while waiting for an
update. These lines also appear in the evidence log and do not advance the 28 steps.
Only the complete scan XML can establish port coverage.

On Wi-Fi the runner requests individual port results for TCP as well as UDP. If the scan
reports only a count for some filtered ports, those ports remain unresolved. The runner
never guesses their numbers from mixed groups of omitted ports.

On both Ethernet and Wi-Fi, the runner automatically rechecks identified filtered
TCP ports on the verified gateway. Only Wi-Fi also rechecks UDP ports marked
`filtered`, `open|filtered` or `closed|filtered`, excluding the captured SNTP source
and any mDNS port already resolved by a direct answer.

The runner skips batches larger than 512 ports per protocol. A second round covers
only ports still unresolved after the first. Each round uses the current transport's
scan delay, a 120 s host timeout, one Nmap retry and a 30 s allowance for subprocess
completion. UDP rechecks omit service detection and use normal ICMP rate-limit
handling. These rounds need no operator input.

Keep the full scan, each recheck, remaining port numbers and final counts in the log.
The console shows up to eight known port numbers for each recheck and any unresolved
TCP coverage error. A count without individual port numbers remains an error.
Only a definite closed or open observation resolves an ambiguous result. An unexpected
open port still requires independent confirmation before FAIL, including when a recheck
first detects it. TCP/80 still requires HTTP identification, and mDNS still requires
its direct answer. Retain the separate hotspot server checks. Unresolved coverage
outside the single expected SNTP exception remains ERROR. A later error preserves
earlier confirmed findings and still requires NTP and Ethernet recovery.

## Hostname resolution

- Resolve `gw_hostname` (`socket.getaddrinfo`, prefer IPv4); record the address.
- The default `.local` name requires host mDNS (`avahi-daemon` + `libnss-mdns` or equivalent); on
  resolution failure → **ERROR** with a documented precondition (enable mDNS resolution, or set
  `gw_hostname` to an IP literal in `.env`, which `lib.config` accepts).
- On multiple addresses, scan the primary IPv4 and log the set; IPv6-only resolution is a logged
  ERROR/limitation unless an IPv4 is available.
- Run from a host on the **same LAN segment** as the DUT so the LAN listening surface is measured.

## Comparison and verdict

Build the expected model from IXIT 28 (with IXIT 15 as physical context) in code, then compare:

1. **TCP open set == `{80}`** and Nmap identifies HTTP with `name="http" method="probed"`
   → PASS contribution. Apply the same rule to TCP rechecks on both transports.
2. **No undeclared confirmed-open TCP port** (explicitly assert no SSH/Telnet/diagnostic) → else
   FAIL finding.
3. **No undeclared confirmed-open UDP port** among scanned ports → else FAIL finding.
4. **Transient/Disabled interfaces inactive**: hotspot DHCP/DNS server ports not confirmed-open; no
   custom-telemetry inbound listener → else FAIL finding (this is the minimization emphasis).
5. **mDNS/5353** recorded and compared to its enabled IXIT entry; confirmed `_http._tcp` responder →
   PASS contribution.
6. **UDP coverage**: the captured SNTP source must be the sole unresolved `closed|filtered` port. Any other
   unresolved UDP port is ERROR. A direct mDNS answer or a conclusive targeted hotspot probe can
   resolve `open|filtered` or `filtered` observations. Record the separate 802.11-management WPS
   scope limitation.
   Compare both sets and counts for indeterminate states, subtracting independently resolved ports
   only when their membership in that specific state is known. Empty explicit port sets with
   nonzero compressed counts remain unresolved.
7. **NTP restoration**: verify the full final configuration equals the saved baseline; an unverified
   or changed final state is ERROR with operator recovery advice.

### Exit codes

- `0` — PASS requires successful LAN and WPS checks on both transports, a single
  `closed|filtered` UDP port matching each captured SNTP source, and verified recovery.
- `1` — FAIL: an undocumented confirmed-open socket, unexpectedly active transient or disabled
  interface, or missing enabled listener was found.
- `2` — ERROR: setup, capture, scan, protocol, or restoration could not be verified.

Missing privilege, incomplete/timed-out scan, uncaptured SNTP source, extra UDP ambiguity, or
unverified NTP restoration must be **ERROR (2)**.

## Shared scanning helper (`lib/netscan.py`)

Provide the same reusable, dependency-injected primitives described in
[`task_5_5_5_2_b.md`](task_5_5_5_2_b.md) (_Shared scanning helper_): `resolve_host`, `check_nmap`,
`run_tcp_connect_scan`, `run_udp_scan`, `probe_mdns`, and a frozen `ScanResult` dataclass parsing
`nmap` **XML**. All external effects (subprocess, DNS, mDNS socket, clock) must be injectable. Keep
the helper free of any single unit's verdict logic; each test's comparison-to-IXIT-28 model and the
disablement assertions live in the test runner. If the sibling task already created the helper,
reuse it unchanged; only add backward-compatible additions if this unit needs them (e.g. a targeted
DHCP/DNS server probe).

## Required shared functional-test architecture

Keep the test runner limited to this unit's expected IXIT model, disablement assertions, findings,
and verdict aggregation:

- [`config.py`](../tests/lib/config.py): use `load_dut_config(Path(".env"))` for strict DUT setup
  and hostname/IP input; do not duplicate `.env`, hostname, MAC, or URL parsing.
- [`evidence.py`](../tests/lib/evidence.py): use `EvidenceLog.create(...)` as the exclusive
  structured log, including exceptions and final timestamps. Do not implement another logger,
  timestamp/naming scheme, XML transcript log, or generic structured-record serializer.
- [`models.py`](../tests/lib/models.py) and [`errors.py`](../tests/lib/errors.py): reuse
  `DutConfig`, `ProgressReporter`, `RunResult`, and shared setup/error classification. Represent
  stable scan, endpoint, probe, finding, coverage, and comparison records with typed immutable
  dataclasses; use mappings only when parsing external nmap XML or other genuine external
  boundaries.
- [`http_api.py`](../tests/lib/http_api.py): it remains the centralized HTTP vocabulary if an HTTP
  method, status, header, or authentication scheme must be represented. Use `GatewayClient` for the
  mandatory authenticated identity/default preflight before scanning, including relevant custom
  telemetry enable flags. Use `netscan` for scan evidence; HTTP success alone is not a scan.
- `netscan.py` in `cra/303645/tests/lib/`: own reusable resolver, subprocess construction/safety,
  nmap version/XML parsing, timeout handling, and mDNS probing. Do not duplicate those generic
  recipes in the case runner; preserve the task-specific full ranges, finite production limits,
  re-confirmation, UDP honesty, and hardware/network preconditions stated here.

Follow the `FunctionalTest_5_6_1_2_c` dependency-injection pattern with an
`execute_test_5_6_1_2_c(...) -> RunResult` entry, shared progress reporting, and `main() -> int`.

## Execution and configuration

### Linux platform requirements

The live runner requires **Linux**, root privileges and an interactive terminal.
Use Ubuntu 22.04 as a reference and follow the
[Python 3.8 environment setup](../tests/README.md#environment-setup).
Native macOS and Windows are unsupported. The runner uses Linux wireless controls
to switch between the setup hotspot and monitor mode, and `SO_BINDTODEVICE` to
route setup requests through the dedicated Wi-Fi adapter.

Install NetworkManager with `nmcli`, `nmap` 7.40 or newer, `tcpdump`, `iw`, `ip`,
`dumpcap`, `tshark`, `stdbuf` (GNU coreutils) and BusyBox with the `udhcpc` applet.
The DHCP event hook uses `/usr/bin/python3` and must run from the temporary directory.
If that filesystem is mounted `noexec`, set `TMPDIR` for the privileged process to a
private, root-owned directory on a filesystem that allows execution. Leave the
interface name `wpsmon0` free for the runner.

After [configuring the equipment and local environment](#equipment-and-local-configuration),
run the following commands from the repository root to start the live test.

```text
cd cra/303645/tests
sudo .venv/bin/python test_5_6_1_2_c.py
```

The entry point takes no arguments. It checks the effective user ID before opening
evidence or accessing hardware. An unprivileged invocation prints the command above and exits
with code 2. Keep `wps_observation.py` beside the runner in portable copies.

### Ubuntu preflight

After loading `.env`, the runner checks the tools available under `sudo`, including
the BusyBox `udhcpc` applet and the DHCP hook interpreter. It lists missing tools
together and prints a single `sudo apt install` command for the corresponding Ubuntu
packages. Review the proposed package changes before installing. A working BusyBox
with `udhcpc` can stay in place. Install Python dependencies in the virtual environment
as your regular user.

Before contacting the gateway, the runner checks Nmap's version and privileges,
NetworkManager, Wi-Fi radio status, the IPv4 route to the DUT and the available
Wi-Fi adapters. It also checks that `wpsmon0` is free. A failed check prints
corrective instructions and exits with code 2. The preflight leaves packages,
connections and system settings unchanged. Correct the reported problem and rerun
the same command. Keep the spare adapter disconnected until the runner takes it over.

A route through another gateway triggers a warning. The route alone cannot establish
whether the DUT can reach the test host. The live NTP capture checks that return path
on each transport.

### Recommended VM setup for macOS and Windows

Use a Linux guest with **bridged Ethernet** and **USB passthrough**. Install the tools,
create the Python environment and run the test inside the guest. WSL2 has not been
validated for this workflow.

1. Bridge the VM's network adapter to the host's wired Ethernet interface. Check
   `ip -4 addr` in the guest for its own IPv4 address on the lab LAN. The runner
   temporarily sets `ntp_server1` to the guest's address. The gateway must be able to
   send UDP/123 requests to that address over both Ethernet and Wi-Fi. Default NAT
   can prevent this even when the guest can reach the gateway's web interface.
2. Pass the spare USB Wi-Fi adapter directly to the guest and install its Linux driver
   and firmware there. Sharing the host's Wi-Fi connection gives the guest no control
   over the radio. Keep the guest's Ethernet connection active throughout the run.
3. In the guest, check that `nmcli device status` shows the adapter as `wifi` and
   `disconnected`, `iw dev` shows `type managed`, and `iw list` includes `monitor` under
   **Supported interface modes** for that radio. The runner creates the monitor
   interface automatically.

### Equipment and local configuration

Use a dedicated initialized Ethernet gateway with its setup hotspot closed. Keep the gateway
and the Linux test host connected to Ethernet for the entire run. Both Ethernet and the
password-protected 2.4 GHz test network must allow the host to reach the DUT and receive its
NTP requests. Use an isolated lab router, a stable channel, and a spare USB adapter that
supports managed and monitor modes. Leave that adapter disconnected and managed by
NetworkManager. Keep other WPS registrars and enrollees out of the test area.

Keep the existing `gw_id`, `gw_mac` and `gw_hostname` in the local `.env`. Use the Ethernet
hostname or IPv4 address at startup. Supply the lab SSID and password as literal values
without quotes. The lab must choose the intended network and provide its credentials.
For example, replace the placeholders in this excerpt.

```dotenv
wifi_ssid=LAB_2G
wifi_password=replace-with-the-lab-password
```

The runner discovers disconnected, monitor-capable stations managed by NetworkManager. It
scans on the selected adapter for visible 2.4 GHz access points advertising the exact lab SSID.
For each selection, one candidate is automatic. With several candidates, enter the number
of the intended adapter or reference access point. The adapter list includes the interface
name and radio identifier. Access points are listed by BSSID, channel, frequency and signal.
The runner logs the selections. Enter `q` to cancel. No candidates, EOF or ambiguity without
an interactive terminal stop setup before the runner takes over the adapter.

The BSSID belongs to the router's 2.4 GHz radio. The gateway's station MAC comes from
`/info.json`. Selecting a reference BSSID only controls the observation. The firmware accepts an
SSID for association, so use a unique lab network and verify the gateway joins the expected
channel. Do not use real production credentials.

**First-time provisioning persists.** The gateway must have an empty station SSID or the
matching lab profile. The runner refuses to replace a different network. If empty, the
firmware saves the requested Wi-Fi credentials on connection. Returning to Ethernet retains
this lab profile. The normal configuration API cannot erase just this profile. The runner
announces this before setup and never performs a factory reset. For exact preservation from
the very first run, use a gateway with the lab profile already saved and Ethernet selected.
The runner reuses that profile without sending a replacement password. Record any first-time
provisioning in the bench record. Dispose of lab credentials separately after testing.

### Operator sequence and recovery

Run in an interactive terminal. At each **PRESS CONFIGURE ON THE GATEWAY NOW** prompt,
briefly press and release **CONFIGURE** on the gateway, then press **Enter** on the
keyboard. If the setup hotspot is already open, press only **Enter**. The runner waits
without a timeout and starts the hotspot search timer only after confirmation. This
also applies if recovery prompts you to reopen setup. Ctrl+C cancels the run. Closing
the input stream stops the run without confirming the prompt.

1. Start the Python runner once and select equipment if prompted. **Do not activate WPS
   on the router during this test.** The runner checks reference beacons. If WPS pairing is
   already active on the router, the runner waits for it to expire before prompting you.
2. Confirm the first **CONFIGURE** prompt to collect the DUT control. The
   runner uses a fresh passive scan to find the setup SSID on its current channel before
   each connection, then verifies the association and obtains a DHCP lease.
   It installs only a host route to `10.10.0.1`, binds setup HTTP to the dedicated adapter,
   verifies device ID, MAC and firmware, and compares the public configuration. CONFIGURE
   opens setup. The runner sends `POST /connect_wps` to start the gateway's enrollee,
   refreshes the setup timer and switches the adapter to monitor mode. It collects DUT
   probe requests (request type 1, password ID 4) and reference beacons on the selected
   channel. These probes show the monitor can detect the DUT's WPS discovery traffic.
   Pairing with the router could change the saved credentials.
   After the capture, the runner rejoins the hotspot, checks the gateway identity,
   cancels WPS and verifies Ethernet recovery.
3. Leave the gateway alone during the initialized Ethernet checks. After those checks,
   confirm the Wi-Fi prompt. The runner uses the matching saved profile or
   sends an encrypted station request. It finds the same setup BSSID again, including after
   a channel change, and checks the station SSID, connection result and assigned IP.
   It verifies the initialized Wi-Fi endpoint with a new authenticated session and repeats
   the checks, including a fresh NTP capture and WPS observation.
4. Confirm the final **CONFIGURE** prompt to restore Ethernet. The runner cancels
   the station connection, restores the original Ethernet parameters and verifies the
   authenticated endpoint. During recovery, reopen the hotspot only if prompted and closed.
   The setup hotspot may start on channel 1 or a previously saved channel. Never hold
   **CONFIGURE** down. Ctrl+C requests cancellation and recovery. Wait for cleanup to finish.

Before requesting DHCP, the runner requires one `iw link` report matching the setup BSSID,
SSID and frequency. If the station is disconnected or the report is incomplete, it checks
up to five times, half a second apart. A conflicting identifier or explicit connection
failure ends that attempt immediately. The log records the reason without listing other
network names.

When reconnecting for Ethernet recovery, the runner first checks the last known setup
channel with a five-second scan event timeout. After the first failed join, it rechecks the
channel where it just saw the hotspot once. It searches all available 2.4 GHz channels
if needed. A miss on one channel cannot establish that the hotspot is closed. The runner
keeps the original setup BSSID and verifies the gateway identity again before sending
recovery requests.

The [configuration read](../../../main/http_server_cb_on_get.c#L63) restarts a
[60-second timer](../../../main/ruuvi_gateway.h#L48). Immediately after starting WPS
the runner sends one extra `GET /ruuvi.json` over the verified setup connection.
It checks any successful response against the Ethernet baseline. The connect and read
timeouts are each two seconds. A connection error produces a warning and the runner
proceeds with the time left from the earlier configuration read. A rejected request,
invalid reply or changed configuration stops the control and triggers recovery.

The single adapter leaves the hotspot to capture on the reference channel. It cannot
send periodic HTTP requests while it is in monitor mode. After reconnecting, the runner
verifies identity, cancels WPS and reads the configuration again. The gateway can
[close the setup hotspot](../../../main/main_loop.c#L400) just after assigning a DHCP
lease. If all three attempts to read `/info.json` fail with connection errors during
Ethernet recovery, the runner drops that lease and searches all supported 2.4 GHz
channels again. If the hotspot is still visible it reconnects automatically, obtains
a fresh lease and checks the identity again. Two consecutive full scans with the
reference AP visible and the setup hotspot absent end this extra search early.

If the automatic recovery search fails, the runner offers one more search after **Enter**.
Two consecutive full scans with the router visible and the hotspot absent lead to the
usual **CONFIGURE** prompt. If the result is inconclusive, the runner displays
**RETRY ETHERNET RECOVERY**. Press **CONFIGURE** only if you know the hotspot has
closed. If it is open or you are unsure, press only **Enter**. This retry does not
restart WPS or replay any writes. A failed final attempt or a mismatched identity
leaves recovery unverified. Ethernet link restoration alone cannot confirm WPS
cancellation or a match with the authenticated configuration baseline.

Before the first **CONFIGURE** prompt and after each setup session, the runner checks for two
consecutive passive scans with the reference AP on its selected channel and the setup
hotspot absent. It scans all enabled 2.4 GHz channels listed by the adapter, including
passive-only channels. If the list is unavailable or omits the selected channel, the
runner uses the adapter's default passive scan.

The runner starts `iw event -t` automatically before each passive scan. It brings up the
adapter, requests a fresh scan with `iw dev <adapter> scan trigger … flush passive` and
waits for a matching scan start and finish on that adapter. The event timeout is 18 seconds
for a full scan and five seconds for a single channel. A missing, aborted or ambiguous
sequence invalidates the attempt. Only a confirmed scan allows `iw dev <adapter> scan dump`.
If reading the results takes more than three seconds, the runner retries the read once.
Both reads belong to one scan and can count only once toward hotspot closure.

Press **CONFIGURE** only when prompted. The console and log show whether the
setup hotspot is still visible, the reference AP is missing or on another channel, or a
scan failed. Each interruption resets the count. After a timeout bringing up the link,
triggering a scan or waiting for events, the runner brings the dedicated Wi-Fi interface
down and back up between scans for the rest of the run. Keep Ethernet connected.
The runner still requires two fresh successful scans.
Four consecutive scan errors stop the check. The runner starts no further attempts after
55 seconds, though a scan already in progress can finish later.
If the runner stops before attempting a connection, Ethernet recovery reads `NOT RUN`.
Check Ethernet, wait for the setup hotspot to close and confirm the router is on a stable
2.4 GHz channel before restarting.

Network writes are restricted to the identity-checked setup hotspot. Each transition checks
`/status.json` for integer `urc=0`, the expected SSID (null for Ethernet) and a usable
IPv4 address. After checking the complete expected configuration, the runner finishes each
setup session with `POST /ruuvi.json` and body `{}`. With remote configuration disabled,
the [firmware handler](../../../main/http_server_cb_on_post.c#L76) starts the
[five-second timer](../../../main/ruuvi_gateway.h#L49). Another configuration or status
read can extend that timer, so the runner leaves the hotspot and performs the passive
closure check before checking the full public configuration again over authenticated LAN. An empty object
still runs the configuration parser. A successful POST alone cannot establish recovery.

The initial and recovered public
configurations must match exactly after WPS. After station testing, only the requested
first-time lab SSID may be newly present. Both NTP restorations require exact equality to
their respective transport baselines. Any unexpected difference or unverified recovery
prevents PASS. If recovery fails, use the verified gateway's configurator to cancel WPS,
select Ethernet and compare the settings against the recorded baseline. The runner removes
its monitor and lease and returns the adapter to NetworkManager with its prior autoconnect
setting, including after a failed test.

### WPS observation

Every run collects a fresh DUT positive control for its two initialized observations.
The private `logs/wps-control-…` directory contains identity and configuration snapshots,
`wps-active.pcapng` and `wps.json`. Keep these evidence files together. Older runs cannot
supply the control for a new run.

To leave time for reconnection, the runner first captures six seconds and gives TShark
up to three seconds to check for both a valid DUT enrollee probe and a reference beacon.
It starts recovery immediately if both are present. If either is missing or the early
check times out, the runner appends a second 12-second PCAPNG section to the same file.
An ambiguous sample stops the control. After recovery the runner validates the complete
artifact, including both sections when present. Only positive detection uses this early
finish. No setup timer refresh runs during the initialized observations.

Each initialized observation begins after the TCP scan and before changing NTP. A separate
timing check allows at least 65 seconds since the latest authenticated LAN configuration
read, which can re-enter configuration mode even with the hotspot closed. Time spent
scanning counts toward this interval. Each observation lasts 120 seconds. The capture filter retains
only DUT probe requests and reference beacons. Keep all initialized PCAPNG files, the control
and the evidence log together. Each attempt has its own file. The log records the attempt number,
identities, channel, timing, hash, frame counts, longest reference gap and its start time relative
to the capture, and reported drops.

If the only problems are reported packet drops, missing reference beacons or a reference gap
over three seconds, the runner reports the measurements and repeats the full 120-second
observation once on the same channel and transport. No CONFIGURE press or router action is
needed. The runner checks the monitor before and after each negative observation. A single
window must meet all the PASS criteria on its own. Two incomplete windows yield ERROR.
Any confirmed DUT enrollee probe ends the check with FAIL, even if that capture also has gaps.
Ambiguous frames, missing drop statistics, invalid timing and tool failures stop the observation
without a retry.

- **WPS PASS** requires zero DUT enrollee probes, a valid control, zero reported drops and
  reference coverage with no gaps over three seconds, including both interval boundaries.
  This result covers only the observed channel, states and intervals.
- **WPS FAIL** indicates a DUT push-button enrollee probe during an initialized observation.
- **WPS ERROR** indicates insufficient evidence, including invalid control, monitor or capture
  failures, missing metadata, ambiguous probes or reference gaps. An observation error does
  not bypass the LAN acquisition or NTP restoration for that transport.
- The log records separate Ethernet and Wi-Fi LAN and WPS results. A missing required check
  prevents overall PASS. Errors take precedence over failures and preserve earlier findings.
- If Ethernet LAN ends in ERROR, the runner skips the Wi-Fi transition. The Ethernet
  WPS result stands on its own. The combined WPS verdict is ERROR because the required
  Wi-Fi observation is missing.
- If a completed scan leaves coverage uncertain, the console reports the filtered TCP count
  or the unresolved UDP counts after rechecks and whether the captured SNTP source appears in the
  `closed|filtered` list. These results indicate incomplete evidence. Only a confirmed
  open port can establish an undocumented listener.

## Evidence log

After the root check, every invocation creates the exclusive structured evidence log
`logs/test_5_6_1_2_c_<UTC-date-time>.log` via `EvidenceLog`, including: test case/unit and UTC
start/end/duration; DUT config; resolved IP and method; `nmap` path/version/privilege; exact command
lines; raw XML; parsed open/closed/filtered sets; `tcpdump` command/output, captured SNTP source
port, UDP coverage comparison, NTP change/read-back and final restoration verification; mDNS and
transient-interface probe request/responses; the computed expected model from IXIT 28/15;
per-finding comparison including the disablement checks; re-confirmation probes; per-check and
overall verdicts; and exception types/tracebacks. Keep terminal output concise and secret-free.

As required by the shared [evidence contract](../tests/lib/README.md#evidence), local HTTP evidence
records complete requests/responses before interpretation, and the baseline record retains the full
authenticated configuration for preservation/recovery auditing. These local artifacts can contain
credentials, cookies, authentication material and credential-bearing URLs, including when preflight
rejects a non-default configuration. Keep generated logs local and out of commits; handle them as
DUT credentials. The prohibition on dumping protocol bodies/secrets applies to terminal explanations;
it does not redact the complete local protocol evidence. Do not share these logs as public reports.

A completed run emits 28 numbered steps. Four setup steps cover configuration, identity,
discovery and the positive control. Each transport has ten acquisition steps and NTP
restoration. The other two steps cover switching to Wi-Fi and restoring Ethernet. Setup
failures can stop before all steps. Each emitted numbered line is mirrored in evidence.

## DUT preconditions

- Dedicated test gateway in the **initialized state** (SoftAP/provisioning hotspot inactive),
  reachable over Ethernet initially and over Wi-Fi STA on the same LAN during the second pass.
- Custom HTTP/MQTT telemetry left at defaults (disabled) so the disablement checks reflect the
  documented baseline; no firmware update / remote-config in progress; no heavy competing load.
- Test host has `nmap` >= 7.40 runnable with `root`/`CAP_NET_RAW`, `tcpdump`, and can resolve the
  DUT `.local` hostname (or `.env` supplies an IP literal).

Each LAN pass temporarily changes only `ntp_server1`. Verify the full transport baseline
afterward. The setup and recovery phases manage WPS, the lab station profile and Ethernet as
described above.

## Required procedure

1. Create the evidence log; record test id/unit and UTC start.
2. Load/validate `.env`.
3. Run the [Ubuntu preflight](#ubuntu-preflight), including resolution of `gw_hostname` to a
   LAN IPv4 address. Stop with ERROR if a required check fails.
4. Authenticate and validate DUT identity and relevant factory-default fields, including
   disabled custom telemetry, before scans.
5. Collect and verify a fresh positive control. Perform steps 5–10 on each verified initialized
   transport. Run the full TCP connect scan, re-confirm any unexpected open port, check for
   SSH/Telnet/diagnostic listeners and perform the passive WPS observation.
6. Start `tcpdump`, set `ntp_server1` to the test host IPv4 address, verify the single-field change,
   and capture the gateway's outbound NTP source port.
7. Run the privileged UDP scan of the source-declared range with a finite budget. Parse the
   XML and check that the captured source port is `closed|filtered`.
8. Deterministic mDNS probe (UDP 5353) and transient hotspot-server disablement probes; record
   results.
9. Compare the results with IXIT 28 and IXIT 15, including transient interface disablement.
   Apply the [bounded rechecks](#retries-and-stability) within each protocol's comparison.
   Require the captured source port to be the only unresolved UDP port.
10. Restore the original `ntp_server1` even after failed capture or scan; verify the full final
    configuration. After both passes restore Ethernet, aggregate results and print the overall verdict.

## Host-side implementation tests

Check missing Ubuntu packages, the DHCP applet, Nmap version, NetworkManager and
radio state, adapter eligibility and Ethernet route guidance with offline fixtures.
Verify that a failed host preflight leaves LAN and WPS untested and makes no DUT requests.

Exercise automatic and interactive selection, cancellation, fresh controls, verified hotspot
closure after an empty configuration POST, association across a channel change,
encrypted first-time provisioning, stale identity, lost replies and recovery using offline
radio and HTTP fixtures. Confirm the normal entry point checks both verified addresses.
Check independent WPS capture windows, retained artifacts, boundary gaps, persistent loss,
invalid timing and immediate failure for a confirmed enrollee probe on either attempt.

Include authenticated preflight through the real client and shared fake gateway, with identity,
non-default fields, and Basic/Digest setup-error cases; assert no scan starts after failed
preflight.

Follow `test_test_5_1_1_2_b.py` conventions: `unittest`, injected fake subprocess runner returning
canned `nmap` XML, fake resolver, fake mDNS/transient-probe sockets, temporary directories, injected
clock. No real `nmap`/DNS/mDNS calls. Cover at least:

- production constants (port ranges, `--host-timeout`, `--max-retries`, min `nmap` version);
- per-phase progress and ETA on both transports, including delayed estimates and log mirroring;
- Ethernet and Wi-Fi TCP rechecks, Wi-Fi UDP rechecks, batch membership, shrinking second rounds,
  transport-specific pacing, unlisted and excessive ambiguity,
  persistent loss, newly confirmed listeners and recovery after a recheck timeout;
- clean PASS: TCP open == `{80}` HTTP, direct mDNS answer on 5353, no undeclared confirmed-open UDP,
  and transient/disabled interfaces inactive → PASS/exit 0;
- an SSH/Telnet/other extra open TCP port → FAIL/exit 1 with re-confirmation exercised;
- a confirmed-open undeclared UDP port → FAIL/exit 1;
- an active hotspot DHCP/DNS server port in the initialized state → FAIL/exit 1 (disablement
  violation);
- an mDNS responder confirmed on 5353 (declared) → PASS contribution;
- mDNS absent with 5353/udp explicitly closed → FAIL/exit 1; indeterminate or contradictory evidence
  without a direct answer → ERROR/exit 2;
- closed TCP/80 or a probe identifying a different service → FAIL/exit 1;
- an HTTP port-table guess or missing service method, including on a Wi-Fi recheck → ERROR/exit 2;
- missing/old `nmap`, missing UDP privilege → ERROR/exit 2;
- unresolvable hostname → ERROR/exit 2;
- UDP host-timeout/incomplete → ERROR/exit 2 (not PASS);
- captured SNTP port as sole `closed|filtered` UDP port → PASS contribution; a different or extra
  indeterminate port → ERROR/exit 2;
- fully enumerated full-range XML with `-d3` reaches the exact SNTP-only comparison; a compressed
  full-range `open|filtered` result from an unsupported build fails closed and still restores NTP;
- mixed compressed-state counts cannot hide unresolved `open|filtered` ports, including when direct
  probes resolve known hotspot ports; subtract a resolved port only from its known original state;
- lost NTP-change response, capture failure, scan failure, restoration failure, and full final
  configuration mismatch all exercise restoration and ERROR/exit 2;
- runner handling of independently authored parsed scan results; direct XML parsing and reusable
  subprocess/resolver/mDNS contracts belong only in `test_lib.py`;
- evidence-log naming/content and terminal progress match the shared pattern;
- PASS/FAIL/ERROR exit-code aggregation.

## References

- Source: [`Self_Assessment_Test_Group_5_6-1.md`](../Self_Assessment_Test_Group_5_6-1.md) — test
  case 5.6-1-2 (lines 57-79), Unit c row (line 72), summary line 89.
- [`IXIT 28-LogIntf`](../ixit_28-LogIntf.md) — `LogIntf-HTTP-Server`, `LogIntf-mDNS-Responder`,
  custom telemetry, UDP clients/servers, WPS, and the summary matrix.
- [`IXIT 15-PhyIntf`](../ixit_15-PhyIntf.md) — physical-interface context (Ethernet, Wi-Fi, disabled
  radios).
- Firmware: [`docs/http_api.md`](../../../docs/http_api.md);
  [`main/main_loop.c` `start_mdns()`](../../../main/main_loop.c#L485) (mDNS responder on UDP 5353).
- The [automation assessment for 5.6-1-2 c][unit-c-automation] classifies the unit as **HYBRID**.
- Contract & patterns: [`task_5_5_5_2_b.md`](task_5_5_5_2_b.md) (shared helper),
  [`task_5_1_5_2_b.md`][brute-force-task], [`task_5_1_1_2_b.md`][password-task],
  [`cra/303645/tests/lib`](../tests/lib/README.md).

[unit-c-automation]: https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/1076365dbbbe775a1e3b4315eaa98c006611fcb7/cra/303645/Functional_Test_Automation_Assessment.md#L457
[brute-force-task]: https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/20ce697172eaac80f0457b42d2b381cde6a8de60/cra/303645/tasks/task_5_1_5_2_b.md
[password-task]: https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/75125cdec60fb5106a625a50a7eaab5a0e15e167/cra/303645/tasks/task_5_1_1_2_b.md

## Runner naming

Use `FunctionalTest_5_6_1_2_c` and `execute_test_5_6_1_2_c`; retain `main() -> int` as the
zero-argument executable entry point.

## Required implementation validation

Run Ruff from the repository root before changes and again before handoff, including guidance-only
changes; fix findings and report the initial count and final result:

```bash
cra/303645/tests/.venv/bin/ruff check cra/303645/tests
```

This discovers `tests/pyproject.toml` under the CRA project. For explicit selection from the
repository root use `(cd cra/303645/tests && .venv/bin/ruff check --config pyproject.toml .)`. Do
not run `ruff format`, apply unsafe fixes blindly, or weaken rules. Review explicit annotations
separately; Ruff does not enforce all local-variable annotations.

For implementation changes, use the actual Python 3.8 interpreter and run all offline runner tests:

```bash
cd cra/303645/tests
.venv/bin/python --version
.venv/bin/python -m unittest discover --verbose --start-directory . --pattern "test_test_*.py"
```

Confirm nonzero discovery and report counts. Never run live scripts or broad `test_*.py` discovery
as ordinary validation. When changing shared code or `test_lib.py`, also run from that directory:

```bash
.venv/bin/python -m coverage erase
.venv/bin/python -m coverage run --branch --source=lib -m unittest test_lib.py
.venv/bin/python -m coverage report --show-missing --fail-under=95
```

Coverage must come from `test_lib.py` alone. Inspect each existing file before editing and each
changed file after its final edit with MCP `get_file_problems`, repository-relative `filePath`, and
`errorsOnly: false`; for shared changes also inspect affected callers and their tests. Resolve
actionable findings and recheck; report unavailable or timed-out inspections as unverified. Finish
with `git diff --check` and a clean whole-subtree Ruff run. Guidance-only changes require Ruff, IDE
inspection, and path/command checks, not rerunning unchanged Python suites. Keep local `.env`, logs,
backups, manifests, and coverage output out of commits.

### Reporting failures and indeterminate HTTP observations

A filtered TCP/80 or an open port without a probe-confirmed service is **ERROR** for
the documented HTTP listener. A port-table guess can label TCP/80 as HTTP solely
because of its port number. A confirmed closed port or a probe identifying a
non-HTTP service is **FAIL**.

A failed progress callback or evidence write aborts ordinary acquisition and makes the overall
result ERROR. Mandatory NTP restoration still authenticates, sends the scoped restoration POST,
and compares the complete authenticated configuration against the saved baseline. During recovery
only, reporting is best effort so persistent transcript failures cannot prevent HTTP transmission.
Authentication, transport, and final-state errors remain recovery errors; successful restoration
does not erase the earlier reporting ERROR or any demonstrated per-check FAIL.
