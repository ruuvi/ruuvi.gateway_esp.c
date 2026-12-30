// Host-side transactions through the gateway's patched ESP HTTP client.
#include "http_client_fixture.hpp"
#include "tcp_transport_stub.h"
#include "esp_transport_internal.h"
#include "esp_crt_bundle.h"
#include "http_header.h"
#include "esp_log_wrapper.hpp"
#include <algorithm>
#include <cerrno>
#include <cstdlib>

extern "C" {
#include "http_auth.h"
}

namespace
{
constexpr char OK[]              = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n";
constexpr char CHUNKED[]         = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";
constexpr char DEFAULT_HEADERS[] = "User-Agent: Ruuvi Gateway HTTP Client/1.0\r\nHost: test.local\r\n";

class HttpTransaction : public TestEspHttpClient
{
protected:
    esp_http_client_handle_t                client = nullptr;
    esp_http_client_config_t                config {};
    std::vector<esp_http_client_event_id_t> events;
    std::string                             received;

    void
    SetUp() override
    {
        TestEspHttpClient::SetUp();
        config.host          = "test.local";
        config.user_data     = this;
        config.event_handler = [](esp_http_client_event_t* event) -> esp_err_t {
            auto& self = *static_cast<HttpTransaction*>(event->user_data);
            self.events.push_back(event->event_id);
            if (event->event_id == HTTP_EVENT_ON_DATA)
            {
                self.received.append(static_cast<const char*>(event->data), event->data_len);
            }
            return ESP_OK;
        };
    }

    void
    cleanup()
    {
        if (client != nullptr)
        {
            EXPECT_EQ(ESP_OK, esp_http_client_cleanup(client));
            client = nullptr;
        }
        EXPECT_EQ(0, m_alloc_free_call_count);
    }

    void
    TearDown() override
    {
        cleanup();
        TestEspHttpClient::TearDown();
    }

    void
    connect_ok()
    {
        if (config.is_async)
        {
            m_tcp_connect_async_ret_code.push(ESP_TRANSPORT_ASYNC_CONNECT_RESULT_CONNECTED);
        }
        else
        {
            m_tcp_connect_ret_code.push(ESP_TRANSPORT_SYNC_CONNECT_RESULT_CONNECTED);
        }
    }

    void
    read_error(int result, int error = 0)
    {
        m_tcp_read_queue.emplace("");
        m_tcp_read_queue.back().m_res   = result;
        m_tcp_read_queue.back().m_errno = error;
    }

    std::string
    take_request()
    {
        std::string data;
        while (!m_tcp_write_queue.empty())
        {
            data += m_tcp_write_queue.front().getDataStr();
            m_tcp_write_queue.pop();
        }
        return data;
    }

    int
    count_event(esp_http_client_event_id_t event) const
    {
        return static_cast<int>(std::count(events.begin(), events.end(), event));
    }
};

TEST_F(HttpTransaction, fixed_post_preserves_explicit_content_type_and_binary_payload)
{
    config.method = HTTP_METHOD_POST;
    client        = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    constexpr char data[] = { 'x', '\0', 'y' };
    const char*    field  = nullptr;
    EXPECT_EQ(0, esp_http_client_get_post_field(client, &field));
    ASSERT_EQ(ESP_OK, esp_http_client_set_post_field(client, data, sizeof(data)));
    EXPECT_TRUE(esp_http_client_is_header_exist(client, "content-type"));
    EXPECT_EQ(ESP_OK, esp_http_client_set_post_field(client, nullptr, 0));
    EXPECT_FALSE(esp_http_client_is_header_exist(client, "Content-Type"));
    ASSERT_EQ(ESP_OK, esp_http_client_set_header(client, "Content-Type", "application/octet-stream"));
    ASSERT_EQ(ESP_OK, esp_http_client_set_post_field(client, data, sizeof(data)));
    EXPECT_EQ(3, esp_http_client_get_post_field(client, &field));
    EXPECT_EQ(data, field);
    connect_ok();
    m_tcp_read_queue.emplace(OK);
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(
        std::string("POST / HTTP/1.1\r\n") + DEFAULT_HEADERS
            + "Content-Type: application/octet-stream\r\nContent-Length: 3\r\n\r\n" + std::string(data, sizeof(data)),
        take_request());
}

struct PostSource
{
    std::vector<std::string> pieces;
    size_t                   calls = 0;
    bool                     fail  = false;

