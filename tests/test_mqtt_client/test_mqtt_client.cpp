#include "gtest/gtest.h"
#include "mqtt_client.h"
#include "tcp_transport_stub.h"
#include "esp_transport_internal.h"
#include "esp_transport_tcp.h"
#include "esp_transport_ws.h"
#include "esp_task_wdt.h"
#include "esp_log_wrapper.hpp"
#include "freertos/event_groups.h"
#include <string>
#include <cerrno>
#include <vector>

// Single-threaded FreeRTOS stand-ins. Starting the client records the entry
// point. Tests can run it synchronously or hold it pending during shutdown.
struct QueueDefinition
{
    int depth = 0;
};

struct EventGroupDef_t
{
    EventBits_t bits = 0;
};

struct tskTaskControlBlock
{
};

namespace
{
struct MqttHost
{
    QueueDefinition                  mutex;
    EventGroupDef_t                  group;
    tskTaskControlBlock              caller;
    tskTaskControlBlock              worker;
    TaskFunction_t                   entry            = nullptr;
    void*                            argument         = nullptr;
    bool                             in_worker        = false;
    bool                             fail_start       = false;
    bool                             subscribed       = true;
    bool                             fail_event_group = false;
    int                              mutexes          = 0;
    int                              groups           = 0;
    int                              loops            = 0;
    int                              stop_after       = 1;
    int                              waits            = 0;
    int                              feeds            = 0;
    int                              closes           = 0;
    int                              connects         = 0;
    int                              port             = 0;
    int                              next_id          = 0;
    int                              next_read        = ERR_TCP_TRANSPORT_CONNECTION_FAILED;
    int                              reads_after_end  = 0;
    std::string                      broker_bytes;
    std::string                      written;
    esp_transport_handle_t           ssl = nullptr;
    esp_transport_ssl_buf_cfg_t      buffers {};
    std::vector<esp_mqtt_event_id_t> events;
    std::vector<int>                 message_ids;
    esp_mqtt_error_codes_t           error {};
    std::string                      data;
    std::vector<int>                 offsets;
    std::vector<int>                 totals;

    void
    run_task()
    {
        ASSERT_NE(nullptr, entry);
        in_worker = true;
        entry(argument);
        in_worker = false;
    }
};
MqttHost host;
} // namespace

