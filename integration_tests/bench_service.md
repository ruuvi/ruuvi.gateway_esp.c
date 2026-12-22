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
/usr/bin/python3 -E -S -B -m unittest test_bench_service_installer \
    test_configure_radio_service test_configure_assessment
```

These checks validate Bash syntax, module imports and the systemd unit definitions.
The offline tests run the installer in a temporary directory and exercise the
service with local socket pairs, simulated radios and stub commands. They require
no Gateway, private settings or installed service.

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