    static bool
    next(void* user, const void** data, size_t* length)
    {
        auto&        source = *static_cast<PostSource*>(user);
        const size_t index  = source.calls++;
        if (source.fail)
        {
            return false;
        }
        if (index == source.pieces.size())
        {
            *length = 0;
            return true;
        }
        if (index > source.pieces.size())
        {
            ADD_FAILURE() << "Read beyond end of POST source";
            return false;
        }
        *data   = source.pieces[index].data();
        *length = source.pieces[index].size();
        return true;
    }
};

TEST_F(HttpTransaction, generated_post_resumes_the_same_piece_after_backpressure)
{
    config.is_async = true;
    config.method   = HTTP_METHOD_POST;
    client          = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    PostSource source { { "{\"n\":", "123", "}" } };
    ASSERT_EQ(ESP_OK, esp_http_client_set_header(client, "Content-Type", "application/json"));
    ASSERT_EQ(ESP_OK, esp_http_client_set_cb_on_post_get_chunk(client, 9, PostSource::next, &source));
    connect_ok();
    m_tcp_read_queue.emplace(OK);
    ASSERT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    EXPECT_EQ(
        std::string("POST / HTTP/1.1\r\n") + DEFAULT_HEADERS
            + "Content-Type: application/json\r\nContent-Length: 9\r\n\r\n",
        take_request());
    ASSERT_EQ(1U, source.calls);
    m_write_errno = EAGAIN;
    m_tcp_write_ret_code.push(-1);
    EXPECT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    EXPECT_EQ(1U, source.calls);
    EXPECT_TRUE(m_tcp_write_queue.empty());
    EXPECT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    EXPECT_EQ(2U, source.calls);
    EXPECT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    EXPECT_EQ(3U, source.calls);
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(4U, source.calls);
    EXPECT_EQ("{\"n\":123}", take_request());
    EXPECT_EQ(1, count_event(HTTP_EVENT_HEADERS_SENT));
    EXPECT_EQ(1, count_event(HTTP_EVENT_ON_FINISH));
}

TEST_F(HttpTransaction, post_callback_failure_and_write_failure_stop_before_response)
{
    EXPECT_EQ(ESP_ERR_INVALID_ARG, esp_http_client_set_cb_on_post_get_chunk(nullptr, 1, nullptr, nullptr));
    config.is_async = true;
    config.method   = HTTP_METHOD_POST;
    for (bool fail_source : { true, false })
    {
        PostSource source { { "data" }, 0, fail_source };
        client = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        ASSERT_EQ(ESP_OK, esp_http_client_set_cb_on_post_get_chunk(client, 4, PostSource::next, &source));
        connect_ok();
        if (!fail_source)
        {
            ASSERT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
            m_tcp_write_ret_code.push(-1);
            m_write_errno = EPIPE;
        }
        EXPECT_EQ(ESP_FAIL, esp_http_client_perform(client));
        EXPECT_EQ(1U, source.calls);
        EXPECT_EQ(0, count_event(HTTP_EVENT_ON_FINISH));
        EXPECT_NE(std::string::npos, take_request().find("Content-Length: 4\r\n\r\n"));
        cleanup();
    }
}

TEST_F(HttpTransaction, async_request_resumes_after_blocked_first_and_partial_later_writes)
{
    config.is_async       = true;
    config.buffer_size_tx = 13;
    config.path           = "path";
    config.query          = "q=1";
    client                = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    m_tcp_connect_async_ret_code.push(ESP_TRANSPORT_ASYNC_CONNECT_RESULT_IN_PROGRESS);
    connect_ok();
    m_write_errno = EAGAIN;
    for (int result : { -1, 3, -1, 2 })
    {
        m_tcp_write_ret_code.push(result);
    }
    read_error(-1, EAGAIN);
    m_tcp_read_queue.emplace(OK);
    for (int i = 0; i < 6; ++i)
    {
        ASSERT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client)) << i;
    }
    EXPECT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(
        std::string("GET /path?q=1 HTTP/1.1\r\n") + DEFAULT_HEADERS + "Content-Length: 0\r\n\r\n",
        take_request());
    EXPECT_EQ(1, count_event(HTTP_EVENT_ON_CONNECTED));
    EXPECT_EQ(1, count_event(HTTP_EVENT_HEADERS_SENT));
}

TEST_F(HttpTransaction, permanent_request_write_failures)
{
    config.is_async = true;
    for (bool partial : { false, true })
    {
        client = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        connect_ok();
        if (partial)
        {
            m_tcp_write_ret_code.push(3);
            ASSERT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
        }
        m_write_errno = EPIPE;
        m_tcp_write_ret_code.push(-1);
        EXPECT_EQ(ESP_ERR_HTTP_WRITE_DATA, esp_http_client_perform(client));
        EXPECT_EQ(partial ? "GET" : "", take_request());
        EXPECT_EQ(0, count_event(HTTP_EVENT_HEADERS_SENT));
        cleanup();
    }
}

TEST_F(HttpTransaction, async_connect_error_priority_and_consumption)
{
    struct Failure
    {
        int esp_error;
        int tls_error;
        int socket_error;
        int expected;
    };
    const Failure failures[] = {
        { ESP_FAIL, -0x7200, ECONNRESET, -0x7200 },
        { ESP_ERR_ESP_TLS_CANNOT_RESOLVE_HOSTNAME, 0, ECONNREFUSED, ESP_ERR_ESP_TLS_CANNOT_RESOLVE_HOSTNAME },
        { 0, 0, ECONNREFUSED, ECONNREFUSED },
        { 0, 0, 0, ESP_ERR_HTTP_CONNECT },
    };
    config.is_async       = true;
    config.transport_type = HTTP_TRANSPORT_OVER_SSL;
    for (bool use_open : { false, true })
    {
        for (const auto& failure : failures)
        {
            SCOPED_TRACE(failure.expected);
            m_connect_error = { failure.esp_error, failure.tls_error, 7 };
            m_socket_errno  = failure.socket_error;
            client          = esp_http_client_init(&config);
            ASSERT_NE(nullptr, client);
            m_tcp_connect_async_ret_code.push(ESP_TRANSPORT_ASYNC_CONNECT_RESULT_IN_PROGRESS);
            m_tcp_connect_async_ret_code.push(ESP_TRANSPORT_ASYNC_CONNECT_RESULT_ERROR);
            auto attempt = [&]() {
                return use_open ? esp_http_client_open(client, 0) : esp_http_client_perform(client);
            };
            EXPECT_EQ(use_open ? ESP_ERR_HTTP_CONNECTING : ESP_ERR_HTTP_EAGAIN, attempt());
            EXPECT_EQ(failure.expected, attempt());
            ASSERT_NE(nullptr, m_transport);
            EXPECT_EQ(0, esp_transport_get_errno(m_transport));
            EXPECT_EQ(0, esp_transport_get_error_handle(m_transport)->last_error);
            EXPECT_TRUE(m_tcp_write_queue.empty());
            cleanup();
        }
    }
}

TEST_F(HttpTransaction, synchronous_connect_and_unknown_scheme_errors)
{
    for (bool use_open : { false, true })
    {
        client = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        m_tcp_connect_ret_code.push(ESP_TRANSPORT_SYNC_CONNECT_RESULT_ERROR);
        auto attempt = [&]() { return use_open ? esp_http_client_open(client, 0) : esp_http_client_perform(client); };
        EXPECT_EQ(ESP_ERR_HTTP_CONNECT, attempt());
        // perform() keeps the connecting state until the caller closes it.
        esp_http_client_close(client);
        ASSERT_EQ(ESP_OK, esp_http_client_set_url(client, "ftp://test.local/data"));
        EXPECT_EQ(HTTP_TRANSPORT_UNKNOWN, esp_http_client_get_transport_type(client));
        EXPECT_EQ(ESP_ERR_HTTP_INVALID_TRANSPORT, attempt());
        EXPECT_TRUE(m_tcp_write_queue.empty());
        cleanup();
    }
}

