# Test group 5.6-1: Unused Network and Logical Interfaces Are Disabled

Provision 5.6-1 — Status: **M F (p)**. Related IXIT: `IXIT 15-PhyIntf`, `IXIT 28-LogIntf`.

**Evidence status**: All 12 checks in the 2026-12-11 Unit C run passed on the tested IPv4
Ethernet LAN. WPS inactivity remains unverified because the scan could not observe 802.11
management frames. The prior physical-interface results are carried forward.

---

## Test case 5.6-1-1 (conceptual)

**Purpose**: To conceptually assess whether every enabled physical network interface (
`IXIT 15-PhyIntf`) (`a`) and every network-accessible logical interface (`IXIT 28-LogIntf`) (`b`)
has a valid operational justification for being enabled.

---

### Test Units Conceptual Assessment Matrix

#### Test Unit A: Assessment of Physical Network Interfaces (`IXIT 15-PhyIntf`)

* **Requirement**: For each physical interface marked as "Enabled" in `IXIT 15-PhyIntf`, assess
  whether the declared "Description" provides a valid justification for its enabled status.

| Physical Interface ID (`IXIT 15-PhyIntf`) | Type                    | Declared Status         | Purpose & Functional Justification                                                                                                                                | Unit Verdict |
|:------------------------------------------|:------------------------|:------------------------|:------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **`PhyIntf-Ethernet`**                    | Network / Physical Jack | **Enabled**             | **Valid Justification.** Primary physical backhaul required for streaming BLE telemetry to cloud servers and local configuration.                                 |   **PASS**   |
| **`PhyIntf-WiFi`**                        | Network / Air Interface | **Enabled** (On-Demand) | **Valid Justification.** Secondary wireless backhaul and transient setup wizard access point.                                                                     |   **PASS**   |
| **`PhyIntf-BLE-nRF52`**                   | Network / Air Interface | **Enabled**             | **Valid Justification.** Essential for scanning and ingesting BLE broadcast advertisements from environmental sensors. Enforces Rx-Only connectionless operation. |   **PASS**   |
| **`PhyIntf-BLE-ESP32`**                   | Air Interface           | **Disabled**            | **Minimized Attack Surface.** Bluetooth macro inside ESP32 SoC is completely disabled in software and compiled out.                                               |   **PASS**   |
| **`PhyIntf-SWD-nRF52`**                   | Internal PCB Pads       | **Disabled** (Runtime)  | **Minimized Attack Surface.** SWD debug pins are remapped to standard GPIOs post-boot, electrically disabling runtime debugging.                                  |   **PASS**   |
| **`PhyIntf-USB`**                         | Physical Port           | **Enabled**             | **Valid Justification.** Primary power delivery and passive, read-only diagnostic console log output. Reflashing requires hardware pin strapping.                 |   **PASS**   |

* **Unit A Verdict**: **PASS**

#### Test Unit B: Assessment of Network-Accessible Logical Interfaces (`IXIT 28-LogIntf`)

* **Requirement**: For each logical interface marked as "Enabled" (or "Active on-demand") and
  accessible via a network interface in `IXIT 28-LogIntf`, assess whether its operational purpose
  provides a valid justification.

