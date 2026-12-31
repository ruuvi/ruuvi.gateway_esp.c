# ESP-TLS, TCP and WebSocket transport

[Inventory](README.md) · `esp-tls` and `tcp_transport`

[HTTP](http-client.md) and [MQTT](mqtt.md) depend on a matched set of transport,
ESP-TLS and [Mbed TLS](mbedtls.md) headers and sources. `d98a8d4b` (#967) replaced
both component bases with **IDF v5.1.2** and reapplied earlier gateway changes.
For example, the move of plain TCP into `transport_ssl.c` is part of that baseline.
[ESP-TLS patch notes](../../components/esp-tls/patch_notes.txt) describe the earlier
#452 work and omit later DNS, session and memory changes.

## esp-tls

### Connection state and lifetime

The original failure was a boot loop after an HTTP POST timed out
([#452](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/452), `0798fe2e`).
The advertisement task must be able to give up the CPU between attempts. In
[esp_tls.c](../../components/esp-tls/esp_tls.c), `esp_tls_low_level_conn` drives both
the incremental path and the synchronous TLS wrapper.

| Phase | Gateway behavior and reason |
| --- | --- |
| Initialization and DNS | Initialize PSA for the imported stack. Start lwIP `dns_gethostbyname` and handle immediate answers or `ESP_TLS_HOSTNAME_RESOLVING`. The callback records status and the address for a later call. This avoids blocking a relay on a cache miss (`7abb3f5b`, #519). |
| Cancellation during DNS | A static request table sized by `DNS_TABLE_SIZE` holds callback context. A mutex protects handoff. When destroyed while resolving, the connection detaches its pointer and leaves cleanup to the late callback (`386532d1`, #560). |
| TCP | The nonblocking path rebuilds the descriptor sets and polls `select` with zero wait. It checks `SO_ERROR` and elapsed ticks and closes or invalidates failed sockets. Plain TCP can finish here. The separate synchronous `esp_tls_plain_tcp_connect` accepts IPv4 literals and uses `getaddrinfo` for hostnames. See `63088bf3` (#1006, leaked sockets), `461dbfee` (address selection) and `f09a5182` (unresponsive peer). |
| TLS handshake | A separate tick timer covers repeated handshake calls. `WANT_READ` and `WANT_WRITE` allow the caller to resume. The [Mbed TLS adapter](../../components/esp-tls/esp_tls_mbedtls.c) configures timer callbacks and a read timeout. `esp_tls_conn_new_sync` also checks total elapsed ticks and yields between attempts, so NTP clock adjustments do not distort its deadline. |

**Porting caution.** In `esp_tls_low_level_conn_callback_dns_found` a debug log reads
`p_req_info->tls->dns_mutex` before the lock and null check. The current file sets
`LOG_LOCAL_LEVEL` to 3 (INFO). Keep any connection access inside the protected
lifetime when enabling debug diagnostics or adapting the callback.

[esp_tls.h](../../components/esp-tls/esp_tls.h) exposes typed connect results, the
hostname accessor, `esp_tls_copy_client_session` and the preallocated-buffer policy.
The [root build](../../CMakeLists.txt) defines `CONFIG_LWIP_IPV4=1` and
`CONFIG_LWIP_IPV6=0` for `__idf_esp-tls`. Both component builds use
`ruuvi.esp_wrappers.c` for diagnostics. Recheck their build dependencies when
moving back to SDK code.

The adapter sets the minimum and maximum independently. With both versions enabled,
it allows **TLS 1.2 through 1.3** (`097316e0`, #1025). The initial backport forced
1.3 and rejected TLS 1.2 servers. It also passes the configured hostname for verification
and SNI and enforces the [shared buffer requirements](mbedtls.md) at client setup.

## tcp_transport

[transport_ssl.c](../../components/tcp_transport/transport_ssl.c) supplies both TCP
and TLS connect, poll, read, write and close operations. [esp_transport.h](../../components/tcp_transport/include/esp_transport.h)
and [esp_tls.h](../../components/esp-tls/esp_tls.h) use different result conventions.
A zero value changes meaning across this boundary.

| Operation | Success | Pending or timeout | Failure |
| --- | --- | --- | --- |
| `esp_tls_conn_new_sync` | 1 | 0 timeout | -1 |
| `esp_transport_connect` | 0 | Timeout is a failure at this layer | -1 |
| `esp_tls_conn_new_async` / `esp_transport_connect_async` | 1 | 0 pending | -1 |

- Synchronous reads and writes poll the socket. Read polling also checks decrypted
  bytes already available in TLS. Nonblocking TCP and TLS track elapsed ticks across
  retries, restart the timer on partial progress and stop it on a full transfer.
  This addresses stalled HTTPS sends on disconnect (`c1850239`, #1010/#1002)
  and missing asynchronous I/O deadlines (`2168cec8`).
- Treat the return value and `errno` together. In particular, the current async
  `ssl_write` timeout branch assigns positive `ETIMEDOUT` to both. This is an
  implementation detail to test when porting. A timeout must never advance a sent-byte
  counter. A zero read from a closed peer becomes `ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN`.
- [transport_ws.c](../../components/tcp_transport/transport_ws.c) defaults to
  `Ruuvi Gateway Websocket Client` (`f616fdd6`, #710) and describes errors in upgrade,
  header, mask and payload reads (`1404bdea`, #1162). Exercise both WS and WSS via MQTT.

### Cleanup before a transport is registered

TCP and TLS share `esp_transport_base_init`. It allocates a handle, a foundation
with separate error storage, then the connection context. If that last allocation
fails, the normal destroy callback has yet to be installed.
[#1722](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1722) calls
[`esp_transport_destroy_foundation_transport`](../../components/tcp_transport/transport_internal.c)
to free both the error handle and its owner before freeing the transport.
The [HTTP host tests](http-client.md) use a stub for this step. Also inject a
context allocation failure in the real initializer and check for heap loss
over repeated TCP and TLS attempts.

### Session tickets

The goal is to resume frequent HTTPS posts while limiting allocation churn and
preventing unrelated connections from displacing saved tickets. See `153e6347` and
`71e31ad6` (#998), `8ade72c7` (#1143) and `d4a6a15c` (#1153).

1. [Startup and configuration changes](../../main/ruuvi_gateway_main.c) initialize
   `esp_transport_ssl_init_saved_tickets_storage` and assign hostnames through
   `esp_transport_ssl_set_saved_ticket_hostname`. [esp_transport_ssl.h](../../components/tcp_transport/include/esp_transport_ssl.h)
   sets **two** slots. Slot 0 is the Ruuvi HTTP endpoint and slot 1 is the custom HTTP
   URL's host. Disabled endpoints get an empty name.
2. Async TLS looks up a valid, unlocked slot by hostname. A semaphore protects the
   table. The handshake checks the Mbed TLS `resume` flag to avoid cloning the session
   on each call. Once connect succeeds or fails, `unlock_saved_session` frees and
   reinitializes the consumed session and clears the slot flags.
3. `ssl_read` recognizes `MBEDTLS_ERR_SSL_RECEIVED_NEW_SESSION_TICKET`, copies the
   session into a matching slot, then keeps reading application data. Unregistered
   hosts have no slot. Heap diagnostics around this path help track fragmentation
   (`d7c56fd2`). The semaphore handle uses `IRAM_ATTR` (`10ff08ec`).
4. The [GET handler](../../main/http_server_cb_on_get.c) clears saved tickets before
   `validate_url`. The [POST handler](../../main/http_server_cb_on_post.c) clears them
   before processing `ruuvi.json` (`478fcc7a`, #988). Verify that changed trust or
   client credentials take effect with a fresh handshake. The existing lookup uses
   hostname alone, so explicitly test the same host with different ports or trust settings.

### Error propagation

[transport.c](../../components/tcp_transport/transport.c) distinguishes raw transport
results from the error handle. `esp_transport_translate_error` maps the four raw
conditions to named `ESP_ERR_TCP_TRANSPORT_*` values for diagnostics (`a8741b17`).

| Raw result | Meaning | `capture_tcp_transport_error` stores |
| ---: | --- | --- |
| 0 | Timeout | `ESP_ERR_ESP_TLS_CONNECTION_TIMEOUT` |
| -1 | Peer FIN | `ESP_ERR_ESP_TLS_TCP_CLOSED_FIN` |
| -2 | Connect or I/O failure | `ESP_ERR_ESP_TLS_FAILED_CONNECT_TO_HOST` |
| -3 | Allocation failure | `ESP_ERR_NO_MEM` |

Other negative results can be Mbed TLS codes. `c9674410` (#1128) preserves their
negative sign. Keep the ESP error, library code, certificate flags and socket `errno`
separate. The [error tracker](../../components/esp-tls/esp_tls_error_capture.c) inherits
the v5.1.2 layout with a socket error after the public structure. The local change
adds task and error diagnostics. `esp_transport_set_errors` reads that extended
storage. Passing a stack-allocated public structure caused corruption (#760/#978,
`b96e141e` and `8ce51f22`). For socket errors alone use `esp_transport_capture_errno`.
See also [error names](diagnostics-and-ethernet.md).

**Upgrade checks.** Exercise DNS cache hits, delayed replies after cancellation, failed
resolution, TCP refusal, a silent peer, NTP adjustment during handshake, mid-write FIN,
partial records, ticket replacement and reconfiguration. Repeat failure/cleanup cycles
and monitor socket count, heap, stack and relay responsiveness. The HTTP host tests
stub the network and cannot validate these timings or the real ticket exchange.
