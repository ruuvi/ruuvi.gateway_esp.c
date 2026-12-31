cmake_minimum_required(VERSION 3.22)

project(ruuvi_gateway_esp-tests)

add_definitions(
        -DRUUVI_TESTS=1
        -D_GNU_SOURCE
)

set(COMPONENTS ${CMAKE_CURRENT_SOURCE_DIR}/../components)

set(RUUVI_ESP_WRAPPERS ${COMPONENTS}/ruuvi.esp_wrappers.c)
set(RUUVI_ESP_WRAPPERS_INC ${RUUVI_ESP_WRAPPERS}/include)

set(RUUVI_ESP_WRAPPERS_TESTS_COMMON ${RUUVI_ESP_WRAPPERS}/tests/common)
set(RUUVI_ESP_WRAPPERS_TESTS_COMMON_INC ${RUUVI_ESP_WRAPPERS_TESTS_COMMON}/include)

set(RUUVI_JSON_STREAM_GEN ${COMPONENTS}/ruuvi.json_stream_gen.c)
set(RUUVI_JSON_STREAM_GEN_SRC ${RUUVI_JSON_STREAM_GEN}/src)
set(RUUVI_JSON_STREAM_GEN_INC ${RUUVI_JSON_STREAM_GEN}/include)

include_directories(
        ${RUUVI_ESP_WRAPPERS_INC}
        ${RUUVI_ESP_WRAPPERS_TESTS_COMMON_INC}
)

set(RUUVI_GW_SRC ${CMAKE_CURRENT_SOURCE_DIR}/../main)

set(WIFI_MANAGER ${CMAKE_CURRENT_SOURCE_DIR}/../components/esp32-wifi-manager)
set(WIFI_MANAGER_SRC ${WIFI_MANAGER}/src)
set(WIFI_MANAGER_INC ${WIFI_MANAGER}/src/include)

enable_testing()
add_subdirectory(googletest)
add_subdirectory(posix_gcc_simulator)

include_directories(
        "posix_gcc_simulator/FreeRTOS_Posix"
        "posix_gcc_simulator/FreeRTOS_Posix/FreeRTOS_Kernel/include"
        "posix_gcc_simulator/FreeRTOS_Posix/FreeRTOS_Kernel/include/freertos"
        "posix_gcc_simulator/FreeRTOS_Posix/FreeRTOS_Kernel/portable/GCC/Posix"
)

add_subdirectory(${RUUVI_ESP_WRAPPERS} ruuvi.esp_wrappers.c)
add_subdirectory(${RUUVI_ESP_WRAPPERS_TESTS_COMMON} ruuvi.esp_wrappers_tests)

add_subdirectory(esp_simul)

add_subdirectory(lwip)

include_directories(
        "lwip/lwip/src/include"
        "lwip/extra"
        "lwip/lwip/contrib/ports/freertos/include"
        "lwip/lwip/contrib/ports/unix/port/include"
)

add_subdirectory(test_adv_mqtt_cfg_cache)
add_subdirectory(test_adv_mqtt_events)
add_subdirectory(test_adv_mqtt_timers)
add_subdirectory(test_adv_mqtt_task)
add_subdirectory(test_adv_mqtt_signals)
add_subdirectory(test_adv_post_cfg_cache)
add_subdirectory(test_adv_post_events)
add_subdirectory(test_adv_post_green_led)
add_subdirectory(test_adv_post_timers)
add_subdirectory(test_adv_post_statistics)
add_subdirectory(test_adv_post_async_comm)
add_subdirectory(test_adv_post_task)
add_subdirectory(test_adv_post_signals)
add_subdirectory(test_adv_table)
add_subdirectory(test_bin2hex)
add_subdirectory(test_cjson_wrap)
add_subdirectory(test_esp_http_client)
add_subdirectory(test_event_mgr)
add_subdirectory(test_flashfatfs)
add_subdirectory(test_json_ruuvi)
add_subdirectory(test_gw_cfg)
add_subdirectory(test_gw_cfg_blob)
add_subdirectory(test_gw_cfg_default)
add_subdirectory(test_gw_cfg_json)
add_subdirectory(test_gw_cfg_ruuvi_json_generate)
add_subdirectory(test_gw_cfg_storage)
add_subdirectory(test_hmac_sha256)
add_subdirectory(test_http_json)
add_subdirectory(test_http_check_post_advs)
add_subdirectory(test_http_check_post_stat)
add_subdirectory(test_http_post_event_handler)
add_subdirectory(test_http_server_cb)
add_subdirectory(test_leds)
add_subdirectory(test_leds_blinking)
add_subdirectory(test_leds_ctrl)
add_subdirectory(test_leds_ctrl2)
add_subdirectory(test_metrics)
add_subdirectory(test_mqtt_json)
add_subdirectory(test_nrf52fw)
add_subdirectory(test_nrf52swd)
add_subdirectory(test_ruuvi_auth)
add_subdirectory(test_ruuvi_gateway_main)
add_subdirectory(test_ruuvi_nvs)
add_subdirectory(test_http_stream_reader_nvs)
add_subdirectory(test_time_str)
add_subdirectory(test_time_task)
add_subdirectory(test_url_encode)

