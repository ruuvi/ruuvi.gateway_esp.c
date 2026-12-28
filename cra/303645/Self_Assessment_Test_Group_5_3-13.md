# Test group 5.3-13: Publication of the Defined Support Period for Software Updates

[ETSI EN 303 645 V3.1.3][en], Provision 5.3-13 (**M**, mandatory), requires the manufacturer to make
the defined support period accessible, clear and transparent to users. This self-assessment applies
[ETSI TS 103 701 V2.1.1][ts], clauses 5.3.13.1 and 5.3.13.2, to the Ruuvi Gateway.

> We will provide security updates for Ruuvi Gateway through at least 2030.
>
> — [Ruuvi, Lifecycle Promises](https://ruuvi.com/terms/lifecycle-promises/), **Ruuvi Gateway**,
> captured 2026-12-22 at 18:54 UTC.

The period applies to all Gateway software Ruuvi can update. The page’s **Disclaimer** describes the
lifecycle plan as management’s current intention. Ruuvi may discontinue products earlier if
ownership changes, the company ceases operations or a force majeure event occurs.

[en]:
  https://www.etsi.org/deliver/etsi_en/303600_303699/303645/03.01.03_60/en_303645v030103p.pdf#page=19
[ts]:
  https://www.etsi.org/deliver/etsi_ts/103700_103799/103701/02.01.01_60/ts_103701v020101p.pdf#page=46

---

## Test case 5.3-13-1 (conceptual)

**Purpose**

Assess whether a user with limited technical knowledge can locate the support statement for the
Ruuvi Gateway and determine how long Ruuvi intends to provide security updates.

### Test Unit A: Assessment of Understandability and Accessibility

**Testing Methodology**

The review applied the user model in [ETSI TS 103 701, clause D.3, Table D.2][user-model], assuming
basic browser skills and an understanding of security updates. Starting from the
[Gateway product page](https://ruuvi.com/gateway/), the reviewer followed the footer link to
[Terms, Licenses, Trademark](https://ruuvi.com/terms/) and selected **Lifecycle Promises**. The
reviewer then compared the headings and support statement with the
[model designation](ixit_2-UserInfo.md#model-designation) and
[support period](ixit_2-UserInfo.md#support-period) in IXIT 2-UserInfo.

| Evaluation Criterion (ETSI TS 103 701) | Declared Resource & Implementation Details (`IXIT 2-UserInfo`)             | Compliance & Audit Assessment                                                                                        | Unit Verdict |
| :------------------------------------- | :------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------- | :----------: |
| **Locating the statement by model**    | The underside label identifies the model as **Ruuvi Gateway**.             | The matching **Ruuvi Gateway** heading separates the statement from the adjacent RuuviTag and Ruuvi Station entries. |   **PASS**   |
| **Understanding the support period**   | Security updates through at least 2030 for all updatable Gateway software. | The first sentence states the model, type of update and year. The second describes the covered software by function. |   **PASS**   |

**Unit A Assessment Justification**

The model name on the label is sufficient to select the correct entry. Ruuvi expresses the [defined
support period][definition] by calendar year, so users need neither the purchase date nor the
installed firmware version. The wording includes 2030 and allows for longer support.

**Test Case 5.3-13-1 Verdict (Unit A)** — **PASS**

[user-model]:
  https://www.etsi.org/deliver/etsi_ts/103700_103799/103701/02.01.01_60/ts_103701v020101p.pdf#page=145
[definition]:
  https://www.etsi.org/deliver/etsi_en/303600_303699/303645/03.01.03_60/en_303645v030103p.pdf#page=9

---

## Test case 5.3-13-2 (functional)

**Purpose**

Verify that the published statement is available as described in IXIT 2 (Unit a), accessible without
restriction (Unit b) and applicable to every updatable Gateway component (Unit c).

### Test Units Functional Assessment Matrix

**Testing Methodology**

The reviewer checked both access routes in
[Publication of Support Period](ixit_2-UserInfo.md#publication-of-support-period) and compared the
Gateway entry with [Support Period](ixit_2-UserInfo.md#support-period) in IXIT 2 and the
[IXIT 6-SoftComp inventory](ixit_6-SoftComp.md#summary-matrix-for-the-technical-file). The
[technical file](evidence/5_3_13_2_20261222.md) records the navigation check, the anonymous HTTPS
exchange and the captured Gateway statement and disclaimer. The [Unit b runner](tests/test_5_3_13_2_b.py)
checks the HTTP exchange. The reviewer checks whether the statement is readable without signing in,
registering or paying.

| Test Unit  | Purpose / Focus                                    | Verification Steps & Observed Status                                                                                         | Unit Verdict |
| :--------- | :------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------- | :----------: |
| **Unit a** | **Information Provided as Described**              | The direct URL and the link under **Terms** both led to the lifecycle page containing the **Ruuvi Gateway** section.         |   **PASS**   |
| **Unit b** | **Unrestricted Public Access**                     | The HTTPS checks passed. The reviewer could read the full statement without registration, sign-in or payment.                |   **PASS**   |
| **Unit c** | **Support Period Defined for Software Components** | The published period through at least 2030 matches IXIT 2 and covers all four updatable components in IXIT 6.                |   **PASS**   |

### Unit Assessment Justification

#### Access instructions for Unit a

The [navigation check](evidence/5_3_13_2_20261222.md#access-routes) confirms that the
**Lifecycle Promises** link leads to the URL declared in IXIT 2. Users can read the statement
without connecting to a Gateway. The Wi-Fi hotspot and local network instructions apply to opening
**Software Update** in the setup wizard. The page also describes automatic installation as an
option, consistent with IXIT 2.

#### Public access evidence for Unit b

On 2026-12-22 at 18:54:28 UTC, the runner sent an HTTPS `GET` with TLS certificate verification
enabled. The server returned 703,856 bytes of `text/html` with no redirects or `WWW-Authenticate`
challenge. All [nine automated checks](evidence/5_3_13_2_20261222.md#runner-results) passed.

An HTTP 200 response could still be a sign-in page. The reviewer confirmed that the
[anonymous response](evidence/5_3_13_2_20261222.md#captured-publication) included the full Gateway
statement and disclaimer as readable page text without requiring registration, authentication or
payment. The Unit b **PASS** rests on both observations.

#### Component coverage for Unit c

The [captured statement](evidence/5_3_13_2_20261222.md#captured-publication) covers all software
Ruuvi can update on the Gateway and lists three examples. IXIT 6 identifies a fourth updatable
component, the second-stage bootloader.

| Component in IXIT 6   | Update mechanism | Basis for inclusion or exclusion                                                 |
| :-------------------- | :--------------- | :------------------------------------------------------------------------------- |
| `SoftComp-MainFW`     | Network or USB   | Explicit example — main application firmware on the ESP32.                       |
| `SoftComp-nRF52FW`    | Network or USB   | Explicit example — nRF52 Bluetooth receiver firmware.                            |
| `SoftComp-WebUI`      | Network or USB   | Explicit example — web interface for Gateway configuration.                      |
| `SoftComp-SecondBoot` | USB only         | Covered by the general wording. Ruuvi can replace this bootloader in flash.      |
| `SoftComp-ROMBoot`    | None             | Excluded because the ESP32 first-stage bootloader resides in immutable mask ROM. |

The [network updater](../../main/fw_update.c) downloads the application, web interface and nRF52
firmware images. The [USB flashing utility](../../ruuvi_gw_flash.py) also writes `bootloader.bin` at
flash offset `0x1000` during a full device update. This assessment includes the second-stage
bootloader on the basis of
[`UpdMech-USB`](ixit_7-UpdMech.md#id-updmech-usb-local-manual-update-usb). The publication neither
names the bootloader nor describes a wizard update for it.

**Test Case 5.3-13-2 Verdict** — **PASS**

---

## Group Summary

Users can find and understand the Gateway support period without registering, signing in or paying.
The published commitment to security updates through at least 2030 covers all four updatable
components, subject to Ruuvi’s disclaimer.

Both test cases passed, satisfying the group verdict criteria in [ETSI TS 103 701, clause 4.6, Table
2][verdicts]. The result supports the **Y** declaration for Provision 5.3-13 in the
[Ruuvi Gateway ICS](ICS_Ruuvi_Gateway.md). The verdict is limited to publication of the support
period. Future delivery of updates falls outside its scope.

[verdicts]:
  https://www.etsi.org/deliver/etsi_ts/103700_103799/103701/02.01.01_60/ts_103701v020101p.pdf#page=22

**Group Verdict** — **PASS**