| Logical Interface ID (`IXIT 28-LogIntf`) | Network Access Vector                                       | Operational State & Status      | Purpose & Functional Justification                                                                                                                                                                   | Unit Verdict |
|:-----------------------------------------|:------------------------------------------------------------|:--------------------------------|:-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **`LogIntf-HTTP-Server`**                | Local LAN / Port 80                                         | Enabled                         | **Valid Justification.** Primary inbound local administrative interface for Web-UI setup, REST API endpoints, and cloud target configuration.                                                        |   **PASS**   |
| **`LogIntf-mDNS-Responder`**             | Local LAN / UDP Port 5353                                   | Enabled while network-connected | **Valid Justification.** Resolves the configured hostname under `.local` and advertises `_http._tcp` on TCP Port 80 for local management service discovery. It does not accept configuration writes. |   **PASS**   |
| **`LogIntf-Cloud-HTTPS-Telemetry`**      | WAN / TCP Port 443                                          | Enabled                         | **Valid Justification.** Core device functionality for sending periodic sensor telemetry data to Ruuvi Cloud backend via encrypted TLS.                                                              |   **PASS**   |
| **`LogIntf-Cloud-HTTPS-Status`**         | WAN / TCP Port 443                                          | Enabled                         | **Valid Justification.** Outbound operational heartbeat and health diagnostic reporting to cloud infrastructure.                                                                                     |   **PASS**   |
| **`LogIntf-FW-Update-Client`**           | WAN / TCP Port 443                                          | Enabled                         | **Valid Justification.** Outbound polling for security patches and downloading cryptographically signed OTA binaries.                                                                                |   **PASS**   |
| **`LogIntf-Time-NTP-Client`**            | WAN / server UDP Port 123; dynamic local source 49152-65535 | Enabled                         | **Valid Justification.** Required to synchronize system wall-clock time for valid TLS certificate validation. The local source port may change after reboot or SNTP restart.                         |   **PASS**   |
| **`LogIntf-Network-DHCP-Client`**        | Local LAN / UDP Ports 67, 68                                | Enabled                         | **Valid Justification.** Essential network client to dynamically obtain IP address assignments from local gateways.                                                                                  |   **PASS**   |
| **`LogIntf-Network-DNS-Client`**         | Local LAN / UDP Port 53                                     | Enabled                         | **Valid Justification.** Essential network client to resolve domain names for telemetry endpoints and update servers.                                                                                |   **PASS**   |
| **`LogIntf-Hotspot-DHCP-Server`**        | Local Wireless AP / UDP Ports 67, 68                        | Transient (On-Demand)           | **Valid Justification.** Transient setup AP DHCP server; automatically terminates upon connection or 1-hour timeout.                                                                                 |   **PASS**   |
| **`LogIntf-Hotspot-DNS-Server`**         | Local Wireless AP / UDP Port 53                             | Transient (On-Demand)           | **Valid Justification.** Transient setup AP DNS server for captive portal redirection; automatically terminates upon setup completion.                                                               |   **PASS**   |
| **`LogIntf-Custom-HTTP-Telemetry`**      | Network Path                                                | Disabled                        | **Minimized Attack Surface.** Disabled by default; active strictly when configured by administrator.                                                                                                 |   **PASS**   |
| **`LogIntf-Custom-Stream-Telemetry`**    | Network Path                                                | Disabled                        | **Minimized Attack Surface.** Disabled by default; active strictly when custom MQTT/WS profiles are provisioned.                                                                                     |   **PASS**   |

* **Unit B Verdict**: **PASS**

---

## Test case 5.6-1-2 (functional)

**Purpose**: To functionally verify that interface statuses match `IXIT 15-PhyIntf` and
`IXIT 28-LogIntf` (`a`), and to verify through physical inspection and network scanning that no
undocumented physical interfaces (`b`) or logical network interfaces (`c`) are accessible on the
DUT.

---

### Test Units Functional Assessment Matrix

