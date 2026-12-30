# Wi-Fi, provisioning and local discovery

[Inventory](README.md) · `wpa_supplicant`, `protocomm`, `mdns` and related lwIP settings

## wpa_supplicant

**Why it was copied.** The TLS 1.3 backport (`d98a8d4b`, #967) changed the version of
[Mbed TLS](mbedtls.md) used by the whole application. Wi-Fi had to continue working with
the v4 Wi-Fi driver and the new crypto library. The v4.2.5 update (`342259a2`, #1211)
removed much of the old copy. [CMakeLists.txt](../../components/wpa_supplicant/CMakeLists.txt)
is the authoritative source list.

- IDF supplies the platform port, public headers, AP, WPA state machine, EAP, WPS and
  most utilities. Local sources include the v5.1.2-era `src/crypto` and `src/tls` code,
  `esp_supplicant/src/crypto` adapters and a v4-style `src/utils/common.c` with
  `__hide_aliasing_typecast`.
- [crypto_ops.c](../../components/wpa_supplicant/src/crypto/crypto_ops.c) keeps the
  v4 driver callback table. AES encrypt/decrypt retain the v4 `void` return type.
  AES wrap/unwrap and related headers follow that interface.
  Compatibility changes include the `const void *ssid` argument to `pbkdf2_sha1`,
  `SSID_MAX_LEN` in `common.h` and `CONFIG_NO_RANDOM_POOL` in `random.h`.
- The CMake branch selecting `tls_mbedtls.c` is commented out. The active build
  uses the internal TLS sources and selects `CONFIG_CRYPTO_INTERNAL`.
  [bignum.c](../../components/wpa_supplicant/src/tls/bignum.c) explicitly selects
  `CONFIG_INTERNAL_LIBTOMMATH`. The edit to `tls_mbedtls.c` in `056b6bf9`
  is therefore outside the active path. The Wi-Fi
  supplicant and the HTTP/MQTT TLS client have different build paths.

Two historical fixes are **already in the v4.2.5 sources selected by CMake**.

| Report | Original change | Regression to check |
| --- | --- | --- |
| [#1035](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1035) · `890ac968` | `src/wps/wps_attr_build.c` initializes `pubkey` to `NULL` in `wps_build_public_key`. | Cancelling and restarting WPS must avoid a crash during cleanup. |
| [#1040](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1040) · `feba5ccd` | `src/rsn_supp/wpa.c` installs the group key before sending the second handshake message. The change came from [Espressif 0960aa8](https://github.com/espressif/esp-idf/commit/0960aa8d87779e2edaf49b2affa4147d00990206). | Association and group rekey should complete without repeated `MIC_FAILURE` disconnects. |

Start the port with a matched set of SDK Wi-Fi, supplicant and crypto dependencies.
Test station reconnect, AP configuration, WPS restart and WPA2/WPA3 operation with
[esp32-wifi-manager](../../components/esp32-wifi-manager/). That submodule owns gateway
Wi-Fi policy and is independent of this component copy.

Also test signal strength on a gateway. An earlier upgrade regressed the antenna
GPIO and RSSI (`76407075`, #1209 and #488). [network_subsystem.c](../../main/network_subsystem.c)
selects `RB_GWBUS_LNA`. The [Wi-Fi manager](../../components/esp32-wifi-manager/src/wifi_manager_internal.c)
applies the antenna configuration **after** `esp_wifi_start()`. Verify this timing
on hardware even if association succeeds.

## protocomm

[security1.c](../../components/protocomm/src/security/security1.c) is the only local
implementation file. `d98a8d4b` adapted the security 1 session code to Mbed TLS 3.
It includes `mbedtls/constant_time.h` in place of `ssl_internal.h`, uses
`mbedtls_ct_memcmp` instead of `mbedtls_ssl_safer_memcmp` and loads the ECDH group
through `MBEDTLS_PRIVATE(grp)`. [CMake](../../components/protocomm/CMakeLists.txt)
gets the remaining sources and headers from IDF.

The [root exclusion list](../../CMakeLists.txt) names `protocomm`, yet IDF components
including `wifi_provisioning` and `esp_local_ctrl` declare it as a dependency. The
available v4.2.5 application build lists the local component and loads its archive.
There is no direct gateway call to its provisioning API. Building an archive and using
a provisioning protocol at runtime are separate questions. Check the new dependency
graph and link map before deciding whether anything needs porting here.

## mdns

[Issue #699](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/699) added resolution
of the gateway hostname. `18841a0b` imported standalone mDNS **1.0.8** over the IDF
component. Use that import to isolate the small compatibility patch (`d2e2fb19`,
`342259a2`) from the replacement's own networking backends, tests and APIs.

- The [manifest](../../components/mdns/idf_component.yml) lowers the minimum IDF version
  from 5.0 to 4.2.2. [CMake](../../components/mdns/CMakeLists.txt) drops the optional
  Ethernet dependency helper that the old build system lacks.
- [mdns.c](../../components/mdns/mdns.c) includes lwIP IP definitions, uses `IP_ADDR4`
  to initialize 224.0.0.251 and `ip_addr_copy` to copy the source.
  [mdns_networking_lwip.c](../../components/mdns/mdns_networking_lwip.c) adapts address
  and subnet accesses to the older lwIP union layout. The configuration selects this
  backend, with predefined station, AP and Ethernet interfaces.
- [main_loop.c](../../main/main_loop.c) starts and frees mDNS on network events. It uses
  `gw_cfg_get_hostname()` for **both** the hostname and instance name (`316c00f2`)
  and advertises `_http._tcp` on port 80. Test `<hostname>.local` resolution and service
  discovery across disconnects and Wi-Fi/Ethernet transitions. Preserve those results
  when selecting a compatible mDNS release.

## lwIP and esp_netif build settings

There is no `components/lwip` override. The [root build](../../CMakeLists.txt) places
[include/lwipopts.h](../../include/lwipopts.h) before SDK headers on `__idf_lwip`.

| Setting | Reason and check |
| --- | --- |
| `DEFAULT_ACCEPTMBOX_SIZE=32` instead of 6 | `a36415f1` (#289) addressed overflow of the incoming connection queue during web UI traffic. Test bursts of browser connections to the configurator. |
| `DHCP_OPTIONS_LEN=74` on lwIP | The build comment identifies the need to fit a name such as `ruuvigatewayXXXX.local`. Check the DHCP hostname as well as mDNS. |
| `LWIP_DHCP_GET_NTP_SRV=1` on `__idf_esp_netif` | Enables the DHCP time-server path. Check that DHCP-provided servers reach the time configuration. |

The local header also lacks later v4.2.5 DHCP retry/lease macros, `TCP_FIN_WAIT_TIMEOUT`
and several on-demand timer definitions. Treat those omissions as version drift unless a
requirement is found. Start from the target SDK defaults and express the required settings
individually. Compare the effective include order in `compile_commands.json`.