TEST_F(HttpTransaction, tls_trust_precedence_and_preallocated_buffer_handoff)
{
    uint8_t input[9000] {};
    uint8_t output[5000] {};
    config.ssl_buf_cfg       = { input, sizeof(input), 8192, output, sizeof(output), 4096 };
    config.transport_type    = HTTP_TRANSPORT_OVER_SSL;
    config.client_cert_pem   = "client";
    config.client_key_pem    = "key";
    config.keep_alive_enable = true;
    config.keep_alive_idle   = 23;
    for (int mode = 0; mode < 3; ++mode)
    {
        config.use_global_ca_store         = mode == 2;
        config.skip_cert_common_name_check = mode == 1;
        config.cert_pem                    = mode != 0 ? "custom" : nullptr;
        client                             = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        connect_ok();
        ASSERT_EQ(ESP_OK, esp_http_client_open(client, 0));
        ASSERT_NE(nullptr, m_transport);
        const auto* tls = tcp_transport_stub_get_config(m_transport);
        EXPECT_FALSE(tls->is_plain_tcp);
        EXPECT_EQ(mode == 2, tls->use_global_ca_store);
        EXPECT_EQ(mode == 0 ? &esp_crt_bundle_attach : nullptr, tls->crt_bundle_attach);
        EXPECT_EQ(mode == 1 ? config.cert_pem : nullptr, reinterpret_cast<const char*>(tls->cacert_pem_buf));
        EXPECT_EQ(config.client_cert_pem, reinterpret_cast<const char*>(tls->clientcert_pem_buf));
        EXPECT_EQ(config.client_key_pem, reinterpret_cast<const char*>(tls->clientkey_pem_buf));
        EXPECT_EQ(config.skip_cert_common_name_check, tls->skip_common_name);
        ASSERT_NE(nullptr, tls->keep_alive_cfg);
        EXPECT_EQ(23, tls->keep_alive_cfg->keep_alive_idle);
        EXPECT_EQ(input, m_tls_buffers.p_ssl_in_buf);
        EXPECT_EQ(output, m_tls_buffers.p_ssl_out_buf);
        EXPECT_EQ(sizeof(input), m_tls_buffers.ssl_in_buf_len);
        EXPECT_EQ(sizeof(output), m_tls_buffers.ssl_out_buf_len);
        EXPECT_EQ(8192U, m_tls_buffers.ssl_in_content_len);
        EXPECT_EQ(4096U, m_tls_buffers.ssl_out_content_len);
        cleanup();
    }
    m_accept_buffers = false;
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
}

TEST_F(HttpTransaction, transport_errors_have_separate_raw_and_diagnostic_codes)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    ASSERT_EQ(ESP_OK, esp_http_client_open(client, 0));
    ASSERT_NE(nullptr, m_transport);
    struct Error
    {
        esp_tcp_transport_err_t raw;
        int                     diagnostic;
        int                     captured;
    };
    const Error errors[] = {
        { ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN,
          ESP_ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN,
          ESP_ERR_ESP_TLS_TCP_CLOSED_FIN },
        { ERR_TCP_TRANSPORT_CONNECTION_TIMEOUT,
          ESP_ERR_TCP_TRANSPORT_CONNECTION_TIMEOUT,
          ESP_ERR_ESP_TLS_CONNECTION_TIMEOUT },
        { ERR_TCP_TRANSPORT_CONNECTION_FAILED,
          ESP_ERR_TCP_TRANSPORT_CONNECTION_FAILED,
          ESP_ERR_ESP_TLS_FAILED_CONNECT_TO_HOST },
        { ERR_TCP_TRANSPORT_NO_MEM, ESP_ERR_TCP_TRANSPORT_NO_MEM, ESP_ERR_NO_MEM },
    };
    for (const auto& error : errors)
    {
        EXPECT_EQ(error.diagnostic, esp_transport_translate_error(error.raw));
        capture_tcp_transport_error(m_transport, error.raw);
        EXPECT_EQ(error.captured, esp_transport_get_error_handle(m_transport)->last_error);
    }
    esp_transport_capture_errno(m_transport, ECONNRESET);
    EXPECT_EQ(ECONNRESET, esp_transport_get_errno(m_transport));
    EXPECT_EQ(0, esp_transport_get_errno(m_transport));
}

TEST_F(HttpTransaction, manual_upload_and_buffered_response_survive_short_io)
{
    config.method      = HTTP_METHOD_PUT;
    config.buffer_size = 64;
    client             = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    EXPECT_EQ(ESP_FAIL, esp_http_client_write(client, "x", 1));
    EXPECT_EQ(ESP_FAIL, esp_http_client_fetch_headers(client));
    connect_ok();
    ASSERT_EQ(ESP_OK, esp_http_client_open(client, 5));
    m_tcp_write_ret_code.push(2);
    ASSERT_EQ(5, esp_http_client_write(client, "12345", 5));
    EXPECT_EQ(std::string("PUT / HTTP/1.1\r\n") + DEFAULT_HEADERS + "Content-Length: 5\r\n\r\n12345", take_request());

    // The first three bytes arrive with the headers. The next transport
    // record is larger than the RX buffer and must be read at increasing offsets.
    const std::string body = "abc" + std::string(64, 'x') + "end";
    m_tcp_read_queue.emplace("HTTP/1.1 200 OK\r\nContent-Length: 70\r\n\r\nabc");
    m_tcp_read_queue.emplace(body.substr(3));
    ASSERT_EQ(70, esp_http_client_fetch_headers(client));
    EXPECT_FALSE(esp_http_client_is_chunked_response(client));
    EXPECT_FALSE(esp_http_client_is_complete_data_received(client));
    int chunk_length = 0;
    EXPECT_EQ(ESP_FAIL, esp_http_client_get_chunk_length(client, &chunk_length));
    char output[80] {};
    EXPECT_EQ(1, esp_http_client_read(client, output, 1));
    EXPECT_EQ(69, esp_http_client_read_response(client, output + 1, 79));
    EXPECT_EQ(body, std::string(output, 70));
    EXPECT_EQ(body, received);
    EXPECT_TRUE(esp_http_client_is_complete_data_received(client));
    EXPECT_TRUE(m_tcp_read_queue.empty());
}

