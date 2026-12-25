# Ruuvi Gateway bench service

The bench service handles privileged network operations on a dedicated Linux host.
Operators run the test clients as ordinary users. The administrator chooses which
Gateway and optional USB Wi-Fi adapter the service can use.

## What to install

Keep the [installer](ruuvi-bench-service), [socket](ruuvi-bench.socket),
[service unit](ruuvi-bench@.service) and all four Python modules together in
`integration_tests/`. The installer copies the modules to
`/usr/local/lib/ruuvi-bench/` for every installation mode.

| Module | Purpose |
| --- | --- |
| [configure_radio_service.py](configure_radio_service.py) | Start each service session, enforce the installed policy and handle DHCP capture. |
| [configure_radio.py](configure_radio.py) | Check, reserve and restore the USB Wi-Fi adapter. |
| [configure_assessment.py](configure_assessment.py) | Handle the predefined LAN and wireless measurements. |
| [configure_evidence.py](configure_evidence.py) | Validate settings and messages for the installer and service. |

The service uses the Python standard library. Test clients and their Python
environments are separate.

## Check the files without installing

From `integration_tests/`, run the following commands as an ordinary user.

```bash
bash -n ./ruuvi-bench-service
/usr/bin/python3 -E -S -B -c 'import configure_radio_service'
systemd-analyze --man=no --generators=no verify ./ruuvi-bench.socket ./ruuvi-bench@.service
/usr/bin/python3 -E -S -B -m unittest --verbose \
    test_bench_service_installer test_configure_radio_service \
    test_configure_assessment test_validate_bench_service
```

These checks validate Bash syntax, module imports and the systemd unit definitions.
The offline tests run the installer in a temporary directory and exercise the
service with local socket pairs, simulated radios and stub commands. They require
no Gateway, private settings or installed service.