extern "C" {
QueueHandle_t
xQueueCreateMutex(uint8_t)
{
    ++host.mutexes;
    return &host.mutex;
}

BaseType_t
xQueueTakeMutexRecursive(QueueHandle_t mutex, TickType_t)
{
    ++mutex->depth;
    return pdTRUE;
}

BaseType_t
xQueueGiveMutexRecursive(QueueHandle_t mutex)
{
    EXPECT_GT(mutex->depth, 0);
    --mutex->depth;
    return pdTRUE;
}

void
vQueueDelete(QueueHandle_t mutex)
{
    EXPECT_EQ(0, mutex->depth);
    --host.mutexes;
}

EventGroupHandle_t
xEventGroupCreate()
{
    if (host.fail_event_group)
    {
        return nullptr;
    }
    ++host.groups;
    host.group.bits = 0;
    return &host.group;
}

void
vEventGroupDelete(EventGroupHandle_t)
{
    --host.groups;
}

EventBits_t
xEventGroupClearBits(EventGroupHandle_t group, EventBits_t bits)
{
    const auto previous = group->bits;
    group->bits &= ~bits;
    return previous;
}

EventBits_t
xEventGroupSetBits(EventGroupHandle_t group, EventBits_t bits)
{
    group->bits |= bits;
    return group->bits;
}

EventBits_t
xEventGroupWaitBits(EventGroupHandle_t group, EventBits_t bits, BaseType_t clear, BaseType_t, TickType_t ticks)
{
    if (ticks == portMAX_DELAY)
    {
        // Simulate the worker signalling startup instead of sleeping.
        EXPECT_NE(nullptr, host.entry);
        group->bits = bits;
    }
    else if (ticks != 0)
    {
        // Each stop wait consumes one simulated second outside the API lock.
        EXPECT_EQ(pdMS_TO_TICKS(1000), ticks);
        EXPECT_EQ(0, host.mutex.depth);
        ++host.waits;
        if (host.waits == host.stop_after)
        {
            group->bits = bits;
        }
    }
    const auto result = group->bits;
    if (clear && (result & bits))
    {
        group->bits &= ~bits;
    }
    return result;
}

BaseType_t
xTaskCreate(
    TaskFunction_t entry,
    const char*,
    configSTACK_DEPTH_TYPE,
    void*         argument,
    UBaseType_t   priority,
    TaskHandle_t* task)
{
    if (host.fail_start)
    {
        return pdFAIL;
    }
    EXPECT_EQ(7U, priority);
    host.entry    = entry;
    host.argument = argument;
    *task         = &host.worker;
    return pdPASS;
}

TaskHandle_t
xTaskGetCurrentTaskHandle()
{
    return host.in_worker ? &host.worker : &host.caller;
}

char*
pcTaskGetName(TaskHandle_t)
{
    static char name[] = "mqtt-test";
    return name;
}

UBaseType_t
uxTaskPriorityGet(TaskHandle_t)
{
    return 7;
}

void
vTaskDelay(TickType_t)
{
}
void
vTaskDelete(TaskHandle_t)
{
}

esp_err_t
esp_task_wdt_status(TaskHandle_t)
{
    return host.subscribed ? ESP_OK : ESP_ERR_NOT_FOUND;
}

esp_err_t
esp_task_wdt_reset()
{
    ++host.feeds;
    return ESP_OK;
}

esp_err_t
esp_event_loop_create(const esp_event_loop_args_t*, esp_event_loop_handle_t* handle)
{
    ++host.loops;
    *handle = &host;
    return ESP_OK;
}

esp_err_t
esp_event_loop_delete(esp_event_loop_handle_t handle)
{
    if (handle != nullptr)
    {
        --host.loops;
    }
    return ESP_OK;
}

esp_err_t
esp_event_post_to(esp_event_loop_handle_t, esp_event_base_t, int32_t, void*, size_t, TickType_t)
{
    return ESP_FAIL;
}
esp_err_t
esp_event_loop_run(esp_event_loop_handle_t, TickType_t)
{
    return ESP_FAIL;
}
esp_err_t
esp_event_handler_register_with(esp_event_loop_handle_t, esp_event_base_t, int32_t, esp_event_handler_t, void*)
{
    return ESP_FAIL;
}

char*
platform_create_id_string()
{
    return strdup("test-client");
}

int
platform_random(int)
{
    return ++host.next_id;
}

long long
platform_tick_get_ms()
{
    return 100;
}

int __real_esp_transport_close(esp_transport_handle_t);
int
__wrap_esp_transport_close(esp_transport_handle_t transport)
{
    ++host.closes;
    return __real_esp_transport_close(transport);
}

esp_transport_handle_t
esp_transport_ws_init(esp_transport_handle_t)
{
    return esp_transport_tcp_init();
}

void
esp_transport_ws_set_path(esp_transport_handle_t, const char*)
{
}

esp_err_t
esp_transport_ws_set_subprotocol(esp_transport_handle_t, const char* protocol)
{
    EXPECT_STREQ("mqtt", protocol);
    return ESP_OK;
}

void
esp_transport_ssl_set_cert_data_der(esp_transport_handle_t, const char*, int)
{
}
void
esp_transport_ssl_set_client_cert_data_der(esp_transport_handle_t, const char*, int)
{
}
void
esp_transport_ssl_set_client_key_data_der(esp_transport_handle_t, const char*, int)
{
}
void
esp_transport_ssl_set_client_key_password(esp_transport_handle_t, const char*, int)
{
}
void
esp_transport_ssl_set_alpn_protocol(esp_transport_handle_t, const char**)
{
}

bool
esp_transport_ssl_set_buffer(esp_transport_handle_t transport, const esp_transport_ssl_buf_cfg_t* cfg)
{
    host.ssl     = transport;
    host.buffers = *cfg;
    return true;
}

esp_transport_sync_connect_result_e
tcp_connect(esp_transport_handle_t transport, const char* name, int port, int)
{
    ++host.connects;
    EXPECT_STREQ("test.local", name);
    host.port = port;
    if (host.broker_bytes.empty())
    {
        *esp_transport_get_error_handle(transport) = { ESP_ERR_ESP_TLS_FAILED_CONNECT_TO_HOST, -0x7200, 5 };
        esp_transport_capture_errno(transport, ECONNREFUSED);
        return ESP_TRANSPORT_SYNC_CONNECT_RESULT_ERROR;
    }
    transport->_poll_read = [](esp_transport_handle_t, int) { return host.broker_bytes.empty() ? -1 : 1; };
    return ESP_TRANSPORT_SYNC_CONNECT_RESULT_CONNECTED;
}

esp_transport_async_connect_result_e
tcp_connect_async(esp_transport_handle_t, const char*, int, int)
{
    ADD_FAILURE() << "MQTT should use the synchronous transport";
    return ESP_TRANSPORT_ASYNC_CONNECT_RESULT_ERROR;
}

int
tcp_read(esp_transport_handle_t, char* buffer, int len, int)
{
    if (host.broker_bytes.empty())
    {
        EXPECT_EQ(0, host.reads_after_end++);
        return host.next_read;
    }
    const auto count = host.broker_bytes.copy(buffer, len);
    host.broker_bytes.erase(0, count);
    return static_cast<int>(count);
}

int
tcp_write(esp_transport_handle_t, const char* data, int len, int)
{
    host.written.append(data, len);
    return len;
}
} // extern "C"