TEST_F(HttpTransaction, manual_chunked_request_and_response)
{
    config.is_async = true;
    client          = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    ASSERT_EQ(ESP_OK, esp_http_client_open(client, -1));
    EXPECT_EQ(
        std::string("POST / HTTP/1.1\r\n") + DEFAULT_HEADERS + "Transfer-Encoding: chunked\r\n\r\n",
        take_request());
    m_tcp_read_queue.emplace(CHUNKED);
    m_tcp_read_queue.emplace("3\r\none\r\n");
    m_tcp_read_queue.emplace("3\r\ntwo\r\n0\r\n\r\n");
    ASSERT_EQ(0, esp_http_client_fetch_headers(client));
    EXPECT_TRUE(esp_http_client_is_chunked_response(client));
    char buffer[20] {};
    ASSERT_EQ(3, esp_http_client_read(client, buffer, 3));
    int length = 0;
    EXPECT_EQ(ESP_OK, esp_http_client_get_chunk_length(client, &length));
    EXPECT_EQ(3, length);
    EXPECT_FALSE(esp_http_client_is_complete_data_received(client));
    ASSERT_EQ(3, esp_http_client_read(client, buffer + 3, sizeof(buffer) - 3));
    EXPECT_STREQ("onetwo", buffer);
    EXPECT_TRUE(esp_http_client_is_complete_data_received(client));
}

TEST_F(HttpTransaction, manual_read_distinguishes_partial_data_from_failure)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    ASSERT_EQ(ESP_OK, esp_http_client_open(client, 0));
    addHttpRespHeader(HttpStatus_Ok, 8);
    m_tcp_read_queue.emplace("foo");
    read_error(ERR_TCP_TRANSPORT_CONNECTION_FAILED, EIO);
    read_error(ERR_TCP_TRANSPORT_CONNECTION_FAILED, EIO);
    read_error(0);
    m_tcp_read_queue.emplace("later");
    EXPECT_EQ(8, esp_http_client_fetch_headers(client));
    char buf[10] {};
    EXPECT_EQ(3, esp_http_client_read(client, buf, sizeof(buf)));
    EXPECT_STREQ("foo", buf);
    EXPECT_EQ(ESP_FAIL, esp_http_client_read(client, buf, sizeof(buf)));
    EXPECT_EQ(0, esp_http_client_read(client, buf, sizeof(buf)));
    EXPECT_FALSE(esp_http_client_is_complete_data_received(client));
    int flushed = 0;
    EXPECT_EQ(ESP_OK, esp_http_client_flush_response(client, &flushed));
    EXPECT_EQ(5, flushed);
    EXPECT_TRUE(esp_http_client_is_complete_data_received(client));
}

TEST_F(HttpTransaction, manual_read_finalizes_close_delimited_body_on_disconnect)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    ASSERT_EQ(ESP_OK, esp_http_client_open(client, 0));
    m_tcp_read_queue.emplace("HTTP/1.0 200 OK\r\n\r\n");
    m_tcp_read_queue.emplace("done");
    read_error(-1, ENOTCONN);
    ASSERT_EQ(0, esp_http_client_fetch_headers(client));
    char buf[10] {};
    EXPECT_EQ(4, esp_http_client_read(client, buf, sizeof(buf)));
    EXPECT_STREQ("done", buf);
    EXPECT_TRUE(esp_http_client_is_complete_data_received(client));
}

TEST_F(HttpTransaction, head_without_content_length_does_not_wait_for_a_body)
{
    config.method = HTTP_METHOD_HEAD;
    client        = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    m_tcp_read_queue.emplace("HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n");
    read_error(ERR_TCP_TRANSPORT_CONNECTION_FAILED, ETIMEDOUT);
    EXPECT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(1U, m_tcp_read_queue.size());
    EXPECT_EQ(0, count_event(HTTP_EVENT_ON_DATA));
    EXPECT_EQ(1, count_event(HTTP_EVENT_ON_FINISH));
    EXPECT_EQ(1, count_event(HTTP_EVENT_DISCONNECTED));
    EXPECT_EQ(0U, take_request().find("HEAD / HTTP/1.1\r\n"));
}

class HttpResponse
    : public HttpTransaction
    , public ::testing::WithParamInterface<bool>
{
protected:
    void
    queue_headers()
    {
        if (GetParam())
        {
            m_tcp_read_queue.emplace(CHUNKED);
        }
        else
        {
            addHttpRespHeader(HttpStatus_Ok, 5);
        }
    }
};

TEST_P(HttpResponse, async_body_waits_for_the_next_record_without_replaying_headers)
{
    config.is_async = true;
    client          = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    queue_headers();
    m_tcp_read_queue.emplace(GetParam() ? "2\r\nab\r\n" : "ab");
    read_error(-1, EAGAIN);
    m_tcp_read_queue.emplace(GetParam() ? "3\r\ncde\r\n0\r\n\r\n" : "cde");
    EXPECT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    EXPECT_EQ("ab", received);
    EXPECT_FALSE(esp_http_client_is_complete_data_received(client));
    EXPECT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ("abcde", received);
    EXPECT_TRUE(esp_http_client_is_complete_data_received(client));
    EXPECT_EQ(1, count_event(HTTP_EVENT_ON_FINISH));
    EXPECT_EQ(1, count_event(HTTP_EVENT_HEADERS_SENT));
}

TEST_P(HttpResponse, read_failure_reports_error_while_fin_and_zero_leave_incomplete_response)
{
    for (int result : { static_cast<int>(ERR_TCP_TRANSPORT_CONNECTION_FAILED), -1, 0 })
    {
        SCOPED_TRACE(result);
        events.clear();
        client = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        connect_ok();
        queue_headers();
        read_error(result);
        const bool failed = result == ERR_TCP_TRANSPORT_CONNECTION_FAILED;
        EXPECT_EQ(failed ? ESP_ERR_HTTP_READ_DATA : ESP_OK, esp_http_client_perform(client));
        EXPECT_FALSE(esp_http_client_is_complete_data_received(client));
        EXPECT_EQ(failed ? 1 : 0, count_event(HTTP_EVENT_ERROR));
        EXPECT_EQ(failed ? 0 : 1, count_event(HTTP_EVENT_ON_FINISH));
        cleanup();
    }
}

INSTANTIATE_TEST_SUITE_P(WithAndWithoutChunkedEncoding, HttpResponse, ::testing::Bool());

