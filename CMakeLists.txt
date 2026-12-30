# The following lines of boilerplate have to be in your project's CMakeLists
# in this exact order for cmake to work correctly
cmake_minimum_required(VERSION 3.22)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

set(FATFS_GWUI_IMG ${CMAKE_BINARY_DIR}/fatfs_gwui.bin)
set(GWUI_UNSIGNED "${FATFS_GWUI_IMG}")
set(GWUI_SIGNED   "${GWUI_UNSIGNED}.signed")
set(GWUI_SIGNATURE "${GWUI_UNSIGNED}.signature")

set(FATFS_NRF52_IMG ${CMAKE_BINARY_DIR}/fatfs_nrf52.bin)
set(NRF52_UNSIGNED "${FATFS_NRF52_IMG}")
set(NRF52_SIGNED   "${NRF52_UNSIGNED}.signed")
set(NRF52_SIGNATURE "${NRF52_UNSIGNED}.signature")
set(NRF52_FATFS_WL_AREA ${CMAKE_BINARY_DIR}/fatfs_nrf52_wl_area.bin)

add_compile_definitions(RI_ADV_EXTENDED_ENABLED=1 RI_COMM_BLE_PAYLOAD_MAX_LENGTH=48)

set(CMAKE_C_FLAGS "${CMAKE_C_FLAGS} -ffile-prefix-map=${CMAKE_SOURCE_DIR}=.")
set(CMAKE_C_FLAGS "${CMAKE_C_FLAGS} -ffile-prefix-map=$ENV{IDF_PATH}=IDF")
set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -ffile-prefix-map=${CMAKE_SOURCE_DIR}=.")
set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -ffile-prefix-map=$ENV{IDF_PATH}=IDF")

set(EXPECTED_IDF_VERSION v4.2.5)

# ==============================================================================
# nRF52 Firmware Configuration
# ==============================================================================

set(RUUVI_NRF52_FW_VERSION "v2.0.0")

# Define which nRF52 firmware to use:
set(RUUVI_NRF52_FW_CONFIG "Prod-RuuviGateway")
#set(RUUVI_NRF52_FW_CONFIG "Dev-RuuviGateway")
#set(RUUVI_NRF52_FW_CONFIG "Dev-nRF52840-DK")
#set(RUUVI_NRF52_FW_CONFIG "Dev-nRF52-DK")

# Configure firmware URL based on selected configuration
if(RUUVI_NRF52_FW_CONFIG STREQUAL "Prod-RuuviGateway")
    set(RUUVI_NRF52_FW_TARGET "ruuvigw_nrf")
    set(RUUVI_NRF52_FW_URL "https://github.com/ruuvi/ruuvi.gateway_nrf.c/releases/download/${RUUVI_NRF52_FW_VERSION}/${RUUVI_NRF52_FW_TARGET}_armgcc_ruuvigw_release_${RUUVI_NRF52_FW_VERSION}_full.hex")
    message(STATUS "nRF52 FW URL: ${RUUVI_NRF52_FW_URL}")
else()
    set(RUUVI_NRF52_FW_BASE_DIR "${CMAKE_SOURCE_DIR}/../ruuvi.gateway_nrf.c/src")
    message(STATUS "nRF52 FW base dir: ${RUUVI_NRF52_FW_BASE_DIR}")

    if(RUUVI_NRF52_FW_CONFIG STREQUAL "Dev-RuuviGateway")
        set(RUUVI_NRF52_FW_TARGET "ruuvigw_nrf")
        message(STATUS "nRF52 FW: Development - Ruuvi Gateway (local)")
    elseif(RUUVI_NRF52_FW_CONFIG STREQUAL "Dev-nRF52840-DK")
        set(RUUVI_NRF52_FW_TARGET "pca10059")
        message(STATUS "nRF52 FW: Development - nRF52840 DK (local)")
    elseif(RUUVI_NRF52_FW_CONFIG STREQUAL "Dev-nRF52-DK")
        set(RUUVI_NRF52_FW_TARGET "pca10040")
        message(STATUS "nRF52 FW: Development - nRF52 DK (local)")
    else()
        message(FATAL_ERROR "Invalid RUUVI_NRF52_FW_CONFIG value: ${RUUVI_NRF52_FW_CONFIG}")
    endif()
endif()

# ==============================================================================

set(EXTRA_COMPONENT_DIRS
        ${CMAKE_SOURCE_DIR}/components/ruuvi.comm_tester.c/components
)

set(EXCLUDE_COMPONENTS "nghttp2" "openssl" "libsodium" "coap" "protocomm" "freemodbus")

include(ExternalProject)