namespace
{
class MqttClient : public ::testing::Test
{
protected:
    esp_mqtt_client_config_t config {};
    esp_mqtt_client_handle_t client = nullptr;

    void
    SetUp() override
    {
        host = {};
        esp_log_wrapper_init();
        config.host                   = "test.local";
        config.transport              = MQTT_TRANSPORT_OVER_TCP;
        config.disable_auto_reconnect = true;
        config.event_handle           = [](esp_mqtt_event_handle_t event) -> esp_err_t {
            host.events.push_back(event->event_id);
            host.message_ids.push_back(event->msg_id);
            if (event->event_id == MQTT_EVENT_ERROR)
            {
                host.error = *event->error_handle;
            }
            if (event->event_id == MQTT_EVENT_DATA)
            {
                host.totals.push_back(event->total_data_len);
                if (!event->data || event->data_len <= 0 || event->data_len > 16)
                {
                    ADD_FAILURE() << "Invalid MQTT data event";
                    return ESP_FAIL;
                }
                host.offsets.push_back(event->current_data_offset);
                host.data.append(event->data, event->data_len);
            }
            return ESP_OK;
        };
    }

    void
    TearDown() override
    {
        if (client != nullptr)
        {
            host.in_worker  = false;
            host.stop_after = host.waits + 1;
            EXPECT_EQ(ESP_OK, esp_mqtt_client_destroy(client));
        }
        EXPECT_EQ(0, host.mutexes);
        EXPECT_EQ(0, host.groups);
        EXPECT_EQ(0, host.loops);
        esp_log_wrapper_deinit();
    }

    int
    enqueue(int bytes, int qos)
    {
        const std::string data(bytes, 'x');
        return esp_mqtt_client_enqueue(client, "t", data.data(), bytes, qos, 0, false);
    }

