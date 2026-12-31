# Ruuvi Gateway ESP32 firmware

Developed with:
* Hardware: Ruuvi Gateway Rev A2.
* ESP-IDF version [v4.2.5](https://github.com/espressif/esp-idf/releases/tag/v4.2.5)

Latest documentation and roadmap is at https://docs.ruuvi.com/gw-esp32-firmware. 

## Installing Prerequisites

### Driver installation for the USB-to-Serial converter **CH340**

The Ruuvi Gateway contains a USB-to-Serial converter **CH340**, so to communicate with it, you
need drivers for this chip.

All modern operating systems already have support for the USB-to-Serial converter **CH340**.
However, if you have any problems, you can try to [reinstall the driver yourself](#ch340-drivers-installation).

### ESP-IDF framework and toolchain installation

If you want to build firmware from source, you will need to install the ESP-IDF framework and 
the toolchain to compile code for ESP32. See the
[Getting Started Guide](https://docs.espressif.com/projects/esp-idf/en/v4.2.5/esp32/get-started/index.html)
for detailed instructions on how to install all the necessary components for the various platforms. 

**Please note that you need to install ESP-IDF version v4.2.5**:
```shell
git clone -b v4.2.5 --recursive https://github.com/espressif/esp-idf.git
```

### The console utility `esptool.py`

If you don't want to build firmware from source, but just want to flash pre-built images, then you
can simply install the Python package `esptool`:

```shell
pip install esptool
```

### The GUI tool `Flash Download Tools` (Windows only)

On the Windows platform, the `Flash Download Tools` GUI tool is available for firmware flashing:
[download](https://www.espressif.com/en/support/download/other-tools).


### Serial Terminal Emulator Software

Installation of the Serial Terminal Emulator Software is not necessary on Mac/Linux, as these
operating systems contain such software.

Here are some of the most popular GUI applications:

* [PuTTY](https://www.putty.org/) (Windows/Linux)
* [SecureCRT](https://www.vandyke.com/products/securecrt/index.html) (Windows/Mac/Linux)

Connect your serial monitor to the virtual COM/serial port at 115200 BAUD to read the log output.


## Connecting Ruuvi Gateway to USB

Once the Ruuvi Gateway is connected to USB, a virtual serial port (COM port) will be created.
You can connect to the created virtual serial port and view the bootlog/syslog using any serial
terminal emulator program. 

**Note**: The driver for the USB-to-Serial converter CH340 must be pre-installed.
All modern operating systems already have support for the USB-to-Serial converter **CH340**.
However, if you have any problems, you can try to [reinstall the driver yourself](#ch340-drivers-installation).

### Windows

To check that the CH340 enumerates to a COM port, you can open the device manager.
After opening the device manager, you will need to open the "Ports (COM & LPT)" tree. 
The Ruuvi Gateway should show up as "USB-SERIAL CH340 (COM##)". 
Depending on your computer, the COM port may show up as a different number.

### Mac OS X

**Warning**: If you have a **Mac OS X v10.12+** (i.e. **High Sierra**, **Mojave**), your computer
may restart as soon as you insert the Ruuvi Gateway to your computer.
It's recommended to uninstall the old drivers first and follow these directions below before
connecting the Ruuvi Gateway to your COM port.
If you observe this issue, you will need to unplug the Ruuvi Gateway from your USB port,
restart the computer, and follow [these steps](#ch340-drivers-installation) to reinstall the latest drivers.

To verify that your driver is working, you should see a difference in the following command output
before and after plugging the Ruuvi Gateway to a USB port.

Open **Terminal**, then run the following command:
```shell
ls /dev/cu* 
```
A list of devices connected to your Mac's COM ports will be displayed as a result. The Ruuvi Gateway
should show up as **/dev/cu.wchusbserial####**. 
Depending on your computer, the COM port may show up as a different number.

### Linux

To verify that your driver is working, you should see a difference in the following command output
before and after plugging the Ruuvi Gateway to a USB port.

Open **Terminal**, then run the following command:
```shell
ls /dev/ttyUSB*
```
A list of devices connected to your COM ports will be displayed as a result. The Ruuvi Gateway
should show up as /dev/ttyUSB*. Depending on your computer, the COM port may show up as
a different number.


## Build Environment Setup

### Prerequisites (Ubuntu 22.04)

```shell
sudo apt-get update
sudo apt-get install -y gcc g++ cmake make ninja-build mtools lcov
sudo apt-get install -y git wget libncurses-dev flex bison gperf ccache libffi-dev libssl-dev
sudo apt-get install -y locales software-properties-common
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt-get update
sudo apt-get install -y python3.8 python3.8-venv python3.8-dev
sudo locale-gen de_DE.UTF-8   # Required by some unit tests
```

### Installing ESP-IDF v4.2.5

```shell
git clone --recursive --branch v4.2.5 https://github.com/espressif/esp-idf.git ~/esp-idf-v4.2.5
cd ~/esp-idf-v4.2.5
./install.sh
```

The installation path (`~/esp-idf-v4.2.5` in this example) is host-specific — adjust it to match
your setup.

### Python 3.8 requirement

ESP-IDF v4.2.5 **requires Python 3.8**. The build will fail with newer Python versions (3.9+).
If your system default Python is newer, you need to ensure that `python` resolves to `python3.8`
before sourcing ESP-IDF's `export.sh`. The environment setup script below handles this automatically.

### Environment setup script (`esp-idf-env.sh`)

Before compiling firmware or running unit tests, you must set up the ESP-IDF environment.
The minimal approach is:

```shell
export IDF_PATH="$HOME/esp-idf-v4.2.5"
source "$IDF_PATH/export.sh"
```

However, this only works if your system default `python` is already Python 3.8.
For systems with a newer default Python, create a helper script (e.g. `~/esp-idf-env.sh`)
with the following content and `source` it before building:

```bash
#!/usr/bin/env bash

# ESP-IDF 4.2.5 root — adjust this path to your installation
export IDF_PATH="$HOME/esp-idf-v4.2.5"

# Keep the venv path fixed for this IDF version
export IDF_PYTHON_ENV_PATH="$HOME/.espressif/python_env/idf4.2_py3.8_env"

# Locate Python 3.8 and fail fast if not found
PYTHON38="$(command -v python3.8 2>/dev/null)" || true
if [ -z "$PYTHON38" ]; then
    echo "ERROR: python3.8 not found in PATH. Install it first (see README)." >&2
    return 1 2>/dev/null || exit 1
fi

# Make Python 3.8 appear first — create a shim so that "python" resolves to python3.8
PY38_SHIM_DIR="$HOME/.local/esp-idf-py38-shim"
mkdir -p "$PY38_SHIM_DIR"
cat > "$PY38_SHIM_DIR/python" <<PYEOF
#!/usr/bin/env bash
exec "$PYTHON38" "\$@"
PYEOF
chmod +x "$PY38_SHIM_DIR/python"
case ":$PATH:" in
    *":$PY38_SHIM_DIR:"*) ;;
    *) export PATH="$PY38_SHIM_DIR:$PATH" ;;
esac

# Load ESP-IDF environment (adds toolchain to PATH, sets up idf.py, etc.)
. "$IDF_PATH/export.sh"
```

**Note:** This script is not part of the repository because it depends on host-specific paths.
Adjust `IDF_PATH` to match your ESP-IDF installation location.

Usage:
```shell
source ~/esp-idf-env.sh
```

### Additional pip packages

The `bincopy` pip package is needed for firmware builds:
```shell
python -m pip install bincopy
```

## Build and Flash

### Build firmware from source

Get the source code from GitHub:
```shell
git clone --recursive https://github.com/ruuvi/ruuvi.gateway_esp.c.git
```

Or update all components to the latest version:
```shell
git submodule update --init --recursive
```

To build the project use `idf.py`:
```shell
idf.py build
```

### Download prebuilt images

Release versions of Ruuvi Gateway firmware can be downloaded from here: 
[releases](https://github.com/ruuvi/ruuvi.gateway_esp.c/releases).

### Flash the firmware images

#### Flashing with `idf.py`

**Note**: To use `idf.py` you need to have ESP-IDF framework installed.

To flash firmware and display serial output:
```shell
idf.py -p <PORT> flash monitor
```
To exit the serial monitor, type ``Ctrl-]``.

To flash firmware without displaying serial output:
```shell
idf.py -p <PORT> flash
```

You can also run serial monitor without flashing:
```shell
idf.py -p <PORT> monitor
```

#### Flashing with `esptool.py`

**Note**: To use `esptool.py` you need to have the Python package `esptool` installed.

The compiled files are located here:
* build/binaries_v1.9.2/bootloader.bin
* build/binaries_v1.9.2/partition-table.bin
* build/ota_data_initial.bin
* build/ruuvi_gateway_esp.bin
* build/fatfs_gwui.bin
* build/fatfs_nrf52.bin

```shell
esptool.py -p (PORT) -b 460800 --before default_reset --after hard_reset --chip esp32 \
    write_flash \
    --flash_mode dio --flash_size detect --flash_freq 40m \
    0x1000 bootloader.bin \
    0x8000 partition-table.bin \
    0xd000 ota_data_initial.bin \
    0x100000 ruuvi_gateway_esp.bin \
    0x500000 fatfs_gwui.bin \
    0x5C0000 fatfs_nrf52.bin
```

If you are using a newer format of partition table with support for custom default configuration,
then you need to use the following command with an extra argument to flash gw_cfg_def.bin.

The compiled files are located here:
* build/binaries_v1.9.2/bootloader.bin
* build/partition_table/partition-table.bin
* build/ota_data_initial.bin
* build/ruuvi_gateway_esp.bin
* build/fatfs_gwui.bin
* build/fatfs_nrf52.bin
* build/gw_cfg_def.bin

```shell
esptool.py -p (PORT) -b 460800 --before default_reset --after hard_reset --chip esp32 \
    write_flash \
    --flash_mode dio --flash_size detect --flash_freq 40m \
    0x1000 bootloader.bin \
    0x8000 partition-table.bin \
    0xd000 ota_data_initial.bin \
    0x100000 ruuvi_gateway_esp.bin \
    0x500000 fatfs_gwui.bin \
    0x5C0000 fatfs_nrf52.bin \
    0xB00000 gw_cfg_def.bin
```

On Windows you can use GUI tool `Flash Download Tools` with the following settings.
**Note:** If you're not using the partition with the custom default configuration, 
simply uncheck the checkbox next to "gw_cfg_def.bin".
![alt text](docs/readme_images/guiflasher.png "Bootloader 0x1000, partition table 0x8000, ota_data_initial 0xD000, ruuvi_gateway_esp 0x100000, fatfs_gwui 0x500000, fatfs_nrf52 0x5C0000, gw_cfg_def 0xB00000")

### Flashing nRF52 co-processor

Once you have flashed the firmware using any of the above methods, the firmware image for the 
nRF52 will be written to the ESP32 flash memory (fatfs_nrf52.bin).

After the ESP32 firmware flashing is completed, it will be restarted. 
And during the boot-up the software versions in the nRF52 and in the ESP32 flash memory are 
compared.
If the versions are different, ESP32 starts the process of updating the nRF52 firmware.
This process can take a long time (approximately 5 minutes) and during this time the red LED will
flash for 100ms every second.

### If the nRF52 does not respond at startup

The ESP32 checks the nRF52 firmware over SWD, then requests the device ID over UART up to
three times, waiting one second per attempt. A saved MAC can name the temporary firmware
update hotspot. The Gateway needs the actual device ID to load its settings, derive credentials
and start normal network services. The USB serial log shows the ID so you can check it against
the label on the case.

During an nRF52 firmware update, each wait for the flash controller to become ready has a
one-second timeout. If the controller stays busy, the update fails. The temporary hotspot
keeps the final success or failure status available for five seconds so a Web UI client
polling every three seconds can see it before the hotspot closes.

If the nRF52 firmware check or update fails, or all ID requests time out, the Gateway stops
normal startup, signals the failure with the red LED and logs it over USB. It preserves the
saved MAC and configuration and checks the running ESP32 image. Only an actual firmware
update uses the five-second status window. A failed SWD check or UART timeout goes directly
to the recovery decision.

- **Firmware pending OTA verification** rolls back immediately if a previous bootable image is available.
  This can restore service if an update broke nRF52 communication. An older image may still
  start with a substitute device ID. The failed boot never confirms the pending image.
- **Confirmed firmware** waits 30 seconds offline with automatic nRF52 resets suspended,
  then restarts in the same slot and retries.
- If the OTA state cannot be read reliably, no backup is available, or rollback fails, the
  Gateway waits the same 30 seconds before restarting. The bootloader marks any image still
  pending verification as `ABORTED` before selecting a bootable image.

Check power and the SWD and UART connections. Startup resumes on a boot with a valid response.
Avoid holding CONFIGURE during boot, since that requests a factory reset.

### Testing nRF52 startup failures on hardware

Use a test Gateway with a working nRF52, saved settings and a known-good, confirmed ESP32
image. Keep USB recovery available. **Never release a bench build.** A confirmed image
with a persistent startup failure will keep rebooting and may require serial reflashing.
The [forced flash test](#reflashing-the-nrf52-on-every-boot) performs a real erase and write.

#### Build and flash over USB

Connect a test Gateway and run the following commands from the repository root. Adjust the
serial port for your machine. This example installs firmware that **erases and rewrites the
nRF52 on every boot**, even when the installed version matches.

```bash
source ~/esp-idf-env.sh
python3 ruuvi_gw_flash.py --port /dev/ttyUSB0 build --build-type force-flash
```

This command writes the bootloader, partition table, OTA metadata, ESP32 application in
`ota_0` and the matching Web UI and nRF52 FATFS images. On startup, the ESP32 programs
the nRF52 from that image. Add `--log_to_console` to follow the update over USB.

The faster `--compile_and_flash` option writes only the ESP32 application and OTA metadata
by default. Use it only when the Web UI and nRF52 images already on the Gateway match
the build. **Use OTA for rollback tests** so the previous slot and its OTA metadata
remain available.

Choose a fault from the table below with `--build-type`. For example, the following
command simulates a missing device ID on power-up and allows recovery on the next
software restart.

```bash
python3 ruuvi_gw_flash.py --port /dev/ttyUSB0 build --build-type id-timeout --fault-trigger power-on
```

With `--fault-trigger power-on`, power-cycle the Gateway after flashing to trigger the
test. The default is `always`. The script also accepts CMake spellings for test modes
and triggers, such as `FORCE_FLASH` and `POWER_ON`.

Use `--compile_only` to build without a connected Gateway.

```bash
python3 ruuvi_gw_flash.py build --build-type force-flash --compile_only
```

The script uses `cmake-build-nrf52-bench/` for all test modes and passes the bench opt-in
only to the requested build. Each new bench build replaces the previous bench images.
Omitting `--build-type` selects `normal` and uses `build/`. To restore normal firmware, run

```bash
python3 ruuvi_gw_flash.py --port /dev/ttyUSB0 build --build-type normal
```

#### Build and install over OTA

Build a test image with the same signing key and nRF52 firmware as the baseline. For example,
to test a confirmed image that fails on power-up and recovers on the next software restart,
run these commands from the repository root on an isolated test network.

```bash
source ~/esp-idf-env.sh
fault=ID_TIMEOUT
trigger=POWER_ON
out="/tmp/ruuvi-1715-$fault-$trigger"
RUUVI_NRF52_BENCH=1 idf.py -B "$out" -D RUUVI_NRF52_FAULT="$fault" \
    -D RUUVI_NRF52_FAULT_TRIGGER="$trigger" reconfigure build
ota_dir=$(mktemp -d)
cp "$out"/{ruuvi_gateway_esp,fatfs_gwui,fatfs_nrf52}.bin "$ota_dir/"
python -m http.server 8000 --directory "$ota_dir"
```

In another terminal, capture the USB log at 115200 baud before installing the image
(`python scripts/ruuvi_gw_log.py --port /dev/ttyUSB0`). In
[Software Update → Advanced](docs/gateway_configuration/gateway_configuration.md#firmware-update),
choose the manual binary URL and enter `http://<build-host-LAN-IP>:8000/`. Use OTA for the
rollback tests so the previous slot stays bootable. Leave power connected during the update.
Look for the selected fault and `active` or `inactive` in the `BENCH ONLY` boot message.
The firmware version ends in a test suffix such as `-bench-id-timeout-pwr`. The `-pwr`
ending identifies a power-on-only build. The Git version prefix may be shortened to fit
the 31-byte ESP32 version field.

| `RUUVI_NRF52_FAULT` | Expected behavior on an active boot |
| --- | --- |
| `NONE` (default) | Normal firmware. All fault injection is disabled. |
| `ID_TIMEOUT` | Ignore device IDs even if the UART log shows a valid reply. All three requests time out. |
| `ID_TIMEOUT_NO_BACKUP` | Simulate unavailable rollback only after the UART timeout on a pending image. Expect `Firmware rollback is not possible` and a 30-second wait. The bootloader can still select the real backup after restart. Earlier SWD and flashing failures retain normal rollback. |
| `SWD_INIT` | Fail before SWD initialization. Skip the update hotspot and UART requests. |
| `UPDATE_FAILED` | Open the update hotspot and report a failed nRF52 update even with matching firmware. |
| `NVMC_BUSY` | Read the real flash controller, ignore READY for one second and log `Timed out waiting for nRF52 NVMC READY after 1000 ms`. Then report the same update failure. |
| `FORCE_FLASH` | Erase, program and verify the nRF52 from the current slot on every selected boot, even when its firmware matches. |

`UPDATE_FAILED` and `NVMC_BUSY` require working SWD and skip flash erase and programming.
All modes apply only during startup. The OTA installer still checks the inactive slot normally
and can update the nRF52 if its firmware differs.

To catch the five-second failure report, set a client to reconnect automatically to the
Gateway hotspot and start polling before the test boot. With the default hotspot address,
use the command below and look for `"fw_updating":7` under `extra`. Press Ctrl+C to stop.
The hotspot closes before the recovery decision. If the client reconnects too late, check
the USB timestamps from `Failed to update nRF52 firmware` to the rollback or restart message.

```bash
while sleep 1; do curl --silent --max-time 1 http://10.10.0.1/status.json && echo; done
```

For the simulated failure modes, select the boot to test with `RUUVI_NRF52_FAULT_TRIGGER`.

- **`POWER_ON`** only injects on `ESP_RST_POWERON`. Let the OTA
  software restart succeed and wait for the log marking the new slot valid. Power-cycle the
  Gateway. Verify `VALID`, no normal network services and a 30-second wait after the failure.
  The software restart should show `inactive` and restore service in the same slot with saved settings.
- **`ALWAYS`** (default) also injects on the first OTA boot.
  Verify `PENDING_VERIFY`, then `Attempting firmware rollback` without the 30-second wait
  when a backup is available. The failed boot must never mark the new slot valid. Check that
  the previous slot resumes normal operation. Use `ID_TIMEOUT_NO_BACKUP` to test the fallback.

#### Reflashing the nRF52 on every boot

**This test really erases and rewrites the nRF52.** Use stable power, allow each flash to
finish and limit the number of restarts to avoid unnecessary flash wear.

```bash
source ~/esp-idf-env.sh
out=/tmp/ruuvi-1715-force-flash
RUUVI_NRF52_BENCH=1 idf.py -B "$out" -D RUUVI_NRF52_FAULT=FORCE_FLASH \
    -D RUUVI_NRF52_FAULT_TRIGGER=ALWAYS reconfigure build
```

Serve the same three binaries from this build using the OTA procedure above. Verify
`-bench-force-flash` in the ESP32 version. Watch the USB log for `forcing nRF52 flash on boot`,
`Erasing flash memory`, segment writes and `nRF52 firmware has been successfully updated`.
Expect the update hotspot, the five-second result window and normal startup after the device ID
arrives. Restart again to verify the same firmware is written a second time.

On a selected boot, `FORCE_FLASH` skips the installed version and digest checks. Flash
readback, post-write version handling and OTA rollback rules still apply. Select `POWER_ON`
to reflash only on cold boots.

During OTA installation the updater always compares the installed version and digest,
even on a Gateway running `FORCE_FLASH`. A matching image is skipped and a different image
is programmed normally. Both startup and OTA installation reject a firmware manifest with
no segments or any zero-length segment before erasing the nRF52.

#### Returning to normal firmware

CMake caches the mode and trigger per build directory. When running `idf.py` or Ninja directly,
each bench build requires the command-local `RUUVI_NRF52_BENCH=1` opt-in. Leave it unset
in your shell. The release script and both firmware CI workflows set `RUUVI_RELEASE_BUILD=ON`, which
rejects all bench modes even with the opt-in.

Install a normal image from a fresh build directory or clear the cached selection and rebuild.

```bash
idf.py -B "$out" -D RUUVI_NRF52_FAULT=NONE -D RUUVI_NRF52_FAULT_TRIGGER=ALWAYS reconfigure build
```

Check that the firmware version has no `-bench-` suffix and the boot log has no `BENCH ONLY`
message. A matching nRF52 image should now be skipped.

The mode and trigger are read-only build settings. Every build compiles the same C
code so the compiler checks all fault paths. With `NONE`, the compiler and linker
can discard the unused paths and bench messages. Changing the mode requires a rebuild.

The original host suites use `NONE`. The `_faults` variants exercise simulated failures.
`test_nrf52fw_force_flash` and `test_nrf52fw_force_flash_power_on` link the real
fault selector and firmware updater with the `ALWAYS` and `POWER_ON` triggers,
respectively. They simulate cold boots and software restarts and check that OTA
installation still compares the installed firmware. Run all variants after building
the host tests.

```bash
ctest --test-dir tests/cmake-build-unit-tests -R '^test_(nrf52fw|nrf52swd|ruuvi_gateway_main)' --output-on-failure
```

### Creating a custom default gateway configuration

1. Create copy of "gw_cfg_default" folder, modify gw_cfg_default.json as you require.
2. Execute command to generate binary gw_cfg_def.bin:
```shell
python ./scripts/nvs_partition_gen.py generate gw_cfg_def_partition.csv gw_cfg_def.bin 0x40000
```

### Reproducible build

All binaries, except the bootloader, are reproducible.
This means that they are independent of the project path, ESP_IDF toolkit path or compilation
date/time.

But to remove absolute paths you need to use small workaround:
```shell
idf.py build
touch CMakeLists.txt
idf.py build
```

## Testing

The repository contains two independent host-side test projects:

- [`tests/`](tests/) contains C/C++ firmware unit tests built with CMake, Google Test, and the POSIX
  FreeRTOS simulator. See [`tests/AGENTS.md`](tests/AGENTS.md) for detailed contributor and agent
  instructions.
- [`cra/303645/tests/`](cra/303645/tests/) contains Python 3.8 CRA live-DUT functional-test
  automation and deterministic offline tests of that automation. See its
  [`README.md`](cra/303645/tests/README.md) for setup and commands and
  [`AGENTS.md`](cra/303645/tests/AGENTS.md) for contributor and AI-agent rules. Shared Python
  infrastructure is documented in [`lib/README.md`](cra/303645/tests/lib/README.md).

The [CRA Python tests workflow](.github/workflows/cra-python-tests.yml) runs the shared-library
unit suite with a 95% branch-aware coverage gate and every `cra/303645/tests/test_test_*.py` module.
A separate job runs the
[offline bench service checks](integration_tests/bench_service.md#check-the-files-without-installing).
Live-DUT scripts and installed-service checks run manually on a dedicated bench.

# CH340 drivers installation

The Ruuvi Gateway contains a USB-to-Serial converter **CH340**, so to communicate with it, you 
need drivers for this chip.
All modern operating systems already support the **CH340** USB-to-serial converter, but if you have
problems you can try installing the manufacturer's drivers (or a patched version).

The CH340 is made by [WCH](http://www.wch-ic.com). You can find the latest version of their 
drivers in their [English translated website](http://www.wch-ic.com/downloads/CH341SER_ZIP.html) 
or in their [website in Mandarin](http://www.wch.cn/downloads/CH341SER_ZIP.html).

If you have the older CH340 drivers installed, you may need to update them. The following sections
provide instructions on how to do this for each of the operating systems tested.

## CH340 drivers installation for Windows

Disconnect Ruuvi Gateway from USB port before installing driver.

Download and execute **CH341SER.EXE** 
from the [link](http://www.wch-ic.com/downloads/CH341SER_ZIP.html).

![ch340-win_uninstall-install](docs/readme_images/ch340-win_uninstall-install.png)

Click the "**Uninstall**" button first. Then click on the "**Install**" button.

Connect Ruuvi Gateway to USB port and check that it enumerates to a COM port.
Open the device manager, then find and open the "Ports (COM & LPT)" tree.
The Ruuvi Gateway should show up as "USB-SERIAL CH340 (COM##)".
Depending on your computer, the COM port may show up as a different number.

![windows_device_manager_com_port_ch340](docs/readme_images/windows_device_manager_com_port_ch340.jpg)

## CH340 drivers installation for Mac OS X

**Warning**: If you have a **Mac OS X v10.12+** (i.e. **High Sierra**, **Mojave**), your computer
may restart as soon as you insert the Ruuvi Gateway to your computer.
It's recommended to uninstall the old drivers first and follow these directions below before
connecting the Ruuvi Gateway to your COM port.
If you observe this issue, you will need to unplug the Ruuvi Gateway from your USB port,
restart the computer, and follow the steps below to reinstall the latest drivers.

Open the **Terminal** and do the following:
You'll need to move to the directory where the *.kext files are stored.
* For Mac OSX v10.9+, you will need to use this command:
```shell
cd /Library/Extensions
```
* For Mac OSX v10.8 and below, you will need to use this command:
```shell
cd /System/Library/Extensions
```

To check to see if the CH340 driver is in the correct path, use the following command to list the contents of the folder.
```shell
ls
```

To look for CH340 driver files (i.e. usb.kext or usbserial.kext) in the path, you could use the following command.
```shell
ls | grep usb
```

You should see something similar to the output below after using the commands:
![mac-osx-command-line-ch340-list-kext](docs/readme_images/mac-osx-command-line-ch340-list-kext.jpeg)

Once you have found the file in the path, you will need to run each of the following commands in the
Terminal to remove the old CH340 drivers. In this case there was only the **usbserial.kext** file,
but there is no harm in running both commands. Make sure you have administrator privileges to ensure
that the drivers are removed.

```shell
sudo rm -rf /Library/Extensions/usb.kext
sudo rm -rf /Library/Extensions/usbserial.kext
``` 

Check if the old drivers were removed in the paths by using the `ls` command:
```shell
ls
```

![mac-osx-command-line-ch340-list-kext-removed](docs/readme_images/mac-osx-command-line-ch340-list-kext-removed.jpg)

[Download](http://www.wch-ic.com/downloads/CH341SER_MAC_ZIP.html) and extract the folder **CH341SER_MAC_ZIP**.

Then, open the "*.pkg" file from the unzipped folder and follow the instructions. You'll need to
restart your computer for the changes to take effect.

![ch340-macosx_pkg_install](docs/readme_images/ch340-macosx_pkg_install.png)

**Note**: Depending on your settings, you may need to adjust your Security & Privacy settings to
allow the CH340 drivers to function. A window may pop up indicating that the drivers have been block
as shown in the image below.

![mac-osx-system-extension-blocked-ch340](docs/readme_images/mac-osx-system-extension-blocked-ch340.jpeg)

If you receive a window that indicates that the system extension is blocked, you'll need to open a
search with Spotlight by pressing ⌘ (**Command**) + **Space Bar**. Type **Security & Privacy** and
click on the "**Allow**" button to enable the CH340 drivers.

![mac-osx-allow-install-ch340-drivers-security-privacy](docs/readme_images/mac-osx-allow-install-ch340-drivers-security-privacy.jpeg)

To verify that your driver is working, you should see a difference in the following pictures 
after plugging the Ruuvi Gateway to a USB port.

Open Terminal and run the following command:
```shell
ls /dev/cu* 
```

A list of devices connected to your Mac's COM ports will be displayed as a result. Assuming that the
Ruuvi Gateway is not connected to your computer, you should see something similar to the image 
below.

![mac-osx-terminal-com](docs/readme_images/mac-osx-terminal-com.jpg)

Connect the Ruuvi Gateway to one of your Mac's COM ports. 
Check for the following changes. 
The Ruuvi Gateway should show up as **/dev/cu.wchusbserial####**.
Depending on your computer, the COM port may show up as a different number.

![mac-osx-terminal-com-ch340](docs/readme_images/mac-osx-terminal-com-ch340.jpg)

## CH340 drivers installation for Linux

Most modern Linux distributions already include the CH340 driver and to get the latest version,
simply run a system update:

```shell
sudo apt-get update
sudo apt-get upgrade
```

For the Linux distributions that don't have the CH340 driver, 
you can download and install the driver from 
the [manufacturer's website](http://www.wch-ic.com/downloads/CH341SER_LINUX_ZIP.html).

**Note**: There are some reported cases of serial communication failure when using the factory 
drivers in Linux.

It is strongly recommended that you install the patched drivers from 
[GITHUB CH340 Linux patched drivers](https://github.com/juliagoda/CH341SER).

* Plug and unplug your Ruuvi Gateway from the USB port
* Type `dmesg` to see what has happened. The expected output (shows "ch341") should have the
  following in the recent log:
```text
[  xxx] ch341-uart ttyUSB0: ch341-uart converter now disconnected from ttyUSB0
[  xxx] ch341 3-2:1.0: device disconnected
```
* Unpack the archive with the patched driver
* `cd` into the directory where the files are saved
* `make clean`
* `make`
* `sudo make load`
* `sudo rmmod ch341` to uninstall the broken driver
* `lsmod | grep ch34` to list what modules are currently installed
* Plug and unplug your Ruuvi Gateway again on the USB port
* `dmesg` and check the output (should show "ch34x" now):
```text
[  xxx] ch34x ttyUSB0: ch34x converter now disconnected from ttyUSB0
[  xxx] ch34x 3-2:1.0: device disconnected
```

To verify that your driver is working, you should see a difference in the following command output
before and after plugging the Ruuvi Gateway to a USB port.

Open **Terminal**, then run the following command:
```shell
ls /dev/ttyUSB*
```
A list of devices connected to your COM ports will be displayed as a result. The Ruuvi Gateway
should show up as /dev/ttyUSB*. Depending on your computer, the COM port may show up as
a different number.

**Note**: Depending on your root permissions, you may need to configure the serial port with the 
following two commands. 
Make sure to adjust the **$username** with respect to the user ID that is currently logged in 
(depending on your computer, the **/dev/ttyUSB0** may be different).

```shell
sudo usermod -a -G dialout $username 
sudo chmod a+rw /dev/ttyUSB0
```
