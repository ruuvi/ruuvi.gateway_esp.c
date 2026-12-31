# FAT images and partial NVS reads

[Inventory](README.md) · `fatfs` and `nvs_flash`

## fatfs

[Component build](../../components/fatfs/CMakeLists.txt) takes FatFs itself, the wear
levelling driver, SD support, headers and most VFS code from IDF. Only two local C files
change runtime behavior. The two fixes address different problems.

### Read the image geometry used in releases

[Issue #1105](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1105) imported FatFs
from v4.2.2 (`abc4ad5e`) and changed the sector size for raw, read-only mounts
(`ec527eda`). The gateway needs reproducible images whose bytes stay unchanged after
mounting so the embedded signatures remain valid (`cde836ae`, #1104).
The [UI](../../scripts/build_gwui_fatfs.sh) and [nRF52](../../scripts/build_nrf52_fatfs.sh)
image builders use `mformat` and `mcopy` to make partition-sized files.

In [diskio_rawflash.c](../../components/fatfs/diskio/diskio_rawflash.c), the local
`FATFS_SECTOR_SIZE` is **512 bytes**. The stock v4.2.5 raw driver uses the flash sector
size (4096). The patch changes all three places that must agree.

- Reads use `sector * 512` as the offset and `count * 512` as the length.
- `GET_SECTOR_COUNT` returns `partition_size / 512`.
- `GET_SECTOR_SIZE` returns 512.

This is the logical disk geometry. Flash erase granularity stays unchanged.
`CONFIG_WL_SECTOR_SIZE_512` controls the separate wear levelling (WL) path.

### Retry a failed mount on the same volume

[flashfatfs_mount](../../main/flashfatfs.c) tries **raw first, then WL** with formatting
disabled, and remembers which unmount API to use. `481f07b7` (#1326) restored the
fallback because a downgrade from v1.17.x to v1.16.3 can leave WL images on the
device while v1.17.x is still running. A raw-only mount would lose access to both
the web UI and the nRF52 firmware during that transition.
[http_server_cb.c](../../main/http_server_cb.c) uses it for the UI and
[nrf52fw.c](../../main/nrf52fw.c) for the radio firmware.

[Issue #1294](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1294) (`6ca16684`,
`a820e762`) fixed a crash on retry. `f_mount(fs, drv, 1)` registers the volume and can
allocate its synchronization object **before** detecting an invalid filesystem.
The original failure path freed the VFS context while FatFs still referenced it. A second
mount could then assert in `vQueueDelete(NULL)`.

[vfs_fat_spiflash.c](../../components/fatfs/vfs/vfs_fat_spiflash.c) tracks acquired
resources for both mount variants. Failure after `f_mount` first calls
`f_mount(NULL, drv, 0)`, then unregisters an owned VFS path and disk I/O slot.
The WL path clears its disk mapping, releases the WL handle and invalidates it.
This protects either retry order and avoids leaking a handle when drive allocation fails.

**Upgrade checks.** Mount release images from both OTA slots, read actual UI assets and
nRF52 files, then unmount and repeat. Exercise a legacy WL image, a failed first mount
followed by a valid fallback, and both mounts failing. Check the heap and handle count
over repeated attempts. Keep signed image bytes intact. See [signed OTA](signed-ota.md)
for the nRF52 tail restoration. [test_flashfatfs](../../tests/test_flashfatfs/) exercises
the gateway wrapper with stubs, so the actual FatFs registration failure needs a separate
integration check.

## nvs_flash

`779ec52a` imported v4.2.5 and `116387f8` added partial reads
([#1261](https://github.com/ruuvi/ruuvi.gateway_esp.c/issues/1261)). The concrete caller
arrived with long HTTP URLs (`4d36a547`, #1052). It needs a small window of a stored
value at a time. Requiring a full blob allocation for every request would defeat
[HTTP streaming](http-client.md).

### API and storage behavior

[nvs.h](../../components/nvs_flash/include/nvs.h) adds `nvs_get_str_partial` and
`nvs_get_blob_partial`. Both take `(handle, key, out_value, length, offset)` with byte
offsets. For a stored size `N`, including a string's terminating zero, the
[C implementation](../../components/nvs_flash/src/nvs_api.cpp) has these semantics.

| Request for an existing value | Result |
| --- | --- |
| `out_value == NULL` and `offset < N` | `ESP_OK`, `*length = N - offset` |
| Valid destination, `offset < N` and requested length fits | Copy exactly `*length` bytes. Leave the length unchanged. A substring only contains a terminator if the range includes it. |
| `offset >= N`, even for a size query | `ESP_ERR_NVS_INVALID_LENGTH`, `*length = 0` |
| Request exceeds remaining bytes | `ESP_ERR_NVS_INVALID_LENGTH`, `*length = N - offset` |
| Missing length pointer | `ESP_ERR_NVS_INVALID_LENGTH` |

The shared full-read helper also checks the offset for size queries. Include the empty
blob case in compatibility tests. The full-read entry points still request the entire value.

The C++ handle interface, locked and simple implementations forward partial mode and
offset to [Storage](../../components/nvs_flash/src/nvs_storage.cpp). Multi-page reads
skip preceding chunks and copy only intersections. [Page](../../components/nvs_flash/src/nvs_page.cpp)
computes the CRC incrementally over the stored bytes of each item it reads, including
bytes outside the requested slice. No new on-flash record format was introduced.

Before [#1724](https://github.com/ruuvi/ruuvi.gateway_esp.c/pull/1724), an unaligned
read ending within its first 32-byte entry could advance the source by too few
bytes. The CRC then included padding in the final entry. A false mismatch caused
`Page::readItem` to erase a valid item. The fix advances the source and CRC by
all stored bytes in each entry, excluding padding. Only the overlap with the
requested window advances the destination.

The public header exposes `NVS_ENTRY_SIZE=32`, `NVS_ENTRY_COUNT=126` and
`NVS_CHUNK_MAX_SIZE=4000`. [gw_cfg_storage.c](../../main/gw_cfg_storage.c) enforces
that limit including the terminator when writing a string. Recheck it against the
chosen SDK if the internal page layout changes.

### Gateway caller and verification

[http_client_config.c](../../main/http_client_config.c) registers
[http_stream_reader_nvs](../../main/http_stream_reader_nvs.c) for extra path, query and
header files. It opens the configuration storage read-only, queries the full blob length,
then requests at most `buf_len - 1` bytes per read and supplies its own terminator.
It advances the offset by the exact byte count. The firmware uses the blob variant.
The string variant has direct component tests.

- [Component tests](../../components/nvs_flash/test_nvs_host/test_nvs.cpp) cover boundaries,
  length queries, errors and byte-by-byte reconstruction of a large blob and a maximum-size
  string. The #1724 regression reads three bytes at offset 5 of a 97-byte item,
  then corrupts a later entry and expects `ESP_ERR_NVS_NOT_FOUND` on the same
  read. Other cases check the bytes surrounding the destination when a request
  crosses one or two chunk boundaries. The local Makefile uses `IDF_PATH` for
  external test dependencies. See [NVS CI](../../.github/workflows/test-nvs_flash.yml).
- [test_http_stream_reader_nvs](../../tests/test_http_stream_reader_nvs/) checks the
  consumer. Also exercise missing keys and existing gateway partitions. Compare
  assembled bytes and peak RAM to the current implementation before replacing this
  extension.
