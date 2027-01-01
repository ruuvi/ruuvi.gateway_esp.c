cmake_minimum_required(VERSION 3.22)

project(ruuvi_gateway_esp-test-mqtt_client)
set(ProjectId ruuvi_gateway_esp-test-mqtt_client)
set(MQTT_SRC ${COMPONENTS}/mqtt/esp-mqtt)
set(IDF_COMPONENTS $ENV{IDF_PATH}/components)

add_executable(${ProjectId}
        test_mqtt_client.cpp
        ../test_esp_http_client/tcp_transport_stub.c
        ${MQTT_SRC}/mqtt_client.c
        ${MQTT_SRC}/lib/mqtt_msg.c
        ${MQTT_SRC}/lib/mqtt_outbox.c
        ${COMPONENTS}/tcp_transport/transport.c
        ${COMPONENTS}/esp_common/src/esp_err_to_name.c
        ${IDF_COMPONENTS}/nghttp/port/http_parser.c
)

set_target_properties(${ProjectId} PROPERTIES C_STANDARD 11 CXX_STANDARD 17)
target_include_directories(${ProjectId} PRIVATE
        ${CMAKE_CURRENT_SOURCE_DIR}
        ${MQTT_SRC}/include
        ${MQTT_SRC}/lib/include
        ${COMPONENTS}/tcp_transport/include
        ${COMPONENTS}/tcp_transport/private_include
        ${COMPONENTS}/mbedtls/mbedtls/include
        ${COMPONENTS}/esp-tls
        ${IDF_COMPONENTS}/log/include
        ${IDF_COMPONENTS}/esp_common/include
        ${IDF_COMPONENTS}/esp_event/include
        ${IDF_COMPONENTS}/esp_rom/include
        ${IDF_COMPONENTS}/nghttp/port/include
        ${IDF_COMPONENTS}/esp_wifi/include
        ${IDF_COMPONENTS}/tcpip_adapter/include
        ${IDF_COMPONENTS}/lwip/include/apps
        ${IDF_COMPONENTS}/soc/include
        ../include
        ../test_esp_http_client
)
target_compile_options(${ProjectId} PRIVATE -g3 --coverage
        "$<$<COMPILE_LANGUAGE:C>:-include;platform_esp32_idf.h>")
target_link_options(${ProjectId} PRIVATE --coverage "-Wl,--wrap=esp_transport_close")
target_link_libraries(${ProjectId} gtest_main gcov ruuvi_esp_wrappers ruuvi_esp_wrappers-common_test_funcs)
