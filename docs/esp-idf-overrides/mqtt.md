# MQTT client

[Inventory](README.md) · `mqtt` · [Transport](transport.md) · [Shared TLS buffers](mbedtls.md)

`67185bc2` (#473) copied the IDF v4.3.1-era MQTT component to `mqtt_patched`.
`12f58aad` renamed it to `mqtt`. The nested [esp-mqtt](../../components/mqtt/esp-mqtt/)
directory is tracked here as files. Compare with `f10321a53b53a146ee299cfecc320b89c0cf6611`
in Espressif's ESP-MQTT repository, the v4.3.1 gitlink. The IDF v4.2.5 gitlink is
`9ea804e0ab5368d5ab53ae2301a5fec9d1f12f1a`. Against the import, the gateway's source
changes are concentrated in `mqtt_client.c` and three headers. The [component build](../../components/mqtt/CMakeLists.txt)
also adds the Ruuvi error wrappers.

## Server verification and transport

- [mqtt_supported_features.h](../../components/mqtt/esp-mqtt/include/mqtt_supported_features.h)
  enables `MQTT_SUPPORTED_FEATURE_CERTIFICATE_BUNDLE` regardless of IDF version. The
  gateway transport provided bundle attachment ahead of the original version gate.
  `0a02f6ea` (#503) removed the remaining 4.3 minimum after the SDK downgrade.
  [patch_notes.txt](../../components/mqtt/patch_notes.txt) describes the earlier step.
- [main/mqtt.c](../../main/mqtt.c) supplies `esp_crt_bundle_attach` even when a user
  provides a server certificate. In [mqtt_client.c](../../components/mqtt/esp-mqtt/mqtt_client.c),
  `esp_mqtt_set_ssl_transport_properties` therefore prefers the **custom server CA**,
  then the global CA store, then the bundle (`feaf3084`, #758). Client certificate
  and key are separate inputs. Test a broker trusted only by the uploaded CA.
- The client config and internal storage carry `ssl_buf_cfg`. Secure transports use
  `esp_transport_ssl_set_buffer`. The task applies SSL settings only to `mqtts`
  and `wss` (`96c83c43`). TCP and WS must work without TLS storage. The gateway
  holds the MQTT buffer for the secure client's lifetime.
- The client uses the synchronous [transport result convention](transport.md)
  (`4d36a547`). Starting the MQTT task and completing the broker connection are
  distinct events. The gateway tracks connection results through the event handler.

## Bounded outbox and scheduling

[Issue #901](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/901) (`a02416de`)
reported unbounded memory growth for QoS 1 and 2. `mqtt_enqueue` and
`mqtt_enqueue_oversized` compare current queued bytes plus the new packet against
`OUTBOX_MAX_SIZE` before storing. For a fragmented packet the check includes the
remaining payload. A capacity refusal is logged by `mqtt_client_enqueue_priv`, which
still returns the pending message ID. A positive ID alone does not prove storage.

The [root build](../../CMakeLists.txt) sets `CONFIG_MQTT_OUTBOX_MAX_SIZE=4096`,
`CONFIG_MQTT_BUFFER_SIZE=1024` and `CONFIG_MQTT_TASK_PRIORITY=7`.
[mqtt_config.h](../../components/mqtt/esp-mqtt/lib/include/mqtt_config.h) accepts the
outbox override. `425ff3de` (#909) separated the gateway's advertisement publishing
task from HTTP posting. The ESP-MQTT client has its own task. The gateway requests
a 6 KiB client stack and a 9-second network timeout, below the 10-second watchdog
because publishing can block.

[adv_mqtt_signals.c](../../main/adv_mqtt_signals.c) can postpone sending and retry
when the outbox lacks room. `mqtt_is_buffer_available_for_publish` uses a strict
`outbox_size < 3072` threshold for nonzero publish QoS. **The current `MQTT_QOS` is
0**, so this check returns true immediately. `mqtt_publish_adv` still rejects estimated
packets above 1024 bytes. The retained last will has its own QoS setting.

## Stop and destroy under blocked I/O

[Issue #577](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/577) (`562044e8`)
addressed an indefinite wait for the client task during teardown. A stuck connection
could trigger a watchdog reboot during validation or reconfiguration.

1. Initialization marks the task stopped. `esp_mqtt_client_start` checks client state,
   chooses transport and default port, creates the task and waits for `STARTED_BIT`.
   The task signals startup before the connection attempt. This avoids a start/stop race.
2. `esp_mqtt_client_stop` rejects calls from the client task itself. It requests
   disconnect when connected, clears the run flag and releases the API lock before
   waiting. The task closes transport, clears queued items, clears `STARTED_BIT`
   and signals `STOPPED_BIT` on exit.
3. `esp_mqtt_wait_client_stopped` waits up to **ten one-second intervals**, feeding
   the caller's watchdog if subscribed. After the first interval without completion
   it closes the transport once to unblock I/O. Timeout returns `ESP_ERR_TIMEOUT`.
   This bound covers the stop-event wait. API lock acquisition, disconnect I/O and
   the separate startup wait have their own timing.
4. `esp_mqtt_client_destroy` propagates a stop failure and leaves resources owned by the
   live task intact. Cleanup clears pointers, tracks `MQTT_STATE_RESOURCES_FREED` and
   handles the API lock on initialization failure. The [public header](../../components/mqtt/esp-mqtt/include/mqtt_client.h)
   documents these results. The gateway restarts on failed destruction, including failed
   cleanup after a start error. Normal stop releases the shared buffer after destruction.

## Receive lengths and packet identifiers

In [mqtt_client.c](../../components/mqtt/esp-mqtt/mqtt_client.c), `deliver_publish`
checks the signed result of each continuation read. A negative or zero read fails
delivery (`855a72a4`, #1161). [#1723](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1723)
also uses each positive result for the next `MQTT_EVENT_DATA` length and advances
the byte count by that amount. Reusing the first fragment's length truncated longer
fragments and exposed stale bytes on shorter ones.

`esp_mqtt_dispatch_event_with_msgid` passes `in_buffer_read_len` to `mqtt_get_id`.
The input buffer can hold bytes from an earlier packet beyond that limit. A truncated
PUBACK must never borrow those bytes to produce a message ID.

Keep the host cases in `tests/test_mqtt_client/test_mqtt_client.cpp`. With a 16-byte
buffer and a five-byte header, a 32-byte payload arrives in pieces of 11, 16 and 5
bytes at offsets 0, 11 and 27. Check the reconstructed payload, offsets and total
length, as well as zero and negative reads and complete, duplicate and truncated
acknowledgements.

## Error reporting and checks

Read diagnostics translate transport codes (`2ac06267`, `a8741b17`). The error
event carries the ESP error, TLS code and flags, socket error or broker refusal.
`mqtt_get_error_code` and
[http_check_mqtt.c](../../main/http_check_mqtt.c) distinguish DNS, connection and
authentication failures for validation. `esp_transport_get_errno` consumes the stored
value. If enabling the newer feature guard, check the second read in
`esp_mqtt_client_dispatch_transport_error` so it cannot erase the first result.

Use [gateway signal tests](../../tests/test_adv_mqtt_signals/) and
[task tests](../../tests/test_adv_mqtt_task/) for application behavior. With a test
broker, exercise TCP, TLS, WS and WSS, client authentication, rejection, disconnect
during a fragmented message, delayed acknowledgements at QoS 1/2, and repeated
start/stop while network I/O stalls. Confirm the outbox stays bounded, shutdown does
not free a live task's state, and a subsequent firmware download can acquire both
TLS buffers.
