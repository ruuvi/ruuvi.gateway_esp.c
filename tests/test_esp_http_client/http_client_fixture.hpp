#ifndef RUUVI_HTTP_CLIENT_FIXTURE_HPP
#define RUUVI_HTTP_CLIENT_FIXTURE_HPP

#include <cstdint>
#include <memory>
#include <queue>
#include <string>
#include <vector>
#include "gtest/gtest.h"
#include "esp_http_client.h"
#include "esp_tls.h"
#include "http_event.hpp"

class TcpWriteRecord
{
public:
    std::vector<char> m_data;
    bool              m_is_buf_null;
    int               m_len;
    int               m_timeout_ms;

    TcpWriteRecord(const char* buffer, int len, int timeout_ms);

    std::string
    getDataStr() const;
};

class TcpReadRecord
{
public:
    std::vector<char> m_data;
    esp_err_t         m_res;
    size_t            m_offset;
    int               m_errno = 0;

    explicit TcpReadRecord(const std::string& resp);
};

class TestEspHttpClient : public ::testing::Test
{
public:
    void
    SetUp() override;

    void
    TearDown() override;

    esp_tls_last_error_t        m_connect_error {};
    int                         m_socket_errno          = 0;
    int                         m_write_errno           = 0;
    size_t                      m_start_failing_at_size = 0;
    size_t                      m_token_reads           = 0;
    size_t                      m_fail_token_read       = 0;
    esp_transport_handle_t      m_transport             = nullptr;
    esp_transport_ssl_buf_cfg_t m_tls_buffers {};
    bool                        m_accept_buffers = true;

    TestEspHttpClient();

    ~TestEspHttpClient() override;

    bool                                   m_flag_alloc_counting_enabled;
    int                                    m_alloc_free_call_count;
    uint32_t                               m_malloc_cnt;
    uint32_t                               m_malloc_fail_on_cnt;
    std::queue<int>                        m_tcp_connect_ret_code;
    std::queue<int>                        m_tcp_connect_async_ret_code;
    std::queue<int>                        m_tcp_write_ret_code;
    std::queue<TcpWriteRecord>             m_tcp_write_queue;
    std::queue<TcpReadRecord>              m_tcp_read_queue;
    std::queue<std::shared_ptr<HttpEvent>> m_http_event_queue;
    std::string                            m_custom_stream_reader_path;
    std::string                            m_custom_stream_reader_query;
    std::string                            m_custom_stream_reader_header_val;
    std::string                            m_custom_stream_reader_headers;

    std::string
    addHttpReqHeader(
        const esp_http_client_config_t& config,
        const std::string&              extra_header1 = "",
        const std::string&              content       = "",
        const std::string&              extra_header2 = "");

    void
    addHttpRespHeader(
        HttpStatus_Code    httpStatusCode,
        size_t             resp_content_data_len = 0,
        const std::string& extra_header          = "");

    std::string
    addHttpRespHeaderAndData(
        HttpStatus_Code    httpStatusCode,
        const std::string& resp_content_data,
        const std::string& extra_header = "");
};

#endif