add_test(NAME test_adv_table
        COMMAND ruuvi_gateway_esp-test-adv_table
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_table>/gtestresults.xml
)

add_test(NAME test_adv_mqtt_cfg_cache
        COMMAND ruuvi_gateway_esp-test-adv_mqtt_cfg_cache
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_mqtt_cfg_cache>/gtestresults.xml
)

add_test(NAME test_adv_mqtt_events
        COMMAND ruuvi_gateway_esp-test-adv_mqtt_events
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_mqtt_events>/gtestresults.xml
)

add_test(NAME test_adv_mqtt_timers
        COMMAND ruuvi_gateway_esp-test-adv_mqtt_timers
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_mqtt_timers>/gtestresults.xml
)

add_test(NAME test_adv_mqtt_task
        COMMAND ruuvi_gateway_esp-test-adv_mqtt_task
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_mqtt_task>/gtestresults.xml
)

add_test(NAME test_adv_mqtt_signals
        COMMAND ruuvi_gateway_esp-test-adv_mqtt_signals
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_mqtt_signals>/gtestresults.xml
)

add_test(NAME test_adv_post_cfg_cache
        COMMAND ruuvi_gateway_esp-test-adv_post_cfg_cache
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_cfg_cache>/gtestresults.xml
)

add_test(NAME test_adv_post_events
        COMMAND ruuvi_gateway_esp-test-adv_post_events
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_events>/gtestresults.xml
)

add_test(NAME test_adv_post_green_led
        COMMAND ruuvi_gateway_esp-test-adv_post_green_led
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_green_led>/gtestresults.xml
)

add_test(NAME test_adv_post_timers
        COMMAND ruuvi_gateway_esp-test-adv_post_timers
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_timers>/gtestresults.xml
)

add_test(NAME test_adv_post_statistics
        COMMAND ruuvi_gateway_esp-test-adv_post_statistics
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_statistics>/gtestresults.xml
)

add_test(NAME test_adv_post_async_comm
        COMMAND ruuvi_gateway_esp-test-adv_post_async_comm
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_async_comm>/gtestresults.xml
)

add_test(NAME test_adv_post_task
        COMMAND ruuvi_gateway_esp-test-adv_post_task
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_task>/gtestresults.xml
)

add_test(NAME test_adv_post_signals
        COMMAND ruuvi_gateway_esp-test-adv_post_signals
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-adv_post_signals>/gtestresults.xml
)

add_test(NAME test_bin2hex
        COMMAND ruuvi_gateway_esp-test-bin2hex
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-bin2hex>/gtestresults.xml
)

add_test(NAME test_cjson_wrap
        COMMAND ruuvi_gateway_esp-test-cjson_wrap
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-cjson_wrap>/gtestresults.xml
)

add_test(NAME test_esp_http_client
        COMMAND ruuvi_gateway_esp-test-esp_http_client
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-esp_http_client>/gtestresults.xml
)

add_test(NAME test_event_mgr
        COMMAND ruuvi_gateway_esp-test-event_mgr
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-event_mgr>/gtestresults.xml
)