TEST_F(HttpTransaction, open_and_fetch_errors_do_not_report_success)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    m_tcp_write_ret_code.push(-1);
    EXPECT_EQ(ESP_ERR_HTTP_WRITE_DATA, esp_http_client_open(client, 1));
    connect_ok();
    read_error(0);
    EXPECT_EQ(ESP_ERR_HTTP_FETCH_HEADER, esp_http_client_perform(client));
    EXPECT_EQ(0, count_event(HTTP_EVENT_ON_FINISH));
    EXPECT_EQ(ESP_ERR_INVALID_ARG, esp_http_client_flush_response(nullptr, nullptr));
}

TEST_F(HttpTransaction, redirect_replaces_host_path_and_query_and_reconnects_over_tls)
{
    config.path  = "old";
    config.query = "obsolete=1";
    client       = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    connect_ok();
    m_tcp_read_queue.emplace(
        "HTTP/1.1 307 Temporary Redirect\r\nLocation: https://next.local/new\r\nContent-Length: 0\r\n\r\n");
    m_tcp_read_queue.emplace(OK);
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(HTTP_TRANSPORT_OVER_SSL, esp_http_client_get_transport_type(client));
    EXPECT_EQ(2, count_event(HTTP_EVENT_ON_CONNECTED));
    const auto requests = take_request();
    EXPECT_EQ(0U, requests.find("GET /old?obsolete=1 HTTP/1.1\r\n"));
    EXPECT_NE(std::string::npos, requests.find("GET /new HTTP/1.1\r\n"));
    EXPECT_NE(std::string::npos, requests.find("Host: next.local\r\n"));
    char url[80] {};
    ASSERT_EQ(ESP_OK, esp_http_client_get_url(client, url, sizeof(url)));
    EXPECT_STREQ("https://next.local/new", url);
}

TEST_F(HttpTransaction, redirect_limit_stops_a_loop)
{
    config.max_redirection_count = 1;
    client                       = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    for (int i = 0; i < 2; ++i)
    {
        m_tcp_read_queue.emplace("HTTP/1.1 302 Found\r\nLocation: /again\r\nContent-Length: 0\r\n\r\n");
    }
    EXPECT_EQ(ESP_ERR_HTTP_MAX_REDIRECT, esp_http_client_perform(client));
    EXPECT_EQ(2, count_event(HTTP_EVENT_HEADERS_SENT));
    EXPECT_TRUE(m_tcp_read_queue.empty());
}

TEST_F(HttpTransaction, mutable_url_rejects_relative_paths_and_invalid_ports)
{
    char relative[] = "/relative";
    char bad_port[] = "https://host:65536/path";
    EXPECT_FALSE(esp_http_client_config_set_from_url(&config, relative));
    config.host = nullptr;
    EXPECT_FALSE(esp_http_client_config_set_from_url(&config, relative));
    EXPECT_FALSE(esp_http_client_config_set_from_url(&config, bad_port));
    config.url = "invalid url";
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    config.url = nullptr;
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    EXPECT_EQ(ESP_FAIL, esp_http_client_cleanup(nullptr));
}

TEST_F(HttpTransaction, url_credentials_and_getter_validation)
{
    config.event_handler = nullptr;
    client               = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    EXPECT_EQ(ESP_ERR_INVALID_ARG, esp_http_client_set_url(client, nullptr));
    EXPECT_EQ(ESP_ERR_INVALID_ARG, esp_http_client_set_url(client, "not a url"));
    EXPECT_EQ(ESP_ERR_INVALID_ARG, esp_http_client_get_url(client, nullptr, 0));
    ASSERT_EQ(ESP_OK, esp_http_client_set_url(client, "https://user:pass@other.local:8443/path?key=value"));
    char* user     = nullptr;
    char* password = nullptr;
    EXPECT_EQ(ESP_OK, esp_http_client_get_username(client, &user));
    EXPECT_EQ(ESP_OK, esp_http_client_get_password(client, &password));
    EXPECT_STREQ("user", user);
    EXPECT_STREQ("pass", password);
    EXPECT_EQ(ESP_OK, esp_http_client_set_username(client, "new"));
    char replacement[] = "secret";
    EXPECT_EQ(ESP_OK, esp_http_client_set_password(client, replacement));
    EXPECT_EQ(ESP_OK, esp_http_client_set_authtype(client, HTTP_AUTH_TYPE_BASIC));
    EXPECT_EQ(ESP_OK, esp_http_client_set_url(client, "/next"));
    connect_ok();
    m_tcp_read_queue.emplace(OK);
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    const auto request = take_request();
    EXPECT_EQ(0U, request.find("GET /next HTTP/1.1\r\n"));
    EXPECT_NE(std::string::npos, request.find("Authorization: Basic bmV3OnNlY3JldA==\r\n"));
    EXPECT_TRUE(events.empty());
}

struct Reader
{
    struct Context
    {
        Reader* source;
        size_t  offset;
    };

    std::string value;
    bool        fail_open = false;
    int         fail_read = 0;
    int         opens     = 0;
    int         reads     = 0;
    int         closes    = 0;

    static ssize_t
    read(http_stream_reader_cmd_e command, http_stream_reader_arg_t arg, void* ctx)
    {
        auto& state = *static_cast<Context*>(ctx);
        if (command == HTTP_STREAM_READER_CMD_OPEN)
        {
            state = { static_cast<Reader*>(arg.open.p_param), 0 };
            ++state.source->opens;
            return state.source->fail_open ? -1 : 0;
        }
        auto& reader = *state.source;
        if (command == HTTP_STREAM_READER_CMD_CLOSE)
        {
            ++reader.closes;
            return 0;
        }
        if (++reader.reads == reader.fail_read)
        {
            return -1;
        }
        const auto count      = reader.value.copy(arg.read.p_buf, arg.read.buf_len - 1, state.offset);
        arg.read.p_buf[count] = '\0';
        state.offset += count;
        return static_cast<ssize_t>(count);
    }
};

enum class Field
{
    Path,
    Query,
    Header,
    Extra
};