ExternalProject_Add(gw_cfg_default
        PREFIX gw_cfg_default
        SOURCE_DIR ${CMAKE_SOURCE_DIR}/gw_cfg_default
        BINARY_DIR ${CMAKE_BINARY_DIR}/gw_cfg_default
        BUILD_BYPRODUCTS ${CMAKE_BINARY_DIR}/gw_cfg_default/gw_cfg_default
        INSTALL_COMMAND ""
        BUILD_ALWAYS 1
)

# Run the gw_cfg_default generator after it is built and capture its stdout
# into gw_cfg_default/gw_cfg_default_gen.json so that users can compare the
# hardcoded defaults with gw_cfg_default.json.
set(GW_CFG_DEFAULT_GEN_JSON ${CMAKE_SOURCE_DIR}/gw_cfg_default/gw_cfg_default_gen.json)
set(GW_CFG_DEFAULT_GEN_UI_JSON ${CMAKE_SOURCE_DIR}/gw_cfg_default/gw_cfg_default_gen_ui.json)
ExternalProject_Add_Step(gw_cfg_default generate_default_json
        COMMAND ${CMAKE_COMMAND}
            -DGW_CFG_DEFAULT_EXE=${CMAKE_BINARY_DIR}/gw_cfg_default/gw_cfg_default
            -DGW_CFG_DEFAULT_OUT=${GW_CFG_DEFAULT_GEN_JSON}
            -P ${CMAKE_SOURCE_DIR}/gw_cfg_default/run_and_capture.cmake
        DEPENDEES build
        BYPRODUCTS ${GW_CFG_DEFAULT_GEN_JSON}
        ALWAYS 1
        COMMENT "Generating gw_cfg_default_gen.json from gw_cfg_default executable"
)
ExternalProject_Add_Step(gw_cfg_default generate_default_ui_json
        COMMAND ${CMAKE_COMMAND}
            -DGW_CFG_DEFAULT_EXE=${CMAKE_BINARY_DIR}/gw_cfg_default/gw_cfg_default
            -DGW_CFG_DEFAULT_OUT=${GW_CFG_DEFAULT_GEN_UI_JSON}
            -DGW_CFG_DEFAULT_ARGS=--generate_for_ui_client
            -DGW_CFG_DEFAULT_NORMALIZE_RUNTIME_FIELDS=OFF
            -P ${CMAKE_SOURCE_DIR}/gw_cfg_default/run_and_capture.cmake
        DEPENDEES build
        BYPRODUCTS ${GW_CFG_DEFAULT_GEN_UI_JSON}
        ALWAYS 1
        COMMENT "Generating gw_cfg_default_gen_ui.json from gw_cfg_default executable"
)

set(GW_GWUI_PARTITION fatfs_gwui)
file(STRINGS "partitions.csv" PARTITIONS_CSV)
string(REGEX MATCH "${GW_GWUI_PARTITION}, *data, *fat, *(0x[0-9a-fA-F]+), *([x0-9a-fA-F]+)," PARTITION_FATFS_GWUI ${PARTITIONS_CSV})
if("${PARTITION_FATFS_GWUI}" STREQUAL "")
    message(FATAL_ERROR "Can't find 'fatfs_gwui' partition in partitions.csv")
endif()
set(FATFS_GWUI_ADDR ${CMAKE_MATCH_1})
set(FATFS_GWUI_SIZE ${CMAKE_MATCH_2})

set(GW_NRF_PARTITION fatfs_nrf52)
file(STRINGS "partitions.csv" PARTITIONS_CSV)
string(REGEX MATCH "${GW_NRF_PARTITION}, *data, *fat, *(0x[0-9a-fA-F]+), *([x0-9a-fA-F]+)," PARTITION_FATFS_NRF52 ${PARTITIONS_CSV})
if("${PARTITION_FATFS_NRF52}" STREQUAL "")
    message(FATAL_ERROR "Can't find 'fatfs_nrf52' partition in partitions.csv")
endif()
set(FATFS_NRF52_ADDR ${CMAKE_MATCH_1})
set(FATFS_NRF52_SIZE ${CMAKE_MATCH_2})

set(GW_CFG_PARTITION gw_cfg_def)
file(STRINGS "partitions.csv" PARTITIONS_CSV)
string(REGEX MATCH "${GW_CFG_PARTITION}, *data, *nvs, *(0x[0-9a-fA-F]+), *([x0-9a-fA-F]+)," PARTITION_GW_CFG_DEF ${PARTITIONS_CSV})
if("${PARTITION_GW_CFG_DEF}" STREQUAL "")
    message(FATAL_ERROR "Can't find 'gw_cfg_def' partition in partitions.csv")