add_test(NAME test_flashfatfs
        COMMAND ruuvi_gateway_esp-test-flashfatfs
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-flashfatfs>/gtestresults.xml
)

add_test(NAME test_json_ruuvi
        COMMAND ruuvi_gateway_esp-test-json_ruuvi
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-json_ruuvi>/gtestresults.xml
)

add_test(NAME test_gw_cfg
        COMMAND ruuvi_gateway_esp-test-gw_cfg
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-gw_cfg>/gtestresults.xml
)

add_test(NAME test_gw_cfg_json
        COMMAND ruuvi_gateway_esp-test-gw_cfg_json
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-gw_cfg_json>/gtestresults.xml
)

add_test(NAME test_gw_cfg_blob
        COMMAND ruuvi_gateway_esp-test-gw_cfg_blob
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-gw_cfg_blob>/gtestresults.xml
)

add_test(NAME test_gw_cfg_default
        COMMAND ruuvi_gateway_esp-test-gw_cfg_default
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-gw_cfg_default>/gtestresults.xml
)

add_test(NAME test_gw_cfg_ruuvi_json_generate
        COMMAND ruuvi_gateway_esp-test-gw_cfg_ruuvi_json_generate
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-gw_cfg_ruuvi_json_generate>/gtestresults.xml
)

add_test(NAME test_gw_cfg_storage
        COMMAND ruuvi_gateway_esp-test-gw_cfg_storage
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-gw_cfg_storage>/gtestresults.xml
)

add_test(NAME test_hmac_sha256
        COMMAND ruuvi_gateway_esp-test-hmac_sha256
        --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-hmac_sha256>/gtestresults.xml
)

add_test(NAME test_http_json
        COMMAND ruuvi_gateway_esp-test-http_json
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-http_json>/gtestresults.xml
)

add_test(NAME test_http_check_post_advs
        COMMAND ruuvi_gateway_esp-test-http_check_post_advs
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-http_check_post_advs>/gtestresults.xml
)

add_test(NAME test_http_check_post_stat
        COMMAND ruuvi_gateway_esp-test-http_check_post_stat
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-http_check_post_stat>/gtestresults.xml
)

add_test(NAME test_http_post_event_handler
        COMMAND ruuvi_gateway_esp-test-http_post_event_handler
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-http_post_event_handler>/gtestresults.xml
)

add_test(NAME test_http_server_cb
        COMMAND ruuvi_gateway_esp-test-http_server_cb
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-http_server_cb>/gtestresults.xml
)

add_test(NAME test_leds
        COMMAND ruuvi_gateway_esp-test-leds
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-leds>/gtestresults.xml
)

add_test(NAME test_leds_blinking
        COMMAND ruuvi_gateway_esp-test-leds_blinking
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-leds_blinking>/gtestresults.xml
)

add_test(NAME test_leds_ctrl
        COMMAND ruuvi_gateway_esp-test-leds_ctrl
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-leds_ctrl>/gtestresults.xml
)

add_test(NAME test_leds_ctrl2
        COMMAND ruuvi_gateway_esp-test-leds_ctrl2
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-leds_ctrl2>/gtestresults.xml
)

add_test(NAME test_metrics
        COMMAND ruuvi_gateway_esp-test-metrics
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-metrics>/gtestresults.xml
)

add_test(NAME test_mqtt_json
        COMMAND ruuvi_gateway_esp-test-mqtt_json
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-mqtt_json>/gtestresults.xml
)

add_test(NAME test_nrf52fw
        COMMAND ruuvi_gateway_esp-test-nrf52fw
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-nrf52fw>/gtestresults.xml
)

add_test(NAME test_nrf52swd
        COMMAND ruuvi_gateway_esp-test-nrf52swd
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-nrf52swd>/gtestresults.xml
)

add_test(NAME test_ruuvi_auth
        COMMAND ruuvi_gateway_esp-test-ruuvi_auth
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-ruuvi_auth>/gtestresults.xml
)

add_test(NAME test_ruuvi_gateway_main
        COMMAND ruuvi_gateway_esp-test-ruuvi_gateway_main
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-ruuvi_gateway_main>/gtestresults.xml
)