class StreamedField
    : public HttpTransaction
    , public ::testing::WithParamInterface<Field>
{
protected:
    Reader          reader { std::string(80, 'a') };
    Reader::Context context {};

    void
    SetUp() override
    {
        HttpTransaction::SetUp();
        config.buffer_size_tx = 17;
        config.is_async       = true;
        switch (GetParam())
        {
            case Field::Path:
                config.cb_path_stream_reader          = Reader::read;
                config.cb_path_stream_reader_param    = &reader;
                config.cb_path_stream_reader_ctx_size = sizeof(context);
                break;
            case Field::Query:
                config.cb_query_stream_reader          = Reader::read;
                config.cb_query_stream_reader_param    = &reader;
                config.cb_query_stream_reader_ctx_size = sizeof(context);
                break;
            case Field::Extra:
                reader.value                                   = "X-Ext: " + reader.value + "\r\n";
                config.cb_extra_headers_stream_reader          = Reader::read;
                config.cb_extra_headers_stream_reader_param    = &reader;
                config.cb_extra_headers_stream_reader_ctx_size = sizeof(context);
                break;
            case Field::Header:
                break;
        }
        client = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        if (GetParam() == Field::Header)
        {
            http_stream_reader_desc_t desc { Reader::read, &reader, &context };
            ASSERT_EQ(ESP_OK, esp_http_client_set_header(client, "X-Key", "replace me"));
            ASSERT_EQ(ESP_OK, esp_http_client_set_header_from_stream(client, "x-key", &desc));
            EXPECT_TRUE(esp_http_client_is_header_exist(client, "X-KEY"));
        }
        connect_ok();
    }
};

TEST_P(StreamedField, failed_open_never_reads_or_closes)
{
    reader.fail_open = true;
    EXPECT_EQ(ESP_ERR_HTTP_WRITE_DATA, esp_http_client_perform(client));
    cleanup();
    EXPECT_EQ(1, reader.opens);
    EXPECT_EQ(0, reader.reads);
    EXPECT_EQ(0, reader.closes);
    EXPECT_EQ(0, count_event(HTTP_EVENT_HEADERS_SENT));
}

TEST_P(StreamedField, read_failure_closes_once_and_never_finishes_request)
{
    reader.fail_read = 2;
    EXPECT_EQ(ESP_ERR_HTTP_WRITE_DATA, esp_http_client_perform(client));
    EXPECT_EQ(1, reader.closes);
    cleanup();
    EXPECT_EQ(1, reader.opens);
    EXPECT_EQ(2, reader.reads);
    EXPECT_EQ(1, reader.closes);
    EXPECT_EQ(0, count_event(HTTP_EVENT_HEADERS_SENT));
    EXPECT_EQ(0, count_event(HTTP_EVENT_ON_FINISH));
}

TEST_P(StreamedField, cancellation_while_writes_are_pending_closes_the_active_reader_once)
{
    // Complete the previous buffer and block at the start of the next.
    for (int i = 0; i < 16 && reader.reads == 0; ++i)
    {
        if (i > 0)
        {
            m_tcp_write_ret_code.push(config.buffer_size_tx - 1);
        }
        m_tcp_write_ret_code.push(0);
        ASSERT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    }
    ASSERT_EQ(1, reader.opens);
    EXPECT_EQ(0, reader.closes);
    esp_http_client_close(client);
    EXPECT_EQ(1, reader.closes);
    cleanup();
    EXPECT_EQ(1, reader.closes);
}

INSTANTIATE_TEST_SUITE_P(
    Request,
    StreamedField,
    ::testing::Values(Field::Path, Field::Query, Field::Header, Field::Extra));

TEST_F(HttpTransaction, long_streams_survive_token_boundaries_and_reuse)
{
    Reader path { std::string(8192, 'p') };
    Reader query { "id=" + std::string(8189, 'q') };
    Reader extra { "X-Extra: " + std::string(8181, 'v') + "\r\n" };
    config.cb_path_stream_reader                   = Reader::read;
    config.cb_path_stream_reader_param             = &path;
    config.cb_path_stream_reader_ctx_size          = sizeof(Reader::Context);
    config.cb_query_stream_reader                  = Reader::read;
    config.cb_query_stream_reader_param            = &query;
    config.cb_query_stream_reader_ctx_size         = sizeof(Reader::Context);
    config.cb_extra_headers_stream_reader          = Reader::read;
    config.cb_extra_headers_stream_reader_param    = &extra;
    config.cb_extra_headers_stream_reader_ctx_size = sizeof(Reader::Context);
    config.buffer_size_tx                          = 64;
    client                                         = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    char url[50] {};
    EXPECT_EQ(ESP_FAIL, esp_http_client_get_url(client, url, sizeof(url)));
    connect_ok();
    for (int i = 1; i <= 2; ++i)
    {
        m_tcp_read_queue.emplace(OK);
        ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
        EXPECT_EQ(
            "GET /" + path.value + "?" + query.value + " HTTP/1.1\r\n" + DEFAULT_HEADERS + "Content-Length: 0\r\n"
                + extra.value + "\r\n",
            take_request());
        for (const auto* reader : { &path, &query, &extra })
        {
            EXPECT_EQ(i, reader->opens);
            EXPECT_EQ(i, reader->closes);
            EXPECT_GT(reader->reads, i);
        }
    }
    EXPECT_EQ(1, count_event(HTTP_EVENT_ON_CONNECTED));
}

TEST_F(HttpTransaction, readers_require_context_storage_and_exclusive_path_or_query)
{
    config.cb_extra_headers_stream_reader = Reader::read;
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    config.cb_extra_headers_stream_reader_ctx_size = sizeof(Reader::Context);
    config.cb_path_stream_reader                   = Reader::read;
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    config.cb_path_stream_reader_ctx_size = sizeof(Reader::Context);
    config.cb_query_stream_reader         = Reader::read;
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    config.cb_query_stream_reader_ctx_size = sizeof(Reader::Context);
    config.path                            = "/conflict";
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    config.path  = nullptr;
    config.query = "conflict";
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    EXPECT_NE(std::string::npos, esp_log_wrapper_get_logs().find("Cannot use cb_query_stream_reader with query"));
}