endif()
set(GW_CFG_DEF_ADDR ${CMAKE_MATCH_1})
set(GW_CFG_DEF_SIZE ${CMAKE_MATCH_2})

execute_process (
        COMMAND bash -c "git describe --always --tags --dirty"
        WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}"
        OUTPUT_VARIABLE PROJECT_VER
        OUTPUT_STRIP_TRAILING_WHITESPACE
)

# Select the bench version before ESP-IDF embeds PROJECT_VER in the application descriptor.
option(RUUVI_RELEASE_BUILD "Reject hardware test images in release builds" OFF)
set(RUUVI_NRF52_FAULT "NONE" CACHE STRING "Select an nRF52 startup test on a bench Gateway")
set(RUUVI_NRF52_FAULT_TRIGGER "ALWAYS" CACHE STRING "Boot type on which to run the nRF52 test")
set(nrf52_faults NONE ID_TIMEOUT ID_TIMEOUT_NO_BACKUP SWD_INIT NVMC_BUSY UPDATE_FAILED FORCE_FLASH)
set(nrf52_triggers ALWAYS POWER_ON)
set_property(CACHE RUUVI_NRF52_FAULT PROPERTY STRINGS ${nrf52_faults})
set_property(CACHE RUUVI_NRF52_FAULT_TRIGGER PROPERTY STRINGS ${nrf52_triggers})
if(NOT RUUVI_NRF52_FAULT IN_LIST nrf52_faults)
    message(FATAL_ERROR "Invalid RUUVI_NRF52_FAULT '${RUUVI_NRF52_FAULT}'. Choose from ${nrf52_faults}")
endif()
if(NOT RUUVI_NRF52_FAULT_TRIGGER IN_LIST nrf52_triggers)
    message(FATAL_ERROR "Invalid RUUVI_NRF52_FAULT_TRIGGER '${RUUVI_NRF52_FAULT_TRIGGER}'. Choose from ${nrf52_triggers}")
endif()
if(NOT RUUVI_NRF52_FAULT STREQUAL "NONE")
    if(RUUVI_RELEASE_BUILD)
        message(FATAL_ERROR "Release builds require RUUVI_NRF52_FAULT=NONE")
    endif()
    include(scripts/check_nrf52_bench.cmake)
    # The ESP32 version field has 31 usable bytes. Preserve the entire test suffix.
    string(REPLACE "ID_TIMEOUT_NO_BACKUP" "NO_BACKUP" bench_mode "${RUUVI_NRF52_FAULT}")
    string(TOLOWER "${bench_mode}" bench_mode)
    string(REPLACE "_" "-" bench_suffix "-bench-${bench_mode}")
    if(RUUVI_NRF52_FAULT_TRIGGER STREQUAL "POWER_ON")
        string(APPEND bench_suffix "-pwr")
    endif()
    string(LENGTH "${bench_suffix}" suffix_length)
    math(EXPR prefix_length "31 - ${suffix_length}")
    string(SUBSTRING "${PROJECT_VER}" 0 ${prefix_length} PROJECT_VER)
    string(APPEND PROJECT_VER "${bench_suffix}")
    message(WARNING "BENCH ONLY - nRF52 test ${RUUVI_NRF52_FAULT} (${RUUVI_NRF52_FAULT_TRIGGER}). Do not release this image.")
endif()
message("Project version: ${PROJECT_VER}")

execute_process (
        COMMAND bash -c "cd $ENV{IDF_PATH} && git describe --always --tags --dirty --match ${EXPECTED_IDF_VERSION}*"
        OUTPUT_VARIABLE IDF_VERSION
        OUTPUT_STRIP_TRAILING_WHITESPACE
)

if("${IDF_VERSION}" STREQUAL "${EXPECTED_IDF_VERSION}")
    message("esp-idf version: ${IDF_VERSION}")
elseif("${IDF_VERSION}" STREQUAL "${EXPECTED_IDF_VERSION}-dirty")
    message(WARNING "Expected esp-idf version is ${EXPECTED_IDF_VERSION}, but actual version is ${IDF_VERSION}")
else()
    message(FATAL_ERROR "Expected esp-idf version is ${EXPECTED_IDF_VERSION}, but actual version is ${IDF_VERSION}")
endif()

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(ruuvi_gateway_esp)

add_custom_target(check_json_schemas
        COMMAND ${CMAKE_COMMAND} -E echo "Running Json Schemas checks..."
        COMMAND ${CMAKE_SOURCE_DIR}/schemas/check_schemas.sh
        COMMENT "This target executes checks for Json Schemas."
)