# Pin each test's expectations independently of the firmware flags in the module CMakeLists.
# The C++ fixtures check them at compile time, before a wrong mode can skip the relevant tests.
function(expect_nrf52_test_config target fault trigger)
    target_compile_definitions(ruuvi_gateway_esp-test-${target} PRIVATE
            $<$<COMPILE_LANGUAGE:CXX>:NRF52_TEST_EXPECTED_FAULT=NRF52_FAULT_${fault}>
            $<$<COMPILE_LANGUAGE:CXX>:NRF52_TEST_EXPECTED_POWER_ON_ONLY=$<STREQUAL:${trigger},POWER_ON>>
            $<$<COMPILE_LANGUAGE:CXX>:NRF52_TEST_EXPECTED_LABEL="${fault}/${trigger}">
    )
endfunction()

expect_nrf52_test_config(nrf52fw NONE ALWAYS)
expect_nrf52_test_config(nrf52fw-faults NVMC_BUSY ALWAYS)
expect_nrf52_test_config(nrf52fw-force_flash FORCE_FLASH ALWAYS)
expect_nrf52_test_config(nrf52fw-force_flash_power_on FORCE_FLASH POWER_ON)
expect_nrf52_test_config(nrf52swd NONE ALWAYS)
expect_nrf52_test_config(nrf52swd-faults NVMC_BUSY ALWAYS)
expect_nrf52_test_config(ruuvi_gateway_main NONE ALWAYS)
expect_nrf52_test_config(ruuvi_gateway_main-faults ID_TIMEOUT_NO_BACKUP POWER_ON)
expect_nrf52_test_config(ruuvi_gateway_main-force_flash FORCE_FLASH ALWAYS)

# Separate executables keep fault injection disabled in the original suites. Use a separate working
# directory as well, since the firmware updater tests create a local mock FAT filesystem.
foreach(module IN ITEMS nrf52fw nrf52swd ruuvi_gateway_main)
    set(fault_target ruuvi_gateway_esp-test-${module}-faults)
    add_test(NAME test_${module}_faults
            COMMAND ${fault_target} --gtest_output=xml:gtestresults-faults.xml
            WORKING_DIRECTORY ${CMAKE_CURRENT_BINARY_DIR}/test_${module}
    )
endforeach()

foreach(variant IN ITEMS force_flash force_flash_power_on)
    # Each updater suite creates and removes its own fs_nrf52 directory.
    set(work_dir "${CMAKE_CURRENT_BINARY_DIR}/test_nrf52fw/${variant}")
    file(MAKE_DIRECTORY "${work_dir}")
    add_test(NAME test_nrf52fw_${variant}
            COMMAND ruuvi_gateway_esp-test-nrf52fw-${variant}
                --gtest_filter=TestNRF52FwForceFlash.*:NRF52FwFixture.*
                --gtest_output=xml:gtestresults.xml
            WORKING_DIRECTORY "${work_dir}"
    )
endforeach()

add_test(NAME test_ruuvi_gateway_main_force_flash
        COMMAND ruuvi_gateway_esp-test-ruuvi_gateway_main-force_flash
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-ruuvi_gateway_main-force_flash>/gtestresults-force-flash.xml
)

add_test(NAME test_ruuvi_nvs
        COMMAND ruuvi_gateway_esp-test-ruuvi_nvs
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-ruuvi_nvs>/gtestresults.xml
)

add_test(NAME test_http_stream_reader_nvs
        COMMAND ruuvi_gateway_esp-test-http_stream_reader_nvs
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-http_stream_reader_nvs>/gtestresults.xml
)

add_test(NAME test_time_str
        COMMAND ruuvi_gateway_esp-test-time_str
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-time_str>/gtestresults.xml
)

add_test(NAME test_time_task
        COMMAND ruuvi_gateway_esp-test-time_task
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-time_task>/gtestresults.xml
)

add_test(NAME test_url_encode
        COMMAND ruuvi_gateway_esp-test-url_encode
            --gtest_output=xml:$<TARGET_FILE_DIR:ruuvi_gateway_esp-test-url_encode>/gtestresults.xml
)

