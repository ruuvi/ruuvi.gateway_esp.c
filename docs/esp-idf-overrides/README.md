# ESP-IDF component overrides in Ruuvi Gateway

Start here before upgrading to ESP-IDF 6.x. The source comparison uses the ESP32
unicore firmware at gateway commit `1df68b5c835d0dfb27a971575b70514ebb607642`.
The guides also cover the [subsequent fixes](#fixes-after-the-comparison-revision). The
[root build](../../CMakeLists.txt) pins **ESP-IDF v4.2.5**
(`d1503315ded139923a1bdd9b280f320c58f90aac`). Several components came from other
releases. Comparing everything directly with v4.2.5 would attribute upstream changes
to Ruuvi and hide some of the smallest, most important patches.

The guides link the changed code to its callers, the reason recorded in Git or an issue,
and checks for a replacement. Commit IDs refer to this repository unless another
repository is named. Upgrade checks are recommendations. No specific 6.x release has
been evaluated here.

## Inventory of all 14 overrides

The first column links to the local source. The last column links to the corresponding
guide. **Mixed** means the local CMake file compiles selected local files alongside
sources in `$IDF_PATH`. A missing local file can still be part of the firmware.

| Component | Source or comparison base | Why the gateway depends on it |
| --- | --- | --- |
| [`bootloader_support`](../../components/bootloader_support/) | v4.2.2 copy | [Application signature verification with Mbed TLS 3, reduced stack use and access to the signer digest](signed-ota.md) |
| [`esp-tls`](../../components/esp-tls/) | v5.1.2 backport | [Asynchronous DNS and connect, deadlines, TLS versions and caller-owned buffers](transport.md) |
| [`esp_common`](../../components/esp_common/) | Mixed, v4.2.5 | [Identify the overdue watchdog task and decode network errors](diagnostics-and-ethernet.md) |
| [`esp_eth`](../../components/esp_eth/) | Mixed, v4.2.5 | [Recover from consecutive transmit or receive failures](diagnostics-and-ethernet.md) |
| [`esp_http_client`](../../components/esp_http_client/) | v4.3.1 base | [Nonblocking HTTP and HTTPS, long requests from NVS and generated POST bodies](http-client.md) |
| [`fatfs`](../../components/fatfs/) | Mixed, v4.2.5 | [Read 512-byte raw sectors and release mount resources before trying a fallback](storage.md) |
| [`mbedtls`](../../components/mbedtls/) | v5.1.2 port and Mbed TLS 3.5.0 | [TLS 1.3, shared record buffers, bounded session storage and protocol fixes](mbedtls.md) |
| [`mdns`](../../components/mdns/) | Standalone mDNS 1.0.8 | [Publish the gateway hostname and HTTP service using the older lwIP interface](wifi-and-discovery.md) |
| [`mqtt`](../../components/mqtt/) | v4.3.1 and its ESP-MQTT revision | [Server trust selection, shared TLS memory, outbox limits and bounded shutdown wait](mqtt.md) |
| [`nvs_flash`](../../components/nvs_flash/) | v4.2.5 copy | [Read slices of strings and blobs without allocating the full value](storage.md) |
| [`protocomm`](../../components/protocomm/) | Mixed, v4.2.5 | [Build the security 1 implementation against Mbed TLS 3](wifi-and-discovery.md) |
| [`soc`](../../components/soc/) | Mixed, v4.2.5 | [Distinguish oversized Ethernet frames from busy DMA descriptors](diagnostics-and-ethernet.md) |
| [`tcp_transport`](../../components/tcp_transport/) | v5.1.2 backport | [Track I/O progress, TLS tickets, WebSocket failures and transport errors](transport.md) |
| [`wpa_supplicant`](../../components/wpa_supplicant/) | Mixed, v4.2.5 and v5.1.2 | [Keep the v4 Wi-Fi driver compatible with the imported crypto code](wifi-and-discovery.md) |

## Fixes after the comparison revision

Preserve these behaviors when porting the overrides. The comparison revision
predates all three fixes, so use the integrated firmware revision for regression tests.

| Pull request | Behavior to preserve |
| --- | --- |
| [#1722](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1722) | [HTTP](http-client.md) releases unregistered transports and temporary hostnames on failure. [TCP and TLS](transport.md) release error storage on partial initialization. |
| [#1723](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1723) | [MQTT](mqtt.md) uses actual receive lengths for PUBLISH fragments and packet identifiers. |
| [#1724](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1724) | [NVS](storage.md) verifies every stored byte of each item read, excluding padding, even for a short slice. |

## How to use the inventory during the upgrade

1. **Establish the device baseline.** Record the installed bootloader, partition layout
   and a working update and rollback with the current firmware. Check the packaged
   bootloader separately from the bootloader subproject. Keep samples of both raw
   and wear-levelled FAT images and existing NVS data for compatibility tests.
2. **Compare behavior with the chosen SDK.** For each row, record which requirements
   the SDK already covers, which need configuration or an application adapter, and which
   still need a patch. For example, v4.2.5 already supplies two former Wi-Fi fixes.
   The NVS partial-read extension still has an active HTTP caller.
3. **Review coupled changes together.** Follow the chain from HTTP and MQTT through
   `tcp_transport` and `esp-tls` to `mbedtls`. Check memory use with both relays
   active and during a large download. The same crypto library also affects Wi-Fi,
   provisioning and OTA. Trace errors back up to endpoint validation and statistics.
4. **Verify what actually builds.** Check [sdkconfig](../../sdkconfig), the root and
   [application CMake files](../../main/CMakeLists.txt), and the component source lists.
   Inspect the application and bootloader `project_description.json` files, compiler
   commands and link maps from a fresh build. Check include order, private dependencies
   and linker wrappers. Run the [host tests](../../tests/AGENTS.md) and the component
   and device checks in the guides. Stubs cannot establish on-device timing or RAM use.

The [Wi-Fi guide](wifi-and-discovery.md) covers the lwIP header and `esp_netif` settings
outside the local component tree. The [OTA guide](signed-ota.md) covers selected
`app_update` operations copied into `main/`. The [diagnostics guide](diagnostics-and-ethernet.md)
covers panic and error hooks. The other directories in [components/](../../components/)
are project build helpers (`binaries`, `fatfs_gwui`, `fatfs_nrf52`, `gw_cfg_def`)
or [separate submodules](../../.gitmodules), including `esp32-wifi-manager`.

## Reproduce the comparisons

The comparisons use committed source trees. Existing build metadata identified the
SDK as `v4.2.5-dirty`. It was used only to cross-check source selection, include order
and which archives the linker loaded. Rebuild before using any generated files as a
reference for binary size, memory use or runtime behavior.

Run these Bash commands in the gateway root with a clean, recursive v4.2.5 checkout
at `$IDF_PATH`. The commands use the documented firmware revision so the comparisons
remain reproducible after the port. To include the fixes above, set `gw` to a
revision containing all three changes, such as `HEAD` after they merge.

```bash
gw=1df68b5c835d0dfb27a971575b70514ebb607642
git -C "$IDF_PATH" rev-parse HEAD v4.2.5^{commit}
git -C "$IDF_PATH" status --short
git -C "$IDF_PATH" submodule status -- components/mbedtls components/mqtt
export LC_ALL=C
comm -12 <(git ls-tree -d --name-only "$gw:components" | sort) \
         <(git -C "$IDF_PATH" ls-tree -d --name-only v4.2.5:components | sort)
```

`12f58aad` renamed the `_patched` HTTP, MQTT, ESP-TLS and TCP transport directories
to their SDK names. Search both paths for earlier changes. `d98a8d4b` imported the
v5.1.2 TLS stack. `342259a2` moved the underlying SDK from v4.2.2 to v4.2.5 and
trimmed several copies. For mixed components, compare just the local files that the
build selects. For other imports, use the tag, import commit or nested repository
revision given in the relevant guide.

```bash
git log --oneline "$gw" -- components/esp_http_client components/esp_http_client_patched
git diff 18841a0b "$gw" -- components/mdns
file=components/esp_eth/src/esp_eth_mac_esp32.c
diff -u <(git -C "$IDF_PATH" show "v4.2.5:$file") <(git show "$gw:$file")
file=components/esp-tls/esp_tls.c
diff -u <(git -C "$IDF_PATH" show "v5.1.2:$file") <(git show "$gw:$file")
git -C "$IDF_PATH" ls-tree v5.1.2 components/mbedtls/mbedtls
git -C "$IDF_PATH" ls-tree v4.3.1 components/mqtt/esp-mqtt
```

`diff` returns 1 when it finds changes. Older tags and nested commits may be missing
in a shallow clone. The last two commands print the revisions of the upstream
submodules. Compare those commits in their respective repositories with the gateway's
vendored files. The component `patch_notes.txt` files cover only part of the history.