TEST_F(HttpTransaction, stream_wrapper_reserves_terminator_and_leaves_full_buffer_untouched)
{
    Reader          reader { "abc" };
    Reader::Context ctx {};
    ASSERT_TRUE(http_stream_reader_wrap_open(Reader::read, &ctx, &reader));
    char   buf[]  = { 'x', 'y', 'z', '!' };
    size_t offset = 3;
    bool   full   = false;
    EXPECT_TRUE(http_stream_reader_wrap_read(Reader::read, &ctx, buf, 3, &offset, &full));
    EXPECT_TRUE(full);
    EXPECT_EQ('z', buf[2]);
    offset = 2;
    full   = false;
    EXPECT_TRUE(http_stream_reader_wrap_read(Reader::read, &ctx, buf, 3, &offset, &full));
    EXPECT_TRUE(full);
    EXPECT_EQ(2U, offset);
    EXPECT_STREQ("xy", buf);
    EXPECT_EQ('!', buf[3]);
    EXPECT_EQ(0, reader.reads);
    http_stream_reader_wrap_close(Reader::read, &ctx);
}

TEST_F(HttpTransaction, header_list_owns_string_values_and_borrows_stream_values)
{
    std::unique_ptr<http_header, decltype(&http_header_destroy)> headers(http_header_init(), http_header_destroy);
    ASSERT_NE(nullptr, headers);
    EXPECT_FALSE(http_header_is_exist(nullptr, "key"));
    EXPECT_EQ(ESP_ERR_INVALID_ARG, http_header_set_from_string(headers.get(), "invalid"));
    EXPECT_EQ(ESP_OK, http_header_set_from_string(headers.get(), "  X-Key :  a:b  "));
    EXPECT_TRUE(http_header_is_exist(headers.get(), "x-key"));
    EXPECT_EQ(1, http_header_count(headers.get()));
    Reader::Context           ctx {};
    Reader                    reader { "actual" };
    http_stream_reader_desc_t desc { Reader::read, &reader, &ctx };
    EXPECT_EQ(ESP_OK, http_header_set_from_stream(headers.get(), "X-KEY", &desc));
    EXPECT_EQ(1, http_header_count(headers.get()));
    EXPECT_EQ(ESP_OK, http_header_set_from_stream(headers.get(), "X-key", nullptr));
    EXPECT_EQ(ESP_ERR_NOT_FOUND, http_header_delete(headers.get(), "X-key"));
    EXPECT_EQ(0, http_header_count(headers.get()));
    EXPECT_EQ("actual", reader.value);
    EXPECT_EQ(0, reader.opens);
}

TEST_F(HttpTransaction, header_replacement_allocation_failure_can_be_retried)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    ASSERT_EQ(ESP_OK, esp_http_client_set_header(client, "X-id", "before"));
    m_malloc_fail_on_cnt = 1;
    EXPECT_EQ(ESP_ERR_NO_MEM, esp_http_client_set_header(client, "X-id", "after"));
    m_malloc_fail_on_cnt = 0;
    EXPECT_FALSE(esp_http_client_is_header_exist(client, "x-id"));
    EXPECT_EQ(ESP_OK, esp_http_client_set_header(client, "X-ID", "after"));
    EXPECT_TRUE(esp_http_client_is_header_exist(client, "X-id"));
    EXPECT_EQ(ESP_OK, esp_http_client_delete_header(client, "x-id"));
    EXPECT_EQ(ESP_ERR_NOT_FOUND, esp_http_client_delete_header(client, "x-id"));
}

TEST_F(HttpTransaction, partial_post_write_keeps_piece_offset_until_retry)
{
    config.is_async = true;
    config.method   = HTTP_METHOD_POST;
    client          = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    PostSource source { { "abcdef" } };
    ASSERT_EQ(ESP_OK, esp_http_client_set_cb_on_post_get_chunk(client, 6, PostSource::next, &source));
    connect_ok();
    m_tcp_read_queue.emplace(OK);
    ASSERT_EQ(ESP_ERR_HTTP_EAGAIN, esp_http_client_perform(client));
    EXPECT_NE(std::string::npos, take_request().find("Content-Length: 6\r\n"));
    m_tcp_write_ret_code.push(2);
    // A short positive write without EAGAIN is reported as a write error.
    ASSERT_EQ(ESP_ERR_HTTP_WRITE_DATA, esp_http_client_perform(client));
    EXPECT_EQ("ab", take_request());
    EXPECT_EQ(1U, source.calls);
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ("cdef", take_request());
    EXPECT_EQ(2U, source.calls);
    EXPECT_EQ(1, count_event(HTTP_EVENT_HEADERS_SENT));
}

TEST_F(HttpTransaction, disabling_authorization_retries_preserves_first_challenge)
{
    config.max_authorization_retries = -1;
    config.username                  = "user";
    config.password                  = "pass";
    client                           = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    addHttpRespHeader(HttpStatus_Unauthorized, 0, "WWW-Authenticate: Basic realm=\"gateway\"\r\n");
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(401, esp_http_client_get_status_code(client));
    EXPECT_EQ(1, count_event(HTTP_EVENT_HEADERS_SENT));
    EXPECT_EQ(std::string::npos, take_request().find("Authorization:"));
}

TEST_F(HttpTransaction, cannot_flush_pending_body_after_close)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    addHttpRespHeader(HttpStatus_Ok, 5);
    ASSERT_EQ(ESP_OK, esp_http_client_open(client, 0));
    ASSERT_EQ(5, esp_http_client_fetch_headers(client));
    EXPECT_EQ(5, esp_http_client_get_content_length(client));
    esp_http_client_close(client);
    int length = -1;
    EXPECT_EQ(ESP_FAIL, esp_http_client_flush_response(client, &length));
    EXPECT_EQ(-1, length);
}

TEST_F(HttpTransaction, rejects_oversized_host_at_init_and_when_replacing_an_existing_url)
{
    const std::string url = "http://" + std::string(ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN + 1, 'a') + "/test";
    config.host           = nullptr;
    config.url            = url.c_str();
    EXPECT_EQ(nullptr, esp_http_client_init(&config));
    config.url = "http://test.local/path";
    client     = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    EXPECT_EQ(ESP_ERR_INVALID_ARG, esp_http_client_set_url(client, url.c_str()));
    char current[64] {};
    EXPECT_EQ(ESP_OK, esp_http_client_get_url(client, current, sizeof(current)));
    EXPECT_STREQ(config.url, current);
}