target_compile_definitions(__idf_main PUBLIC
        RUUVI_ESP
        GW_GWUI_PARTITION="${GW_GWUI_PARTITION}"
        GW_NRF_PARTITION="${GW_NRF_PARTITION}"
        GW_CFG_PARTITION="${GW_CFG_PARTITION}"
        BOARD_RUUVIGW_ESP
)

target_compile_definitions(__idf_esp_netif PUBLIC "-DLWIP_DHCP_GET_NTP_SRV=1")
target_compile_definitions(__idf_mqtt PUBLIC "-DCONFIG_MQTT_OUTBOX_MAX_SIZE=4096" "-DCONFIG_MQTT_BUFFER_SIZE=1024" "-DCONFIG_MQTT_TASK_PRIORITY=7")
target_compile_definitions(__idf_esp-tls PUBLIC "-DCONFIG_LWIP_IPV4=1" "-DCONFIG_LWIP_IPV6=0")
target_include_directories(__idf_lwip BEFORE PUBLIC ./include)
# Increase the value of DHCP_OPTIONS_LEN to ensure that the name "ruuvigatewayXXXX.local" fits in the buffer.
target_compile_definitions(__idf_lwip PUBLIC "-DDHCP_OPTIONS_LEN=74")

target_include_directories(__idf_esp_common BEFORE PUBLIC ./components/esp-tls)

target_add_binary_data(${CMAKE_PROJECT_NAME}.elf "partition_table/partition-table.bin" BINARY)
target_add_binary_data(${CMAKE_PROJECT_NAME}.elf "nrf52_sha256/sha256_stub.bin" BINARY)

# Only add if the signature-producing target exists (i.e., signing enabled)
if(TARGET gen_nrf52_signature)
    # Ensure the file path exists at configure time so target_add_binary_data doesn't error
    if(NOT EXISTS "${NRF52_SIGNATURE}")
        file(WRITE "${NRF52_SIGNATURE}" "")
    endif()
    # Tell CMake this file will be generated/updated during the build
    set_source_files_properties("${NRF52_SIGNATURE}" PROPERTIES GENERATED TRUE)

    # Embed the signature as raw binary data into the ELF
    target_add_binary_data(${CMAKE_PROJECT_NAME}.elf "${NRF52_SIGNATURE}" BINARY)
    # Ensure the signature is generated before the ELF is linked
    add_dependencies(${CMAKE_PROJECT_NAME}.elf gen_nrf52_signature)
endif()

# Only add if the signature-producing target exists (i.e., signing enabled)
if(TARGET gen_gwui_signature)
    # Ensure the file path exists at configure time so target_add_binary_data doesn't error
    if(NOT EXISTS "${GWUI_SIGNATURE}")
        file(WRITE "${GWUI_SIGNATURE}" "")
    endif()
    set_source_files_properties("${GWUI_SIGNATURE}" PROPERTIES GENERATED TRUE)

    # Embed the signature as raw binary data into the ELF
    target_add_binary_data(${CMAKE_PROJECT_NAME}.elf "${GWUI_SIGNATURE}" BINARY)
    # Ensure the signature is generated before the ELF is linked
    add_dependencies(${CMAKE_PROJECT_NAME}.elf gen_gwui_signature)
endif()

# Ensure the file path exists at configure time so target_add_binary_data doesn't error
if(NOT EXISTS "${NRF52_FATFS_WL_AREA}")
    file(WRITE "${NRF52_FATFS_WL_AREA}" "")
endif()
# Tell CMake this file will be generated/updated during the build
set_source_files_properties("${NRF52_FATFS_WL_AREA}" PROPERTIES GENERATED TRUE)

# Embed the nrf52_fatfs_wl_area as raw binary data into the ELF
target_add_binary_data(${CMAKE_PROJECT_NAME}.elf "${NRF52_FATFS_WL_AREA}" BINARY)
# Ensure the nrf52_fatfs_wl_area is generated before the ELF is linked
add_dependencies(${CMAKE_PROJECT_NAME}.elf gen_nrf52_fatfs_wl_area)

# Add a post-build command to the project ELF to automatically show memory usage.
idf_build_get_property(idf_path IDF_PATH)
idf_build_get_property(python PYTHON)
add_custom_command(TARGET ${CMAKE_PROJECT_NAME}.elf POST_BUILD
        COMMAND ${python} ${idf_path}/tools/idf_size.py
        --target ${IDF_TARGET}
        ${CMAKE_BINARY_DIR}/${CMAKE_PROJECT_NAME}.map
        WORKING_DIRECTORY ${CMAKE_BINARY_DIR}
        COMMENT "Showing memory usage"
        USES_TERMINAL
)