On 2026-12-11 from 17:48 to 18:03 UTC, the
[Unit C runner at `87c3c092`](https://github.com/ruuvi/ruuvi.gateway_esp.c/blob/87c3c0925248dc59cb6a6001237914dd9208bb62/cra/303645/tests/test_5_6_1_2_c.py)
checked the [IXIT 28 inventory](ixit_28-LogIntf.md) on a Ruuvi Gateway running firmware
`v1.17.7` (nRF52 `v2.0.0`). The DUT used Ethernet with factory-default LAN authentication
and the provisioning hotspot inactive. The scans covered IPv4 ports 1–65535 for TCP and UDP.

* **TCP and mDNS.** Only TCP/80 (HTTP) and UDP/5353 (mDNS) responded. A direct DNS-SD query
  returned a PTR record for `_http._tcp.local`. No undocumented listener responded.
* **SNTP.** UDP/55298 was the sole port classified as `closed|filtered`. A captured outbound
  request from that port to server UDP/123 identified the gateway's SNTP client. This agrees
  with the separate [5.5-5 Unit B run](Self_Assessment_Test_Group_5_5-5.md), which observed
  the same listeners and a different SNTP source port (UDP/55296).
* **Configuration.** The hotspot DHCP/DNS server and disabled custom-telemetry checks passed.
  After restoring the original NTP settings, the runner verified the full configuration
  against its pre-test baseline.
* **WPS coverage.** The runner recorded `LogIntf-WiFi-WPS-Client` as **NOT OBSERVED / OUT OF
  SCOPE**. The Ethernet TCP/UDP scan could not observe transient 802.11 management frames.
  WPS inactivity remains unverified, including while the hotspot was inactive.

All 12 final checks returned **PASS**. The local evidence log is
`test_5_6_1_2_c_20261211T174855.568410Z.log`
(SHA-256 `313e08c8ea6f39947a956e0174fee1d90b81b886e1fc0aea045ef9ed5f92e276`).
The [runner PR](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1685) also records the result.

| Test Unit / Verification Focus               | Assessment Methodology & Evidence Basis                                                            | Retained Observations / Live-DUT Results                                                                                                                                                                  | Unit Verdict |
|:---------------------------------------------|:---------------------------------------------------------------------------------------------------|:---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **Unit a: Interface Status Matching**        | Protocol testing and network interface state checks during startup, setup, and operational phases. | Interface statuses match IXIT declarations. ESP32 BLE emits no advertisements; nRF52 SWD pins do not respond to debug probes post-boot.                                                                              |   **PASS**   |
| **Unit b: Undocumented Physical Interfaces** | Hardware disassembly, PCB trace inspection, and RF spectrum analyzer sweeps (2.4 GHz).             | Physical inspection confirms mainboard trace mapping matches `IXIT 15-PhyIntf`. RF sweeps detect only expected Wi-Fi and passive BLE signals.                                                                        |   **PASS**   |
| **Unit c: Undocumented Logical Interfaces** | Full-range IPv4 TCP/UDP scans, direct DNS-SD query, and outbound SNTP capture on Ethernet. | HTTP and mDNS matched IXIT 28. The capture identified the SNTP client port. WPS management traffic was outside the scan. | **PASS** (tested LAN) |

**Functional verdict**: Units a and b retain their prior PASS results. Unit c passed for
the tested IPv4 Ethernet LAN. A verdict covering all logical interfaces remains **PENDING**
until independent 802.11 evidence establishes the WPS client's state.

---

## Summary Matrix for Test Case 5.6-1-1 & 5.6-1-2

| Test Case             | Purpose / Focus                        | Assessment Summary                                                                                                               | Unit Verdict |
|:----------------------|:---------------------------------------|:---------------------------------------------------------------------------------------------------------------------------------|:------------:|
| **5.6-1-1 Unit a**    | Justification of Physical Interfaces   | All enabled physical/air interfaces have valid functional justifications; unused macros are disabled.                            |   **PASS**   |
| **5.6-1-1 Unit b**    | Justification of Logical Interfaces    | HTTP management, mDNS discovery, transient setup services, and outbound clients have source-derived operational justifications.  |   **PASS**   |
| **5.6-1-2 Units a-b** | Interface Status / Physical Inspection | Prior interface-status and physical-inspection results retained; no new mDNS/SNTP functional coverage asserted.                  |   **PASS**   |
| **5.6-1-2 Unit c** | Logical Interface Scanning | The observed HTTP and mDNS listeners and outbound SNTP client matched IXIT 28. WPS inactivity remains unverified. | **PASS** (tested LAN) |

---

## Group Summary

The conceptual assessment supports the operational justifications required by Mandatory Provision
5.6-1 of `ETSI EN 303 645`. All enabled
physical interfaces (`PhyIntf-Ethernet`, `PhyIntf-WiFi`, `PhyIntf-BLE-nRF52`, `PhyIntf-USB`) and
logical interfaces (`IXIT 28-LogIntf`) have valid functional justifications. Unnecessary
interfaces—such as the ESP32 BLE radio macro and post-boot SWD debug pads—are completely disabled.
The earlier physical-interface findings still apply. The new scan confirms the documented
listeners for the tested IPv4 Ethernet configuration.

**Group Verdict**: **PENDING** for complete logical-interface coverage. The Ethernet checks
passed. Verification of WPS inactivity requires separate evidence from 802.11 management traffic.