The **Offline bench service tests** job in the
[CRA Python tests workflow](../.github/workflows/cra-python-tests.yml) runs these
commands with system Python on Ubuntu 22.04. Both jobs run on manual dispatch
and on matching pull requests and pushes to `master`. The workflow watches the
installer, units, service modules, validator and four offline test suites as well
as the CRA test inputs. It never runs the validator's `--check` or `--live` modes.
Use [bench validation](#validate-a-full-installation-on-the-bench) to check
the installed service and physical adapter.

To exercise the CRA Python client itself, follow
[Validate the CRA bench client](../cra/303645/tests/README.md#validate-the-cra-bench-client).
That validator uses the CRA virtual environment and checks reservation cleanup before
takeover, cancellation, an interface-bound hotspot visit and LAN recovery. Its
[pre-take case](../cra/303645/tests/README.md#pre-take-checks) uses the installed service
and the station checks below, with no CONFIGURE press. The CRA job runs its offline unit
tests separately.

## Install or update

Use a dedicated Linux host with systemd, Bash and system Python 3.8 or newer.
On Ubuntu, check for `iproute2`, `util-linux`, `coreutils`, `libc-bin` and `passwd`.
The tools needed during a session depend on the operations you use.

- DHCP capture requires `tcpdump`. LAN assessments also require Nmap 7.40 or newer.
- Radio access requires `iw`, NetworkManager, BusyBox with `udhcpc` and executable
  temporary storage. Use a spare, disconnected 2.4 GHz USB Wi-Fi adapter managed
  by NetworkManager. Wireless monitoring also requires monitor support and `dumpcap`.

From `integration_tests/`, prepare the private file `.test_results/secrets.json`
as the operator. If needed, start with [secrets_example.json](secrets_example.json).
Set `gw_mac` to the Gateway's nRF52 MAC address. For LAN access, set `gw_hostname`
to a hostname or IPv4 address that identifies one directly connected Gateway.

Review the checkout before running the installer with `sudo` from the operator's
login. Finish active sessions first. Choose **one** command for an installation
or update.

| Command | Enabled operations |
| --- | --- |
| `sudo ./ruuvi-bench-service install` | Radio, LAN and DHCP. Omitting `gw_hostname` selects radio access only. |
| `sudo ./ruuvi-bench-service install --lan-only` | LAN checks and DHCP capture. |
| `sudo ./ruuvi-bench-service install --dhcp-only` | DHCP capture only. |

For radio access, the installer checks the saved `wifi_adapter` or prompts
the operator to choose one. It saves the selection in the operator's settings.
Both restricted modes require `gw_mac` and `gw_hostname` and skip adapter selection.
The installer reads settings as the operator and writes the selected policy to
`/etc/ruuvi-bench.conf` without copying passwords.

## Socket activation and access

The socket listens on `/run/ruuvi-bench.sock` with owner `root:ruuvi-bench` and
mode `0660`. Reserve group membership for trusted operators. Every member can use
all operations enabled by the installed policy.

Each accepted connection starts a separate service instance. The socket allows
up to four simultaneous connections. Each instance runs isolated system Python
as root with limited Linux capabilities, a private temporary directory and no
access to home directories. The unit limits each session to 65 minutes and sends
diagnostics to the journal.

If the installer added you to `ruuvi-bench`, sign out and back in. From
`integration_tests/`, check access as your normal user.

```bash
id -nG
systemctl is-active ruuvi-bench.socket
/usr/bin/python3 -B configure_radio_service.py --check
```

For a policy that enables DHCP, also run
`/usr/bin/python3 -B configure_radio_service.py --check-dhcp`. This checks
`tcpdump` with synthetic input. Neither check reserves the radio or contacts
the Gateway.

## Validate a full installation on the bench

Use [validate_bench_service.py](validate_bench_service.py) from the same checkout
that supplied the installed files. It uses system Python and runs as the operator.
It requires the full policy with radio and LAN access. For restricted installations
use the applicable [access checks](#socket-activation-and-access) above.

1. Leave the configured Gateway running on its usual uplink with the hotspot off.
   Use a separate LAN interface with a direct IPv4 route to the Gateway. Confirm
   that forwarding works before starting. Allow for a brief interruption.
2. Connect the dedicated USB Wi-Fi adapter. It must be disconnected, managed by
   NetworkManager and support monitor mode. Keep other bench clients closed.
   Leave `wpsmon0` unused and `10.10.0.0/24` free of existing routes.
3. Check `.test_results/secrets.json` in this checkout. Supply `gw_hostname`,
   `gw_mac`, `gw_id`, `ruuvi_tag`, `wifi_adapter` and `wifi_ssid`. The last two
   fields may need adding to the example. Use a lab SSID with exactly one visible
   2.4 GHz access point. The validator needs no passwords or UART.
4. From `integration_tests/` run the preflight. It compares the installed modules
   and units, checks socket activation and the systemd worker, tests synthetic
   DHCP input, negotiates the assessment protocol and reads the idle host state.
   It neither reserves the radio nor contacts the Gateway.

```bash
/usr/bin/python3 -E -S -B validate_bench_service.py --check
```

Run the full sequence in an interactive terminal. Have an administrator available
for the last case. To repeat one case, append `--case` and its name.

```bash
/usr/bin/python3 -E -S -B validate_bench_service.py --live
/usr/bin/python3 -E -S -B validate_bench_service.py --live --case disconnect
```

| Case | What to expect |
| --- | --- |
| `hotspot` | At the prompt, press CONFIGURE once for about one second, release it and press Enter. The client joins the setup hotspot, obtains a scoped DHCP lease, verifies both Gateway IDs and the wizard page, and disconnects. After 65 seconds of quiet it checks two scans for expiry and compares LAN access with the initial result. |
| `cancel` | The client sends itself SIGINT after takeover and the initial scan. It requests a clean close. Leave CONFIGURE alone. |
| `monitor` | The client verifies `wpsmon0` on the reserved radio and lab AP channel, then requests an acknowledged close. |
| `disconnect` | The client drops the socket while the monitor is active. The service must clean up on EOF. |
| `stop` | Open a second terminal with sudo access. Press Enter in the validator terminal when ready, then run the newly printed command in the second terminal. |

The readiness prompt has no timeout. Press Ctrl+C to cancel before the validator
opens the stop session or reserves the adapter. After Enter it rechecks the host,
creates the monitor and verifies the worker PID against the active systemd
instance. **The two-minute window starts when the command appears.** Use only
the command printed for that session. If you miss the window, wait for cleanup
and retry just this case.

```bash
/usr/bin/python3 -E -S -B validate_bench_service.py --live --case stop
```

If the operator already has permission to stop that instance without authentication,
append `--systemctl-stop` to skip the prompt and automate the stop. The script
never runs `sudo` or stops the listener.

### Private results

Each operator run of `--check` or `--live` prints its new directory under
`.test_results/bench-service/<UTC timestamp>/`. The directory is private
(mode `0700`) and each file is owner-only (mode `0600`).

| File | Contents |
| --- | --- |
| `validation.log` | Timestamped progress, built-in HTTP checks, restoration and the final verdict. |
| `report.json` | Overall outcome, exit code, case durations, HTTP metadata, restoration results and failure reasons, including on Ctrl+C. |
| `uart.log` | Raw serial bytes, only when you request UART capture. Treat this file as sensitive. |

The built-in client accepts plain and gzip-compressed responses. It limits both
the received body and the decoded body to 1 MiB each. For the wizard check,
look for `HTTP  GET /` in the log. A non-200 status, invalid gzip and missing
wizard text after decoding indicate different failures. The JSON `http` entries
give the path, status, encoding and byte counts. A null `decoded_bytes` means
decoding failed or the client skipped the response body.

The diagnostic log and JSON omit HTTP bodies, cookies, credentials and serial
content. Review the files before sharing them. A passing cleanup check confirms
host restoration even if the case itself failed. After a failure, allow the
hotspot to expire before repeating just that case.

```bash
/usr/bin/python3 -E -S -B validate_bench_service.py --live --case hotspot
```

### Optional UART capture

Leave UART disabled for normal validation. To record serial output, connect the
Gateway USB cable, close other serial readers and confirm the operator has
access to the correct device. Replace `/dev/ttyUSB0` with the Gateway's port.

```bash
/usr/bin/python3 -E -S -B validate_bench_service.py --live --case hotspot --uart /dev/ttyUSB0
```

Alternatively set the top-level `uart_port` in `.test_results/secrets.json`
and pass `--uart` without a device. An explicit port overrides that setting.
The validator never guesses a device. Only `--live` accepts `--uart`.

The validator opens the port once at 115200 baud, 8N1, and reads through host
cleanup. It uses the Linux standard library, takes an advisory lock and releases
DTR and RTS together to reduce the risk of resetting the ESP32. It sends no
serial commands. A USB driver can still change control lines on open. Keep
CONFIGURE released during the two-second startup check. If the validator detects
a restart or configuration erase, verify Gateway recovery before retrying.

A requested capture must receive data. A disconnect, an empty capture or
exceeding the 64 MiB capture limit fails the run. The separate `uart.log` is
unredacted and can contain credentials or device identifiers. Keep it private.

### Optional DOC-008 browser checks

To include Chrome, portal DNS and redirect checks, point `--guide-dir` at the
`integration_tests/` directory of a **trusted** checkout that contains
`configure_hotspot.py`, its configured `.venv` and the guide's browser dependencies.
The validator executes code from that directory as your user. Both checkouts
must select the same Gateway, adapter, host and SSID.

```bash
guide_dir="$HOME/dev/ruuvi.gateway_esp.c/integration_tests"
/usr/bin/python3 -E -S -B validate_bench_service.py --check --guide-dir "$guide_dir"
/usr/bin/python3 -E -S -B validate_bench_service.py --live --guide-dir "$guide_dir"
```

With this option, `--check` adds a blank browser launch. In a live run the
`hotspot` case uses the guide's `--live --uplink current --no-uart` mode.
It assumes the default Gateway LAN access mode and writes its private report
to `.test_results/DOC-008/` in the guide checkout. Follow its button prompt once.
The validator records the guide verdict in its own report. See the guide
report for browser and portal details. If you select `--uart`, only the
validator opens the serial port. The other cases still run directly against
the installed service.

### Evaluate the result

After each session, including failed sessions, the validator allows up to 60
seconds for restoration. It checks the same managed station and interface index,
link and autoconnect settings, absence of setup addresses and routes, unchanged
IPv4 default routes and removal of `wpsmon0`. Each successful case must also
allow a fresh connection to the socket. A failure stops the sequence.
Exit codes are `0` for all selected checks passed, `1` for failure and `2` for
operator cancellation or invalid arguments.

Verify that normal forwarding resumes. Review the journal for service errors,
sandbox denials and cleanup failures. Keep network identifiers and logs private.

```bash
sudo journalctl -b --since '15 minutes ago' -u ruuvi-bench.socket -u 'ruuvi-bench@*.service' --no-pager
nmcli device status
iw dev
ip -4 address
ip -4 route
```

If a case fails, close any wizard, allow natural hotspot expiry and have the
administrator verify host networking before retrying. Avoid deleting a monitor
by name or changing adapter settings without checking ownership and the original
state. The built-in hotspot case uses read-only HTTP requests. Only the optional
guide exercises the browser and portal DNS. Neither path requests a Gateway
reset, changes the saved profile or captures boot DHCP traffic.

## Uninstall

Finish active sessions and run `sudo ./ruuvi-bench-service uninstall` from
the same checkout and operator login. Keep the installation record in
`/var/lib/ruuvi-bench-install/` until removal completes. The installer uses
that record to restore the previous files and socket state and undo its group
changes. Sign out and back in after a group membership change.

The installer checks the numeric group ID before undoing membership changes. If
the group was replaced, review its membership before retrying. If an older
installation has no recorded group ID, have an administrator verify the group
and remove the operator's membership if appropriate, then rerun uninstall.
