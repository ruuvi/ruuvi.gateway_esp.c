# Reset diagnostics and Ethernet recovery

[Inventory](README.md) · `esp_common`, `esp_eth` and `soc` · ESP32, single core

## esp_common

[Component build](../../components/esp_common/CMakeLists.txt) takes most sources, headers and
the linker fragment from IDF. The application builds two local C files and gives the local
watchdog header precedence. There are two independent reasons for this override.

### Identify a task watchdog reset

[Issue #660](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/660) (`12f58aad`) added
reset details to HTTP statistics. Knowing the task running at the instant of a timeout
does not identify the task that missed its watchdog deadline.

1. [task_wdt.c](../../components/esp_common/src/task_wdt.c) still reports all overdue tasks.
   It saves the first overdue name in watchdog list order and passes it to the weak
   `esp_task_wdt_isr_user_handler(const char *p_task_name)`, before the panic path.
   [esp_task_wdt.h](../../components/esp_common/include/esp_task_wdt.h) declares the changed
   signature. Stock v4.2.5 calls a zero-argument hook. **A matching symbol name alone
   cannot establish that the calling convention is correct.**
2. [reset_info.c](../../main/reset_info.c) supplies the handler. It records that name and
   the active CPU 0 task separately in CRC-protected `RTC_NOINIT_ATTR` data. The
   [main linker flags](../../main/CMakeLists.txt) also intercept `esp_panic_handler`,
   `panic_restart` and `esp_restart` and redirect `panic_print_char` with `--defsym`.
   The character hook captures panic output. The restart wrapper currently forwards the call.
3. After restart, `reset_info_init` processes the retained data.
   [adv_post_statistics.c](../../main/adv_post_statistics.c) reads the reset count and
   formatted details. The checked-in configuration enables task watchdog panic and a
   10-second timeout.

The local watchdog code also multiplies before dividing in the timer stage calculations.
That difference predates IDF's overflow fix (`9c81bceb0ec` in ESP-IDF). Keep the target
SDK's timer arithmetic. The gateway requirement is attribution of the reset.
The local [Kconfig.spiram.common](../../components/esp_common/Kconfig.spiram.common)
also retains the v4.2.2 condition for placing BSS in external RAM. This has no effect
on the current ESP32 build with SPI RAM disabled.

**Upgrade check.** Find an ISR-safe source of overdue task names in the selected SDK.
Verify hook signatures and which handlers actually link. On a test board exercise a
missed deadline while a different task runs, a panic, and an ordinary software restart.
Check both serial output and the next statistics report for the correct cause and names.
The [statistics host tests](../../tests/test_adv_post_statistics/) exercise reporting only.

### Keep error names aligned with the network stack

[esp_err_to_name.c](../../components/esp_common/src/esp_err_to_name.c) is a checked-in
copy of a generated table. The root [CMakeLists.txt](../../CMakeLists.txt) puts the
local `esp-tls` headers first for `__idf_esp_common`. The component links `tcp_transport`
when present so its header and codes are visible. See `fdba8399` (#984), `6ca1c7ce`
(#1160) and `a8741b17` (#1173).

- The table uses the imported TLS definitions and adds `ESP_ERR_HTTP_CONNECTION_CLOSED`,
  `ESP_ERR_HTTP_READ_DATA` and `ESP_ERR_TCP_TRANSPORT_` names for timeout, FIN,
  connection failure and out-of-memory. It also uses `size_t` for table indices.
- [The error wrapper](../../components/ruuvi.esp_wrappers.c/src/wrap_esp_err_to_name_r.c)
  intercepts `esp_err_to_name_r` and tries the ESP table, system errors and Mbed TLS.
  [esp_tls_err.c](../../main/esp_tls_err.c) also classifies specific failures by value.

When replacing the [transport](transport.md) or [HTTP client](http-client.md), check the
numeric domain and sign all the way to validation responses and logs. Reuse the target
SDK's tables where possible. Verify that DNS, rejected connections, certificate errors,
FIN and timeouts produce distinct descriptions.

## esp_eth and soc

[Issue #1092](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1092) (`c150c15b`,
`d2b257be`) concerned repeated “insufficient TX buffer size” errors. A later change
(`882a8593`, #1135) added recovery for receive allocation failures. These are two
different layers of the same failure path.

| Layer | Local change | Why it matters |
| --- | --- | --- |
| [soc EMAC HAL](../../components/soc/src/esp32/emac_hal.c) | `emac_hal_transmit_frame` logs task and frame length separately for a frame exceeding total TX DMA capacity and for a descriptor still owned by DMA. | Both previously surfaced as a short transmission. The HAL change is diagnostic. It leaves descriptor handling and return values intact. |
| [ESP32 MAC driver](../../components/esp_eth/src/esp_eth_mac_esp32.c) | `emac_esp32_transmit` counts consecutive short sends and returns `ESP_ERR_INVALID_SIZE`. A full send clears the count. | Recovery starts on failure **21** (`> 20`) in the TCP/IP task. |
| Same driver | `emac_esp32_rx_task` counts failed receive-buffer allocations. Successful allocation clears the count even before frame processing. | Recovery starts on failure **5** (`>= 5`) in the RX task. |

[esp_eth_mac.h](../../components/esp_eth/include/esp_eth_mac.h) adds
`esp_eth_mac_register_callback_on_low_memory`. [network_subsystem.c](../../main/network_subsystem.c)
registers it **before** `ethernet_init` can create the RX task. Both thresholds call the
same callback, which invokes [gateway_restart_low_memory](../../main/reset_task.c).
The driver calls `esp_restart()` if the callback is absent or returns. The callback
pointer and TX counter use `IRAM_ATTR` (`10ff08ec`, #1141). The TX path can therefore
report “Low memory” even when the HAL recorded descriptor exhaustion.

[esp_eth CMake](../../components/esp_eth/CMakeLists.txt) uses local public headers and
the local ESP32 MAC with IDF driver, PHY and netif sources. [soc CMake](../../components/soc/CMakeLists.txt)
and its [ESP32 source list](../../components/soc/src/esp32/CMakeLists.txt) select the
local HAL for the application with `CONFIG_ETH_USE_ESP32_EMAC`. The surrounding SoC
files and headers come from IDF. The checked-in DMA geometry is ten 512-byte buffers
per direction.

**Upgrade check.** Keep the two HAL diagnostics separable from the restart policy.
Prefer a driver event or application monitor if it can detect the same persistent failures.
On a controlled fixture check isolated failures, a success between bursts, each threshold,
reboot reason and Ethernet reconnection. Reassess whether a newer driver recovers on its
own before carrying over automatic restarts or the hardware-specific CMake lists.
