# Mbed TLS and the gateway RAM budget

[Inventory](README.md) · `mbedtls` · [ESP-TLS and transport](transport.md)

## Establish the right baseline

[Issue #967](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/967) (`d98a8d4b`)
brought TLS 1.3 to a v4.2.x application. Stock IDF v4.2.5 points to Mbed TLS 2.16.12
(`dc406b82b20481bde74a60fa8a776285d3fb9cf3`). The gateway tracks two layers as files.

- The [IDF integration](../../components/mbedtls/) is based on **ESP-IDF v5.1.2**.
  Its certificate bundle implementation and Kconfig match that tag. Local CMake removes
  `esp_hw_support` and `esp_pm` dependencies and `port/esp_hardware.c` gets the random
  API from `esp_system.h`.
- The [nested library](../../components/mbedtls/mbedtls/) identifies itself as **3.5.0**.
  Compare it with Espressif's Mbed TLS commit `dd91f30058dfad68d80267cc82cd8472c4aa54b5`,
  the gitlink in IDF v5.1.2. A raw diff against 2.16.12 mostly shows the version change.
  Updates under `mbedtls/docs/requirements*` concern documentation tooling.

[esp_config.h](../../components/mbedtls/port/include/mbedtls/esp_config.h) forces restartable
ECP and the legacy ECDH context, and keeps deprecated interfaces available.
`private_access.h` includes the library's `common.h`, enabling access to internals.
The [Wi-Fi and provisioning code](wifi-and-discovery.md) and [OTA verifier](signed-ota.md)
also depend on this library version. Replace these compatibility changes together with
their consumers. Avoid making private structure layouts an interface to the next SDK.

## Shared TLS record buffers

The reason for this fork extends beyond negotiating TLS 1.3. Concurrent HTTP and MQTT
connections compete for contiguous RAM. Allocating full-size buffers for every connection
cost too much, while a reduced input size failed on some GitHub firmware downloads.
See `171cb811` (#996), `056b6bf9` (#1157) and `ca114675` (#1180, beta downloads).

[ruuvi_gateway.h](../../main/ruuvi_gateway.h) and [sdkconfig](../../sdkconfig) specify
**content lengths in bytes**. Actual allocations include record overhead.

| Operation | Input | Output | Ownership in [tls_shared_buf.c](../../main/tls_shared_buf.c) |
| --- | ---: | ---: | --- |
| HTTPS advertisement/statistics POST or small HTTP check | 8192 | 4096 | HTTP mutex |
| MQTTS or secure WebSocket | 8192 | 4096 | MQTT mutex, independent of the HTTP mutex |
| Large HTTPS download | 16384 | 4096 | Same memory as both rows above, locked HTTP first and MQTT second |

[tls_shared_buf.h](../../main/tls_shared_buf.h) declares the arrays. A union overlays
the pair of relay buffers with the download buffers. The locks use try-lock and assert
on conflicts. [http_download.c](../../main/http_download.c) coordinates suspension
and resumption of HTTP relaying and, for a large download with secure MQTT, MQTT relaying.
A small download can use the POST buffer while secure MQTT continues. Hold a buffer
until its client has finished using it, including error and cancellation paths.

### How the application passes memory to the library

1. [Startup](../../main/ruuvi_gateway_main.c) calls `tls_shared_buf_init` and
   `esp_tls_set_mode_mandatory_pre_allocated_in_out_buf`. The ESP-TLS client rejects
   missing pointers in this mode even though the library supports allocation by default.
2. [HTTP](http-client.md) and [MQTT](mqtt.md) pass `ssl_buf_cfg` of type
   [esp_transport_ssl_buf_cfg_t](../../components/tcp_transport/include/esp_transport_ssl.h).
   It carries two pointers, two allocated lengths and two content lengths.
   `esp_transport_ssl_set_buffer` checks the nonempty configuration. With variable
   buffers enabled each content length must be at least 1024 and each array must cover
   the calculated size. ESP-TLS forwards pointers and content lengths to `mbedtls_ssl_config`.
3. The fork exposes [ssl_misc.h](../../components/mbedtls/mbedtls/include/mbedtls/ssl_misc.h)
   in the include tree. `MBEDTLS_SSL_IN_BUFFER_LEN_CALC` and
   `MBEDTLS_SSL_OUT_BUFFER_LEN_CALC` include the appropriate overhead. The library uses
   per-connection lengths in setup, record processing, handshake construction and cleanup.
4. [ssl_tls.c](../../components/mbedtls/mbedtls/library/ssl_tls.c) tracks input and
   output ownership separately. Caller-owned arrays must be cleared within their actual
   bounds and must never be resized or freed by the library. `8328c17a` (#1146) fixed
   an overrun when clearing the smaller output buffer.

## Session storage and protocol fixes

| Change | Reason and evidence |
| --- | --- |
| [ssl.h](../../components/mbedtls/mbedtls/include/mbedtls/ssl.h) embeds a 128-byte hostname field including the terminator and a 1024-byte ticket in fixed-size types. Session copy, serialization and the TLS 1.2/1.3 parsers follow those bounds. | Reduce allocations and fragmentation (`d0c14495`, #1144 and `eb02b609`, #1155). Oversized incoming tickets are ignored. An unset hostname must be passed as `NULL` for verification (`fbe7128b`). A long URL does not extend the **127-byte hostname** limit. |
| `mbedtls_ssl_set_session` relaxes the original already-resuming guard. The ESP-TLS layer subsequently added its own guard against repeatedly cloning a session. The read path surfaces `MBEDTLS_ERR_SSL_RECEIVED_NEW_SESSION_TICKET`. | Resume a connection through repeated nonblocking handshake calls and let [transport](transport.md) store a ticket and continue reading (`d98a8d4b`, `d4a6a15c`). Check the new library's session lifecycle before carrying over either workaround. |
| [ssl_client.c](../../components/mbedtls/mbedtls/library/ssl_client.c) preserves the ClientHello random for the second hello following a TLS 1.3 HelloRetryRequest. | Azure Logic Apps endpoint validation failed during this exchange (`bbbcf786`, #1053). Separately, `097316e0` (#1025) corrected the version range in ESP-TLS to allow TLS 1.2 as well as 1.3. |
| [esp_timing.c](../../components/mbedtls/port/esp_timing.c) uses FreeRTOS ticks for elapsed time. | Wall-clock synchronization during a connection must not change its timeout. Certificate time checks still use calendar time. |
| [error.c](../../components/mbedtls/mbedtls/library/error.c) reports nonnegative input as unknown. Several TLS and X.509 error paths add ESP diagnostics. | Positive ESP or system errors previously acquired misleading Mbed TLS descriptions (`f447d8ca`, #1159). `5e687e7d` (#1274) improves failure logs. |

## Configuration and checks for the upgrade

The firmware uses the ESP port configuration, client-only TLS, TLS 1.2 and 1.3, client
tickets, asymmetric lengths and variable buffers. Treat changes to the standalone
`mbedtls_config.h` (including early data and disabled DTLS options) separately from the
firmware configuration. A library feature define alone does not establish gateway usage.

The [bundle build](../../components/mbedtls/CMakeLists.txt) combines the full component
inputs (`cacrt_all.pem` and `cacrt_local.pem`) with the project's
[maintained CA file](../../esp_crt_bundle/README.md) at `esp_crt_bundle/cacert.pem`.
The configured maximum is 400 certificates. Recheck the effective trust set, bundle
generation and custom CA selection when replacing this component.

- [Mbed TLS CI](../../.github/workflows/test-mbedtls.yml) runs `make test` and the
  sanitizer, reduced-size and variable-buffer SSL scripts in the nested library.
  [Preallocated buffer cases](../../components/mbedtls/mbedtls/tests/suites/test_suite_ssl_pre_allocated_buffers.data)
  include partial preallocation, zeroing, custom sizes and fallback allocation.
  [#1725](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1725) adds six cases
  for mixed ownership, asymmetric sizes and wiping on reset and free. Three
  [SSL cases](../../components/mbedtls/mbedtls/tests/suites/test_suite_ssl.data)
  check hostname replacement and clearing, TLS 1.2 and 1.3 ticket serialization
  at the size limit and oversized TLS 1.3 tickets.
- On a gateway measure minimum free heap, largest free block and task stack headroom
  through repeated simultaneous HTTPS and MQTTS reconnects, then a redirected large
  download and relay restart. Compare against the current firmware on the same device.
- Exercise TLS 1.2-only peers, TLS 1.3 retry and resumption, oversized tickets, hostname
  boundaries, valid and invalid server identities, custom roots and client certificates.
  A target SDK with equivalent behavior and memory use may remove the need for these
  private library edits.