TEST_F(HttpTransaction, changing_url_frees_old_host_copy_if_header_replacement_fails)
{
    client = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    m_malloc_fail_on_cnt = 2; // copy the old host, then fail duplicating the new Host header
    EXPECT_EQ(ESP_ERR_NO_MEM, esp_http_client_set_url(client, "http://new.local/"));
    m_malloc_fail_on_cnt = 0;
}

TEST_F(HttpTransaction, init_unwinds_partial_allocations_for_readers_and_both_transports)
{
    config.cb_extra_headers_stream_reader          = Reader::read;
    config.cb_extra_headers_stream_reader_ctx_size = sizeof(Reader::Context);
    config.cb_path_stream_reader                   = Reader::read;
    config.cb_path_stream_reader_ctx_size          = sizeof(Reader::Context);
    config.cb_query_stream_reader                  = Reader::read;
    config.cb_query_stream_reader_ctx_size         = sizeof(Reader::Context);
    // Ten client/parser allocations, three stream contexts, one transport
    // list and five allocations per transport (including its scheme).
    for (unsigned index = 1; index <= 24; ++index)
    {
        SCOPED_TRACE(index);
        m_malloc_cnt         = 0;
        m_malloc_fail_on_cnt = index;
        client               = esp_http_client_init(&config);
        m_malloc_fail_on_cnt = 0;
        ASSERT_EQ(nullptr, client);
        ASSERT_EQ(0, m_alloc_free_call_count);
    }
}

TEST_F(HttpTransaction, init_releases_buffers_and_headers_after_late_allocation_failure)
{
    config.buffer_size_tx          = 401;
    config.buffer_size             = 337;
    config.port                    = 81;
    const auto expect_init_failure = [this](size_t size, unsigned index) {
        SCOPED_TRACE(size);
        SCOPED_TRACE(index);
        m_start_failing_at_size = size;
        m_malloc_cnt            = 0;
        m_malloc_fail_on_cnt    = index;
        client                  = esp_http_client_init(&config);
        m_malloc_fail_on_cnt    = 0;
        ASSERT_EQ(nullptr, client);
        ASSERT_EQ(0, m_alloc_free_call_count);
    };
    expect_init_failure(config.buffer_size_tx, 1);
    expect_init_failure(config.buffer_size, 1);
    for (const bool use_url : { false, true })
    {
        SCOPED_TRACE(use_url);
        config.host = use_url ? nullptr : "test.local";
        config.url  = use_url ? "http://test.local:81/path" : nullptr;
        // Fail the formatted host, then the first default header item.
        expect_init_failure(sizeof("test.local:81"), 1);
        expect_init_failure(sizeof("test.local:81"), 2);
    }
}

TEST_F(HttpTransaction, digest_releases_intermediates_on_each_formatting_or_allocation_failure)
{
    char                 method[]    = "GET";
    char                 algorithm[] = "MD5-sess";
    char                 realm[]     = "gateway";
    char                 nonce[]     = "nonce";
    char                 qop[]       = "auth-int";
    esp_http_auth_data_t auth { method, algorithm, "path", realm, nonce, qop, nullptr, 1, 1 };
    // Three working buffers, five formatted inputs, then the resulting header.
    for (unsigned index = 1; index <= 9; ++index)
    {
        SCOPED_TRACE(index);
        m_malloc_cnt         = 0;
        m_malloc_fail_on_cnt = index;
        char* header         = http_auth_digest("user", "password", &auth);
        m_malloc_fail_on_cnt = 0;
        EXPECT_EQ(nullptr, header);
        free(header);
        ASSERT_EQ(0, m_alloc_free_call_count);
    }
    auth.qop             = nullptr;
    m_malloc_cnt         = 0;
    m_malloc_fail_on_cnt = 7; // response formatting without qop
    char* header         = http_auth_digest("user", "password", &auth);
    m_malloc_fail_on_cnt = 0;
    EXPECT_EQ(nullptr, header);
    free(header);
}

TEST_F(HttpTransaction, missing_header_names_do_not_insert_items_or_take_ownership_of_the_reader)
{
    std::unique_ptr<http_header, decltype(&http_header_destroy)> headers(http_header_init(), http_header_destroy);
    ASSERT_NE(nullptr, headers);
    Reader                    reader { "value" };
    Reader::Context           ctx {};
    http_stream_reader_desc_t desc { Reader::read, &reader, &ctx };
    EXPECT_NE(ESP_OK, http_header_set(headers.get(), nullptr, "value"));
    EXPECT_NE(ESP_OK, http_header_set_from_stream(headers.get(), nullptr, &desc));
    EXPECT_EQ(0, http_header_count(headers.get()));
    EXPECT_EQ(0, reader.opens);
    EXPECT_EQ(0, reader.closes);
}

TEST_F(HttpTransaction, a_failed_token_read_never_sends_an_incomplete_request)
{
    // Establish the number of token reads with a real request, then fail
    // each one in turn, including every separator and the final blank line.
    config.path           = "api";
    config.query          = "id=1";
    config.buffer_size_tx = 512;
    client                = esp_http_client_init(&config);
    ASSERT_NE(nullptr, client);
    connect_ok();
    m_tcp_read_queue.emplace(OK);
    ASSERT_EQ(ESP_OK, esp_http_client_perform(client));
    EXPECT_EQ(
        std::string("GET /api?id=1 HTTP/1.1\r\n") + DEFAULT_HEADERS + "Content-Length: 0\r\n\r\n",
        take_request());
    const size_t total = m_token_reads;
    ASSERT_GT(total, 0U);
    cleanup();
    for (size_t failure = 1; failure <= total; ++failure)
    {
        SCOPED_TRACE(failure);
        events.clear();
        m_token_reads     = 0;
        m_fail_token_read = failure;
        client            = esp_http_client_init(&config);
        ASSERT_NE(nullptr, client);
        connect_ok();
        ASSERT_EQ(ESP_ERR_HTTP_WRITE_DATA, esp_http_client_perform(client));
        EXPECT_EQ(failure, m_token_reads);
        EXPECT_TRUE(m_tcp_write_queue.empty());
        EXPECT_EQ(0, count_event(HTTP_EVENT_HEADERS_SENT));
        EXPECT_EQ(0, count_event(HTTP_EVENT_ON_FINISH));
        EXPECT_EQ(1, count_event(HTTP_EVENT_DISCONNECTED));
        cleanup();
    }
}
} // namespace
