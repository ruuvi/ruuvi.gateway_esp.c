cmake_minimum_required(VERSION 3.22)

project(ruuvi_gateway_esp-test-nrf52fw)

foreach(ProjectId IN ITEMS ${PROJECT_NAME} ${PROJECT_NAME}-faults
        ${PROJECT_NAME}-force_flash ${PROJECT_NAME}-force_flash_power_on)
    add_executable(${ProjectId}
            test_nrf52fw.cpp
            crc.cpp
            ${RUUVI_GW_SRC}/nrf52fw.c
            ${RUUVI_GW_SRC}/nrf52fw.h
            ${RUUVI_GW_SRC}/nrf52fw_info_txt.c
            ${RUUVI_GW_SRC}/nrf52fw_info_txt.h
            ${RUUVI_GW_SRC}/nrf52_fw_ver.c
            ${RUUVI_GW_SRC}/nrf52_fw_ver.h
            ${RUUVI_GW_SRC}/flashfatfs.c
            ${RUUVI_GW_SRC}/flashfatfs.h
            ${RUUVI_ESP_WRAPPERS}/src/os_str.c
            ${RUUVI_ESP_WRAPPERS_INC}/os_str.h
            ${COMPONENTS}/mbedtls/mbedtls/library/sha256.c
            ${COMPONENTS}/mbedtls/mbedtls/include/mbedtls/sha256.h
            ${COMPONENTS}/mbedtls/mbedtls/library/platform_util.c
            ${COMPONENTS}/mbedtls/mbedtls/include/mbedtls/platform_util.h
            $ENV{IDF_PATH}/components/esp_common/src/esp_err_to_name.c
    )

    set_target_properties(${ProjectId} PROPERTIES
            C_STANDARD 11
            CXX_STANDARD 17
    )

    target_include_directories(${ProjectId} PUBLIC
            ${gtest_SOURCE_DIR}/include
            ${gtest_SOURCE_DIR}
            ${RUUVI_GW_SRC}
            include
            ../include
            ${WIFI_MANAGER_INC}
            ${CMAKE_CURRENT_SOURCE_DIR}
            ${COMPONENTS}/mbedtls/mbedtls/include
            $ENV{IDF_PATH}/components/esp_rom/include
            $ENV{IDF_PATH}/components/esp_wifi/include
            $ENV{IDF_PATH}/components/esp_common/include
            $ENV{IDF_PATH}/components/esp_event/include
    )

    target_compile_definitions(${ProjectId} PUBLIC
            RUUVI_TESTS_NRF52FW=1
            GW_NRF_PARTITION="fatfs_nrf52"
    )

    target_compile_options(${ProjectId} PUBLIC
            -g3
            -ggdb
            -fprofile-arcs
            -ftest-coverage
            --coverage
    )

    # CMake has a target_link_options starting from version 3.13
    #target_link_options(${ProjectId} PUBLIC
    #        --coverage
    #)

    target_link_libraries(${ProjectId}
            gtest
            gtest_main
            gcov
            ruuvi_esp_wrappers
            ruuvi_esp_wrappers-common_test_funcs
            --coverage
    )
endforeach()

# Only the original suites use the per-test selector stub. The FORCE_FLASH
# executables link exactly the same selector and updater as the Gateway.
foreach(ProjectId IN ITEMS ${PROJECT_NAME} ${PROJECT_NAME}-faults)
    target_link_options(${ProjectId} PRIVATE -Wl,--wrap=nrf52_boot_fault)
    target_compile_definitions(${ProjectId} PRIVATE RUUVI_NRF52_FAULT_POWER_ON_ONLY=0)
endforeach()
target_compile_definitions(${PROJECT_NAME} PRIVATE RUUVI_NRF52_FAULT=NRF52_FAULT_NONE)
target_compile_definitions(${PROJECT_NAME}-faults PRIVATE
        RUUVI_NRF52_FAULT=NRF52_FAULT_NVMC_BUSY
)

foreach(ProjectId IN ITEMS ${PROJECT_NAME}-force_flash ${PROJECT_NAME}-force_flash_power_on)
    target_sources(${ProjectId} PRIVATE ${RUUVI_GW_SRC}/nrf52_boot_fault.c)
    target_compile_definitions(${ProjectId} PRIVATE RUUVI_NRF52_FAULT=NRF52_FAULT_FORCE_FLASH)
endforeach()
target_compile_definitions(${PROJECT_NAME}-force_flash PRIVATE RUUVI_NRF52_FAULT_POWER_ON_ONLY=0)
target_compile_definitions(${PROJECT_NAME}-force_flash_power_on PRIVATE RUUVI_NRF52_FAULT_POWER_ON_ONLY=1)