    void
    run_client()
    {
        client = esp_mqtt_client_init(&config);
        ASSERT_NE(nullptr, client);
        ASSERT_EQ(ESP_OK, esp_mqtt_client_start(client));
        host.run_task();
        EXPECT_EQ(1, host.connects);
    }
};

TEST_F(MqttClient, fragmented_packet_limit_counts_the_remaining_payload)
{
    client = esp_mqtt_client_init(&config);
    ASSERT_NE(nullptr, client);
    // For topic "t" and QoS 1/2 these packets have 8 bytes of MQTT framing.
    EXPECT_GT(enqueue(4089, 2), 0);
    EXPECT_EQ(0, esp_mqtt_client_get_outbox_size(client));
    EXPECT_NE(std::string::npos, esp_log_wrapper_get_logs().find("Failed to enqueue oversized"));
    EXPECT_GT(enqueue(4088, 1), 0);
    EXPECT_EQ(4096, esp_mqtt_client_get_outbox_size(client));
    EXPECT_GT(enqueue(4, 2), 0);
    EXPECT_EQ(4096, esp_mqtt_client_get_outbox_size(client));
    EXPECT_NE(std::string::npos, esp_log_wrapper_get_logs().find("Failed to enqueue, outbox max size reached"));
}

TEST_F(MqttClient, normal_packets_fill_outbox_exactly_without_evicting_prior_messages)
{
    client = esp_mqtt_client_init(&config);
    ASSERT_NE(nullptr, client);
    EXPECT_EQ(-1, enqueue(10, 0));
    EXPECT_EQ(0, esp_mqtt_client_get_outbox_size(client));
    for (int i = 1; i <= 8; ++i)
    {
        ASSERT_GT(enqueue(504, 1 + i % 2), 0);
        EXPECT_EQ(i * 512, esp_mqtt_client_get_outbox_size(client));
    }
    EXPECT_GT(enqueue(504, 1), 0);
    EXPECT_EQ(4096, esp_mqtt_client_get_outbox_size(client));
}

TEST_F(MqttClient, timeout_keeps_resources_alive_until_the_worker_stops)
{
    client = esp_mqtt_client_init(&config);
    ASSERT_NE(nullptr, client);
    ASSERT_EQ(ESP_OK, esp_mqtt_client_start(client));
    EXPECT_EQ(ESP_FAIL, esp_mqtt_client_start(client));
    host.stop_after = 11;
    EXPECT_EQ(ESP_ERR_TIMEOUT, esp_mqtt_client_destroy(client));
    EXPECT_EQ(10, host.waits);
    EXPECT_EQ(10, host.feeds);
    EXPECT_EQ(1, host.closes);
    EXPECT_EQ(1, host.groups);
    EXPECT_EQ(1, host.mutexes);
    EXPECT_EQ(1, host.loops);
    EXPECT_EQ(ESP_OK, esp_mqtt_client_destroy(client));
    client = nullptr;
    EXPECT_EQ(11, host.waits);
    EXPECT_EQ(1, host.closes);
}

TEST_F(MqttClient, stop_from_worker_is_rejected_and_unsubscribed_caller_does_not_feed_watchdog)
{
    client = esp_mqtt_client_init(&config);
    ASSERT_NE(nullptr, client);
    ASSERT_EQ(ESP_OK, esp_mqtt_client_start(client));
    host.in_worker = true;
    EXPECT_EQ(ESP_FAIL, esp_mqtt_client_stop(client));
    EXPECT_EQ(ESP_FAIL, esp_mqtt_client_destroy(client));
    EXPECT_EQ(0, host.waits);
    EXPECT_EQ(1, host.groups);
    host.in_worker  = false;
    host.subscribed = false;
    host.stop_after = 3;
    EXPECT_EQ(ESP_OK, esp_mqtt_client_stop(client));
    EXPECT_EQ(3, host.waits);
    EXPECT_EQ(1, host.closes);
    EXPECT_EQ(0, host.feeds);
}

TEST_F(MqttClient, initialization_and_task_creation_failures_leave_no_live_resources)
{
    host.fail_event_group = true;
    EXPECT_EQ(nullptr, esp_mqtt_client_init(&config));
    EXPECT_EQ(0, host.mutexes);
    EXPECT_EQ(0, host.loops);
    host.fail_event_group = false;
    client                = esp_mqtt_client_init(&config);
    ASSERT_NE(nullptr, client);
    host.fail_start = true;
    EXPECT_EQ(ESP_FAIL, esp_mqtt_client_start(client));
    EXPECT_EQ(ESP_OK, esp_mqtt_client_destroy(client));
    client = nullptr;
    EXPECT_EQ(0, host.closes);
}

TEST_F(MqttClient, transport_failure_preserves_the_esp_tls_and_socket_errors)
{
    run_client();
    EXPECT_EQ(1883, host.port);
    EXPECT_EQ(nullptr, host.ssl);
    EXPECT_EQ(
        (std::vector<esp_mqtt_event_id_t> { MQTT_EVENT_BEFORE_CONNECT, MQTT_EVENT_ERROR, MQTT_EVENT_DISCONNECTED }),
        host.events);
    EXPECT_EQ(MQTT_ERROR_TYPE_TCP_TRANSPORT, host.error.error_type);
    EXPECT_EQ(ESP_ERR_ESP_TLS_FAILED_CONNECT_TO_HOST, host.error.esp_tls_last_esp_err);
    EXPECT_EQ(-0x7200, host.error.esp_tls_stack_err);
    EXPECT_EQ(5, host.error.esp_tls_cert_verify_flags);
    EXPECT_EQ(ECONNREFUSED, host.error.esp_transport_sock_errno);
}

class MqttTransport
    : public MqttClient
    , public ::testing::WithParamInterface<esp_mqtt_transport_t>
{
};

TEST_P(MqttTransport, only_secure_transports_receive_the_bundle_and_shared_buffers)
{
    uint8_t input[1024] {};
    uint8_t output[768] {};
    config.transport         = GetParam();
    config.ssl_buf_cfg       = { input, sizeof(input), 512, output, sizeof(output), 256 };
    config.crt_bundle_attach = [](void*) -> esp_err_t { return ESP_OK; };
    run_client();
    if (config.transport == MQTT_TRANSPORT_OVER_TCP || config.transport == MQTT_TRANSPORT_OVER_WS)
    {
        EXPECT_EQ(config.transport == MQTT_TRANSPORT_OVER_TCP ? 1883 : 80, host.port);
        EXPECT_EQ(nullptr, host.ssl);
        return;
    }
    EXPECT_EQ(config.transport == MQTT_TRANSPORT_OVER_SSL ? 8883 : 443, host.port);
    ASSERT_NE(nullptr, host.ssl);
    const auto* tls = tcp_transport_stub_get_config(host.ssl);
    EXPECT_EQ(config.crt_bundle_attach, tls->crt_bundle_attach);
    EXPECT_EQ(nullptr, tls->cacert_pem_buf);
    EXPECT_FALSE(tls->use_global_ca_store);
    EXPECT_EQ(input, host.buffers.p_ssl_in_buf);
    EXPECT_EQ(sizeof(input), host.buffers.ssl_in_buf_len);
    EXPECT_EQ(512U, host.buffers.ssl_in_content_len);
    EXPECT_EQ(output, host.buffers.p_ssl_out_buf);
    EXPECT_EQ(sizeof(output), host.buffers.ssl_out_buf_len);
    EXPECT_EQ(256U, host.buffers.ssl_out_content_len);
}

INSTANTIATE_TEST_SUITE_P(
    Schemes,
    MqttTransport,
    ::testing::Values(
        MQTT_TRANSPORT_OVER_TCP,
        MQTT_TRANSPORT_OVER_WS,
        MQTT_TRANSPORT_OVER_SSL,
        MQTT_TRANSPORT_OVER_WSS));

TEST_F(MqttClient, custom_server_ca_wins_over_global_store_and_bundle_without_losing_client_credentials)
{
    config.transport           = MQTT_TRANSPORT_OVER_SSL;
    config.cert_pem            = "custom-ca";
    config.client_cert_pem     = "client-cert";
    config.client_key_pem      = "client-key";
    config.use_global_ca_store = true;
    config.crt_bundle_attach   = [](void*) -> esp_err_t { return ESP_OK; };
    run_client();
    ASSERT_NE(nullptr, host.ssl);
    const auto* tls = tcp_transport_stub_get_config(host.ssl);
    EXPECT_STREQ(config.cert_pem, reinterpret_cast<const char*>(tls->cacert_pem_buf));
    EXPECT_STREQ(config.client_cert_pem, reinterpret_cast<const char*>(tls->clientcert_pem_buf));
    EXPECT_STREQ(config.client_key_pem, reinterpret_cast<const char*>(tls->clientkey_pem_buf));
    EXPECT_EQ(nullptr, tls->crt_bundle_attach);
    EXPECT_FALSE(tls->use_global_ca_store);
}

TEST_F(MqttClient, global_store_takes_priority_over_bundle)
{
    config.transport           = MQTT_TRANSPORT_OVER_SSL;
    config.use_global_ca_store = true;
    config.crt_bundle_attach   = [](void*) -> esp_err_t { return ESP_OK; };
    run_client();
    ASSERT_NE(nullptr, host.ssl);
    const auto* tls = tcp_transport_stub_get_config(host.ssl);
    EXPECT_EQ(nullptr, tls->cacert_pem_buf);
    EXPECT_EQ(nullptr, tls->crt_bundle_attach);
    EXPECT_TRUE(tls->use_global_ca_store);
}

TEST_F(MqttClient, complete_ack_reports_the_queued_qos_one_id_once)
{
    client = esp_mqtt_client_init(&config);
    ASSERT_NE(nullptr, client);
    const int id = enqueue(3, 1);
    ASSERT_GT(id, 0);
    // CONNACK, then a PINGRESP lets the worker drain the queued publish.
    // A duplicate PUBACK must not dispatch a second confirmation.
    host.broker_bytes.assign("\x20\x02\x00\x00\xd0\x00", 6);
    std::string ack("\x40\x02", 2);
    ack += static_cast<char>(id >> 8);
    ack += static_cast<char>(id);
    host.broker_bytes += ack + ack;
    ASSERT_EQ(ESP_OK, esp_mqtt_client_start(client));
    host.run_task();
    EXPECT_NE(std::string::npos, host.written.find("xxx"));
    EXPECT_TRUE(host.broker_bytes.empty());
    std::vector<int> published;
    for (size_t i = 0; i < host.events.size(); ++i)
    {
        if (host.events[i] == MQTT_EVENT_PUBLISHED)
        {
            published.push_back(host.message_ids[i]);
        }
    }
    EXPECT_EQ((std::vector<int> { id }), published);
    EXPECT_EQ(0, esp_mqtt_client_get_outbox_size(client));
}

TEST_F(MqttClient, truncated_ack_never_uses_stale_bytes_for_the_message_id)
{
    // A successful CONNACK followed by only the first byte of a PUBACK ID.
    host.broker_bytes.assign("\x20\x02\x00\x00\x40\x02\xab", 7);
    run_client();
    ASSERT_FALSE(host.events.empty());
    EXPECT_EQ(MQTT_EVENT_DISCONNECTED, host.events.back());
    EXPECT_EQ(std::vector<int>(host.events.size(), 0), host.message_ids);
}

TEST_F(MqttClient, broker_refusal_is_reported_separately_from_socket_failure)
{
    host.broker_bytes.assign("\x20\x02\x00\x05", 4);
    run_client();
    EXPECT_EQ(
        (std::vector<esp_mqtt_event_id_t> { MQTT_EVENT_BEFORE_CONNECT, MQTT_EVENT_ERROR, MQTT_EVENT_DISCONNECTED }),
        host.events);
    EXPECT_EQ(MQTT_ERROR_TYPE_CONNECTION_REFUSED, host.error.error_type);
    EXPECT_EQ(MQTT_CONNECTION_REFUSE_NOT_AUTHORIZED, host.error.connect_return_code);
    EXPECT_EQ(0, host.error.esp_transport_sock_errno);
}

class MqttPublish
    : public MqttClient
    , public ::testing::WithParamInterface<int>
{
};

TEST_P(MqttPublish, fragmented_payload_counts_only_bytes_actually_received)
{
    // CONNACK, then a QoS 0 PUBLISH on topic "t". Only 11 payload bytes
    // fit next to the five header bytes in the 16-byte input buffer.
    config.buffer_size         = 16;
    config.out_buffer_size     = 128;
    const bool        complete = GetParam() > 0;
    const std::string bytes    = "abcdefghijklmnopqrstuvwxyz012345";
    const std::string payload  = bytes.substr(0, complete ? 11 + GetParam() : 24);
    host.broker_bytes.assign("\x20\x02\x00\x00\x30\x1b\x00\x01t", 9);
    host.broker_bytes[5] = static_cast<char>(3 + payload.size());
    host.broker_bytes += complete ? payload : payload.substr(0, 11);
    if (!complete)
    {
        host.next_read = GetParam();
    }
    run_client();
    ASSERT_FALSE(host.written.empty());
    EXPECT_EQ(0x10, host.written.front()); // CONNECT
    EXPECT_TRUE(host.broker_bytes.empty());
    if (complete)
    {
        EXPECT_EQ(payload, host.data);
        const std::vector<int> offsets = payload.size() > 27 ? std::vector<int> { 0, 11, 27 }
                                                             : std::vector<int> { 0, 11 };
        EXPECT_EQ(offsets, host.offsets);
        EXPECT_EQ(std::vector<int>(offsets.size(), payload.size()), host.totals);
        EXPECT_EQ(0, host.reads_after_end);
    }
    else
    {
        EXPECT_EQ(payload.substr(0, 11), host.data);
        EXPECT_EQ((std::vector<int> { 0 }), host.offsets);
        EXPECT_EQ((std::vector<int> { 24 }), host.totals);
        EXPECT_EQ(1, host.reads_after_end);
        const char* message = GetParam() == 0 ? "deliver_publish: esp_transport_read: no data"
                                              : "deliver_publish: esp_transport_read failed";
        EXPECT_NE(std::string::npos, esp_log_wrapper_get_logs().find(message));
    }
}

INSTANTIATE_TEST_SUITE_P(
    ContinuationRead,
    MqttPublish,
    ::testing::Values(4, 13, 21, 0, ERR_TCP_TRANSPORT_CONNECTION_FAILED));

} // namespace
