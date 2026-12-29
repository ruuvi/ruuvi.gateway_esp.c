cmake_minimum_required(VERSION 3.22)

project(ruuvi_gateway_esp-test-ruuvi_gateway_main)
set(ProjectId ruuvi_gateway_esp-test-ruuvi_gateway_main)

add_executable(${ProjectId}
        test_ruuvi_gateway_main.cpp
        ${RUUVI_GW_SRC}/ruuvi_gateway_main.c
        ${RUUVI_GW_SRC}/ruuvi_device_id.c
        ${RUUVI_GW_SRC}/ruuvi_device_id.h
        ${RUUVI_GW_SRC}/nrf52_fw_ver.c
        ${RUUVI_GW_SRC}/gw_cfg.c
        ${RUUVI_GW_SRC}/gw_cfg_cmp.c
        ${RUUVI_GW_SRC}/gw_cfg_default.c
        ${RUUVI_ESP_WRAPPERS}/src/mac_addr.c
        ${RUUVI_ESP_WRAPPERS}/src/str_buf.c
        ${RUUVI_ESP_WRAPPERS}/src/snprintf_with_esp_err_desc.c
        ${WIFI_MANAGER_SRC}/http_server_auth_type.c
        ${WIFI_MANAGER_SRC}/wifiman_config.c
        ${WIFI_MANAGER_SRC}/wifi_manager_default_config.c
        ${WIFI_MANAGER_SRC}/wifiman_md5.c
        ${COMPONENTS}/mbedtls/mbedtls/library/md5.c
        ${COMPONENTS}/mbedtls/mbedtls/library/platform_util.c
        $ENV{IDF_PATH}/components/nghttp/port/http_parser.c
)

set_target_properties(${ProjectId} PROPERTIES C_STANDARD 11 CXX_STANDARD 17)

target_include_directories(${ProjectId} PRIVATE
        ${RUUVI_GW_SRC}
        ${CMAKE_CURRENT_SOURCE_DIR}
        ${WIFI_MANAGER_INC}
        ${RUUVI_JSON_STREAM_GEN_INC}
        ${COMPONENTS}/tcp_transport/include
        ${COMPONENTS}/esp-tls
        ${COMPONENTS}/mbedtls/mbedtls/include
        ${COMPONENTS}/mbedtls/mbedtls/library
        ${COMPONENTS}/ruuvi.boards.c
        ${COMPONENTS}/ruuvi.comm_tester.c/src/lib
        ${COMPONENTS}/ruuvi.comm_tester.c/components/ruuvi.endpoints.c/src
        ${COMPONENTS}/esp_http_client/include
        ${COMPONENTS}/nvs_flash/include
        ${COMPONENTS}/bootloader_support/include
        ../include
        ../test_leds
        $ENV{IDF_PATH}/components/esp_common/include
        $ENV{IDF_PATH}/components/esp_wifi/include
        $ENV{IDF_PATH}/components/esp_event/include
        $ENV{IDF_PATH}/components/heap/include
        $ENV{IDF_PATH}/components/json/cJSON
        $ENV{IDF_PATH}/components/app_update/include
        $ENV{IDF_PATH}/components/spi_flash/include
        $ENV{IDF_PATH}/components/nghttp/port/include
)

target_compile_definitions(${ProjectId} PRIVATE
        RUUVI_TESTS_RUUVI_GATEWAY_MAIN=1
        BOARD_RUUVIGW_ESP
        sniprintf=snprintf
)

target_compile_options(${ProjectId} PRIVATE -g3 --coverage -ffunction-sections)
target_link_options(${ProjectId} PRIVATE --coverage -Wl,--gc-sections)
target_link_libraries(${ProjectId} gtest_main gcov ruuvi_esp_wrappers-common_test_funcs)
