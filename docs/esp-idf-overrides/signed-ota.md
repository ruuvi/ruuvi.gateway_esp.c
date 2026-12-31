# Bootloader support and signed OTA updates

[Inventory](README.md) · `bootloader_support` and the related application copy of OTA operations

## Identify which code runs

| Artifact | Source in this project |
| --- | --- |
| Verification code linked into the ESP32 application | Local [bootloader_support](../../components/bootloader_support/CMakeLists.txt), including `src/idf/secure_boot_signatures.c` |
| Bootloader compiled by the IDF subproject | The separate v4.2.5 bootloader build resolves `bootloader_support` from IDF. Check `build/bootloader/project_description.json` separately from the application. |
| Bootloader packaged for release | [binaries](../../components/binaries/CMakeLists.txt) copies an existing `bootloader.bin` into `binaries_v1.9.2` (`fc3eebcf`, #715). The [production workflow](../../.github/workflows/build-fw-prod.yml) and [flashing instructions](../../README.md) use this copy. |

The checked-in [sdkconfig](../../sdkconfig) selects ESP32 revision 3 minimum, Secure Boot
V2, RSA signed apps, verification on update and boot, and application rollback. These
settings alone do not establish the bootloader or eFuse state of a deployed gateway.
Treat compatibility with the installed bootloader as a separate upgrade decision.

## Three local changes relative to the actual import

`cf727c38` ([#1094](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1094)) imported
**v4.2.2**. Comparing with that tag isolates changes in just three files. Later upstream
flash support, header moves and chip-specific fixes account for many additional
differences against v4.2.5.

1. [secure_boot_signatures.c](../../components/bootloader_support/src/idf/secure_boot_signatures.c)
   supports the Mbed TLS 3 RSA initialization, padding setup and RSA-PSS verification
   signatures while retaining the 2.x branch. The gateway's [TLS import](mbedtls.md)
   changed the crypto API available to the application verifier too.
   `esp_secure_boot_verify_rsa_signature_block` moves large contexts and digest buffers
   into one zeroed heap allocation to reduce stack use. Allocation failure returns
   `ESP_ERR_NO_MEM`. The internal routine performs the check and the wrapper frees the workspace.
2. `bceeea98` ([#1102](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1102)) makes
   `include_bootloader` public to the application. [esp_ota_helpers.c](../../main/esp_ota_helpers.c)
   needs access to flash mapping and the signature block to extract the signing key digest.
3. [esp_app_format.h](../../components/bootloader_support/include/esp_app_format.h)
   adds C++ linkage guards and limits C `_Static_assert` declarations to C compilation
   so C++ host tests can include the image definitions.

## Behavior that depends on the override

The public-key comparison lives in [fw_update.c](../../main/fw_update.c).
Replacing the component alone cannot reproduce the update policy.

1. **Build the three matching images.** [GWUI](../../components/fatfs_gwui/CMakeLists.txt)
   and [nRF52](../../components/fatfs_nrf52/CMakeLists.txt) build and sign partition-sized
   [FAT images](storage.md). Each extracts the final 4096-byte signature block from its
   signed copy. The [root build](../../CMakeLists.txt) embeds both blocks in the ESP32
   application. The data partitions receive the original image bytes. The application
   also embeds the final three 4096-byte sectors of the nRF52 image.
2. **Verify the new application before selection.** `esp_ota_end_patched` calls
   `esp_image_verify` and obtains the public-key digest. The helper uses
   `image_len - sizeof(ets_secure_boot_signature_t)` for the RSA signature offset and
   hashes the key in block zero. `fw_update_check_is_valid_pub_key` compares it with
   the digest recorded for the running application. This additional check ties updates
   to the running signer even on units without a provisioned hardware trust anchor.
   Recheck metadata length semantics, block selection and any key rotation policy
   explicitly when moving SDKs.
3. **Verify the active set at startup.** `fw_update_self_check_signature` verifies the
   running application, records its signer digest and checks each active FAT partition
   against the embedded signature over the full partition. Before the nRF52 check,
   `fw_update_restore_nrf52_wl_area_if_needed` restores the saved tail if wear levelling
   changed it. The data checks occur **after reboot** (`e58b94ff`, #1117). `aab2eaab`
   (#1319) added runtime signature size checks and handling of failed flash mappings.
4. **Confirm or roll back.** [ruuvi_gateway_main.c](../../main/ruuvi_gateway_main.c)
   attempts rollback on initialization failure. After automatic update with an upstream
   configured, it defers confirmation to HTTP or MQTT success. Otherwise it calls
   `fw_update_mark_app_valid_cancel_rollback` during startup.

## Related app_update code outside components

[esp_ota_ops_patched.c](../../main/esp_ota_ops_patched.c) started as selected IDF
`esp_ota_ops.c` code (`186ee5be`, #60). The gateway still links IDF `app_update` for
other operations. Preserve these differences when replacing the local functions.

- `esp_ota_begin_patched` and the erase helpers work sector by sector, yield and report
  progress to avoid starving Wi-Fi on the single core (`80d37abb`). Use the matching
  patched write/end calls for that handle. Failed downloads or a failed boot switch
  invalidate the next app and data partitions by erasing their first sectors
  (`4d1dc338`, #1165 and `b5acba3e`, #1280).
- `esp_ota_get_state_partition_patched` distinguishes a missing entry from a bad CRC.
  A state lookup error can be logged while the gateway continues from the running
  partition. This avoids a reboot loop with invalid `otadata` (`49dc22d0`, #1278).
- `esp_ota_set_boot_partition_patched` validates the target and accounts for bootloader
  fallback. If the highest sequence points at a damaged image, it looks for a valid
  record for the **actually running** slot to preserve. It writes the other record with
  a higher sequence mapping to the requested slot (`b5acba3e`). Check the two-record
  algorithm against the bootloader that devices will actually run.
- [partition_table.c](../../main/partition_table.c) can compare and update the embedded
  partition table. Keep the [layout](../../partitions.csv), paired FAT slots, `otadata`
  and `gw_cfg_def` compatible with field upgrades.

**Upgrade checks.** Use a controlled test fixture with the release bootloader and test
signing material. Exercise a valid update in both directions, a wrong signer, a damaged
app or mismatched FAT image, interrupted download, invalid OTA records and another update
after fallback. Confirm that the previous working set remains bootable, the UI and radio
match the active slot, and upstream confirmation behaves as expected. Check stack and
heap during verification. Host image packaging tests alone cannot establish boot behavior.
