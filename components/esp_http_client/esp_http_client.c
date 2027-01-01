// Copyright 2015-2018 Espressif Systems (Shanghai) PTE LTD
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at

//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.


#include <string.h>

#include "esp_system.h"
#define LOG_LOCAL_LEVEL 3
#include "esp_log.h"

#include "http_header.h"
#include "esp_transport.h"
#include "esp_transport_tcp.h"
#include "http_utils.h"
#include "http_auth.h"
#include "esp_http_client_stream.h"
#include "sdkconfig.h"
#include "esp_http_client.h"
#include "errno.h"
#include "esp_crt_bundle.h"
#include "snprintf_with_esp_err_desc.h"

#ifdef CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS
#include "esp_transport_ssl.h"
#endif

static const char *TAG = "HTTP_CLIENT";

/**
 * HTTP Buffer
 */
typedef struct {
    char *data;         /*!< The HTTP data received from the server */
    int len;            /*!< The HTTP data len received from the server */
    char *raw_data;     /*!< The HTTP data after decoding */
    int raw_len;        /*!< The HTTP data len after decoding */
    char *output_ptr;   /*!< The destination address of the data to be copied to after decoding */
} esp_http_buffer_t;

/**
 * private HTTP Data structure
 */
typedef struct {
    http_header_handle_t headers;       /*!< http header */
    esp_http_buffer_t   *buffer;        /*!< data buffer as linked list */
    int                 status_code;    /*!< status code (integer) */
    int                 content_length; /*!< data length */
    int                 chunk_length;   /*!< chunk length */
    int                 data_offset;    /*!< offset to http data (Skip header) */
    int                 data_process;   /*!< data processed */
    int                 method;         /*!< http method */
    bool                is_chunked;
} esp_http_data_t;

typedef struct {
    char                         *scheme;
    char                         *host;
    int                          port;
    char                         *username;
    char                         *password;
    char                         *path;
    http_stream_reader_desc_t    stream_reader_desc_path;
    char                         *query;
    http_stream_reader_desc_t    stream_reader_desc_query;
    char                         *cert_pem;
    esp_http_client_method_t     method;
    esp_http_client_auth_type_t  auth_type;
    esp_http_client_transport_t  transport_type;
    int                          max_store_header_size;
} connection_info_t;

typedef enum {
    HTTP_STATE_UNINIT = 0,
    HTTP_STATE_INIT,
    HTTP_STATE_CONNECTING,
    HTTP_STATE_CONNECTED,
    HTTP_STATE_REQ_COMPLETE_HEADER,
    HTTP_STATE_REQ_COMPLETE_DATA,
    HTTP_STATE_RES_COMPLETE_HEADER,
    HTTP_STATE_RES_COMPLETE_DATA,
    HTTP_STATE_CLOSE
} esp_http_state_t;

typedef enum req_send_stage_e {
    REQ_SEND_STAGE_INIT = 0,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_METHOD,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_METHOD_SEPARATOR,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PATH_STARTING_SLASH,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PATH,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY_SEPARATOR,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PROTOCOL_SEPARATOR,
    REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PROTOCOL,
    REQ_SEND_STAGE_GEN_FIRST_LINE_EOL,
    REQ_SEND_STAGE_GEN_HTTP_HEADERS,
    REQ_SEND_STAGE_FINISHED,
} req_send_stage_e;

typedef struct req_send_state_t {
    req_send_stage_e stage;
    http_header_generate_state_t header_gen_state;
} req_send_state_t;

typedef union esp_http_client_stream_reader_ctx {
    struct {
        http_stream_reader_string_ctx_t context;
    } ctx_str;
} esp_http_client_stream_reader_ctx_t;

/**
 * HTTP client class
 */
struct esp_http_client {
    int                         redirect_counter;
    int                         max_redirection_count;
    int                         max_authorization_retries;
    int                         process_again;
    struct http_parser          *parser;
    struct http_parser_settings *parser_settings;
    esp_transport_list_handle_t     transport_list;
    esp_transport_handle_t          transport;
    esp_http_data_t                 *request;
    esp_http_data_t                 *response;
    void                        *user_data;
    esp_http_auth_data_t        *auth_data;
    const char                  *post_data;
    char                        *location;
    char                        *auth_header;
    char                        *current_header_key;
    char                        *current_header_value;
    int                         post_len;
    connection_info_t           connection_info;
    bool                        is_chunk_complete;
    esp_http_state_t            state;
    http_event_handle_cb        event_handler;
    int                         timeout_ms;
    int                         buffer_size_rx;
    int                         buffer_size_tx;
    bool                        disable_auto_redirect;
    esp_http_client_event_t     event;
    int                         data_written_index;
    ssize_t                     data_write_left;
    bool                        is_async;
    esp_transport_keep_alive_t  keep_alive_cfg;
    req_send_state_t            req_send_state;
    esp_http_client_cb_on_post_get_chunk cb_on_post_get_chunk;
    void* p_cb_on_post_get_chunk_user_data;
    http_stream_last_call_t stream_reader_last_call;
    http_stream_reader_desc_t stream_reader_desc_extra_headers;
    http_stream_reader_string_ctx_t stream_reader_string_ctx;
};

typedef struct esp_http_client esp_http_client_t;

static esp_err_t _clear_connection_info(esp_http_client_handle_t client);
/**
 * Default settings
 */
#define DEFAULT_HTTP_PORT (80)
#define DEFAULT_HTTPS_PORT (443)

static const char *DEFAULT_HTTP_USER_AGENT = "Ruuvi Gateway HTTP Client/1.0";
static const char *DEFAULT_HTTP_PROTOCOL = "HTTP/1.1";
static const int DEFAULT_MAX_REDIRECT = 10;
static const int DEFAULT_MAX_AUTH_RETRIES = 10;
static const int DEFAULT_TIMEOUT_MS = 15000;
static const int DEFAULT_KEEP_ALIVE_IDLE = 5;
static const int DEFAULT_KEEP_ALIVE_INTERVAL= 5;
static const int DEFAULT_KEEP_ALIVE_COUNT= 3;

static const char *HTTP_METHOD_MAPPING[] = {
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "NOTIFY",
    "SUBSCRIBE",
    "UNSUBSCRIBE",
    "OPTIONS",
    "COPY",
    "MOVE",
    "LOCK",
    "UNLOCK",
    "PROPFIND",
    "PROPPATCH",
    "MKCOL"
};

static esp_err_t esp_http_client_request_send(esp_http_client_handle_t const client, const ssize_t write_len);
static esp_err_t esp_http_client_connect(esp_http_client_handle_t client);
static esp_err_t esp_http_client_send_post_data(esp_http_client_handle_t client);

static esp_err_t http_dispatch_event(esp_http_client_t *client, esp_http_client_event_id_t event_id, void *data, int len)
{
    esp_http_client_event_t *event = &client->event;

    ESP_LOGD(TAG, "%s: client->state=%d, event=%d", __func__, client->state, event_id);

    if (client->event_handler) {
        event->event_id = event_id;
        event->user_data = client->user_data;
        event->data = data;
        event->data_len = len;
        return client->event_handler(event);
    }
    return ESP_OK;
}

static int http_on_message_begin(http_parser *parser)
{
    esp_http_client_t *client = parser->data;
    ESP_LOGD(TAG, "on_message_begin");

    client->response->is_chunked = false;
    client->is_chunk_complete = false;
    return 0;
}

static int http_on_url(http_parser *parser, const char *at, size_t length)
{
    ESP_LOGD(TAG, "http_on_url");
    return 0;
}

static int http_on_status(http_parser *parser, const char *at, size_t length)
{
    return 0;
}

static int http_on_header_event(esp_http_client_handle_t client)
{
    if (client->current_header_key != NULL && client->current_header_value != NULL) {
        ESP_LOGD(TAG, "HEADER=%s:%s", client->current_header_key, client->current_header_value);
        client->event.header_key = client->current_header_key;
        client->event.header_value = client->current_header_value;
        http_dispatch_event(client, HTTP_EVENT_ON_HEADER, NULL, 0);
        free(client->current_header_key);
        free(client->current_header_value);
        client->current_header_key = NULL;
        client->current_header_value = NULL;
    }
    return 0;
}

static int http_on_header_field(http_parser *parser, const char *at, size_t length)
{
    esp_http_client_t *client = parser->data;
    http_on_header_event(client);
    http_utils_append_string(&client->current_header_key, at, length);

    return 0;
}

static int http_on_header_value(http_parser *parser, const char *at, size_t length)
{
    esp_http_client_handle_t client = parser->data;
    if (client->current_header_key == NULL) {
        return 0;
    }
    if (strcasecmp(client->current_header_key, "Location") == 0) {
        http_utils_append_string(&client->location, at, length);
    } else if (strcasecmp(client->current_header_key, "Transfer-Encoding") == 0
               && memcmp(at, "chunked", length) == 0) {
        client->response->is_chunked = true;
    } else if (strcasecmp(client->current_header_key, "WWW-Authenticate") == 0) {
        http_utils_append_string(&client->auth_header, at, length);
    }
    http_utils_append_string(&client->current_header_value, at, length);
    return 0;
}

static int http_on_headers_complete(http_parser *parser)
{
    esp_http_client_handle_t client = parser->data;
    http_on_header_event(client);
    client->response->status_code = parser->status_code;
    client->response->data_offset = parser->nread;
    client->response->content_length = parser->content_length;
    client->response->data_process = 0;
    ESP_LOGI(TAG, "http_on_headers_complete, status=%d, offset=%d, nread=%d", parser->status_code, client->response->data_offset, parser->nread);
    client->state = HTTP_STATE_RES_COMPLETE_HEADER;
    return 0;
}

static int http_on_body(http_parser *parser, const char *at, size_t length)
{
    esp_http_client_t *client = parser->data;
    ESP_LOGD(TAG, "http_on_body %zd", length);
    client->response->buffer->raw_data = (char *)at;
    if (client->response->buffer->output_ptr) {
        memcpy(client->response->buffer->output_ptr, (char *)at, length);
        client->response->buffer->output_ptr += length;
    }

    client->response->data_process += length;
    client->response->buffer->raw_len += length;
    http_dispatch_event(client, HTTP_EVENT_ON_DATA, (void *)at, length);
    return 0;
}

static int http_on_message_complete(http_parser *parser)
{
    ESP_LOGD(TAG, "http_on_message_complete, parser=%p", parser);
    esp_http_client_handle_t client = parser->data;
    client->is_chunk_complete = true;
    return 0;
}

static int http_on_chunk_complete(http_parser *parser)
{
    ESP_LOGD(TAG, "http_on_chunk_complete");
    return 0;
}

static int http_on_chunk_header(http_parser *parser)
{
    esp_http_client_handle_t client = parser->data;
    client->response->chunk_length = parser->content_length;
    ESP_LOGD(TAG, "http_on_chunk_header, chunk_length");
    return 0;
}

esp_err_t esp_http_client_set_header(esp_http_client_handle_t client, const char *key, const char *value)
{
    return http_header_set(client->request->headers, key, value);
}

esp_err_t esp_http_client_set_header_from_stream(esp_http_client_handle_t client, const char *key,
                                                 const http_stream_reader_desc_t *const p_stream_reader_desc)
{
    return http_header_set_from_stream(client->request->headers, key, p_stream_reader_desc);
}

bool esp_http_client_is_header_exist(esp_http_client_handle_t client, const char *key) {
    return http_header_is_exist(client->request->headers, key);
}

esp_err_t esp_http_client_delete_header(esp_http_client_handle_t client, const char *key)
{
    return http_header_delete(client->request->headers, key);
}

esp_err_t esp_http_client_get_username(esp_http_client_handle_t client, char **value)
{
    if (client == NULL || value == NULL) {
        ESP_LOGE(TAG, "client or value must not be NULL");
        return ESP_ERR_INVALID_ARG;
    }
    *value = client->connection_info.username;
    return ESP_OK;
}

esp_err_t esp_http_client_set_username(esp_http_client_handle_t client, const char *username)
{
    if (client == NULL) {
        ESP_LOGE(TAG, "client must not be NULL");
        return ESP_ERR_INVALID_ARG;
    }
    if (client->connection_info.username != NULL) {
        free(client->connection_info.username);
    }
    client->connection_info.username = username ? strdup(username) : NULL;
    return ESP_OK;
}

esp_err_t esp_http_client_get_password(esp_http_client_handle_t client, char **value)
{
    if (client == NULL || value == NULL) {
        ESP_LOGE(TAG, "client or value must not be NULL");
        return ESP_ERR_INVALID_ARG;
    }
    *value = client->connection_info.password;
    return ESP_OK;
}

esp_err_t esp_http_client_set_password(esp_http_client_handle_t client, char *password)
{
    if (client == NULL) {
        ESP_LOGE(TAG, "client must not be NULL");
        return ESP_ERR_INVALID_ARG;
    }
    if (client->connection_info.password != NULL) {
        memset(client->connection_info.password, 0, strlen(client->connection_info.password));
        free(client->connection_info.password);
    }
    client->connection_info.password = password ? strdup(password) : NULL;
    return ESP_OK;
}

esp_err_t esp_http_client_set_authtype(esp_http_client_handle_t client, esp_http_client_auth_type_t auth_type)
{
    if (client == NULL) {
        ESP_LOGE(TAG, "client must not be NULL");
        return ESP_ERR_INVALID_ARG;
    }
    client->connection_info.auth_type = auth_type;
    return ESP_OK;
}

static esp_err_t _set_config(esp_http_client_handle_t client, const esp_http_client_config_t *config)
{
    client->connection_info.method = config->method;
    client->connection_info.port = config->port;
    client->connection_info.auth_type = config->auth_type;
    client->event_handler = config->event_handler;
    client->timeout_ms = config->timeout_ms;
    client->max_redirection_count = config->max_redirection_count;
    client->max_authorization_retries = config->max_authorization_retries;
    client->user_data = config->user_data;
    client->buffer_size_rx = config->buffer_size;
    client->buffer_size_tx = config->buffer_size_tx;
    client->disable_auto_redirect = config->disable_auto_redirect;
    client->stream_reader_desc_extra_headers.p_cb = config->cb_extra_headers_stream_reader;
    client->stream_reader_desc_extra_headers.p_param = config->cb_extra_headers_stream_reader_param;

    if (config->buffer_size == 0) {
        client->buffer_size_rx = DEFAULT_HTTP_BUF_SIZE;
    }

    if (config->buffer_size_tx == 0) {
        client->buffer_size_tx = DEFAULT_HTTP_BUF_SIZE;
    }

    if (client->max_redirection_count == 0) {
        client->max_redirection_count = DEFAULT_MAX_REDIRECT;
    }

    if (client->max_authorization_retries == 0) {
        client->max_authorization_retries = DEFAULT_MAX_AUTH_RETRIES;
    } else if (client->max_authorization_retries == -1) {
        client->max_authorization_retries = 0;
    }

    if (NULL != config->cb_path_stream_reader) {
        if (NULL != config->path) {
            ESP_LOGE(TAG, "Cannot use cb_path_stream_reader with path, path should be NULL");
            return ESP_ERR_INVALID_ARG;
        }
        if ((NULL != client->connection_info.username) && (NULL != client->auth_data) &&
                (HTTP_AUTH_TYPE_DIGEST == client->connection_info.auth_type)) {
            ESP_LOGE(TAG, "Cannot use cb_path_stream_reader with digest authentication");
            return ESP_ERR_INVALID_ARG;
        }
        client->connection_info.path = NULL;
        client->connection_info.stream_reader_desc_path.p_cb = config->cb_path_stream_reader;
        client->connection_info.stream_reader_desc_path.p_param = config->cb_path_stream_reader_param;
    } else {
        if (NULL != config->path) {
            client->connection_info.path = strdup((config->path[0] == '/') ? &config->path[1] : config->path);
        } else {
            client->connection_info.path = strdup("");
        }
        HTTP_MEM_CHECK(TAG, client->connection_info.path, {
            return ESP_ERR_NO_MEM;
        });
    }

    if (config->host) {
        const size_t host_len = strlen(config->host);
        if (host_len > ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN) {
            ESP_LOGE(TAG, "Hostname '%s' is too long (%zu bytes), max length is %u",
                config->host, host_len, ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN);
            _clear_connection_info(client);
            return ESP_ERR_INVALID_ARG;
        }
        client->connection_info.host = strdup(config->host);

        HTTP_MEM_CHECK(TAG, client->connection_info.host, {
            _clear_connection_info(client);
            return ESP_ERR_NO_MEM;
        });
    }

    if (config->cb_query_stream_reader) {
        if (NULL != config->query) {
            ESP_LOGE(TAG, "Cannot use cb_query_stream_reader with query, query should be NULL");
            return ESP_ERR_INVALID_ARG;
        }
        client->connection_info.query = NULL;
        client->connection_info.stream_reader_desc_query.p_cb = config->cb_query_stream_reader;
        client->connection_info.stream_reader_desc_query.p_param = config->cb_query_stream_reader_param;
    } else {
        if (config->query) {
            client->connection_info.query = strdup(config->query);
            HTTP_MEM_CHECK(TAG, client->connection_info.query, {
                _clear_connection_info(client);
                return ESP_ERR_NO_MEM;
            });
        }
    }

    if (config->username) {
        client->connection_info.username = strdup(config->username);
        HTTP_MEM_CHECK(TAG, client->connection_info.username, {
            _clear_connection_info(client);
            return ESP_ERR_NO_MEM;
        });
    }

    if (config->password) {
        client->connection_info.password = strdup(config->password);
        HTTP_MEM_CHECK(TAG, client->connection_info.password, {
            _clear_connection_info(client);
            return ESP_ERR_NO_MEM;
        });
    }

    if (config->transport_type == HTTP_TRANSPORT_OVER_SSL) {
        http_utils_assign_string(&client->connection_info.scheme, "https", -1);
        if (client->connection_info.port == 0) {
            client->connection_info.port = DEFAULT_HTTPS_PORT;
        }
    } else {
        http_utils_assign_string(&client->connection_info.scheme, "http", -1);
        if (client->connection_info.port == 0) {
            client->connection_info.port = DEFAULT_HTTP_PORT;
        }
    }
    if (client->timeout_ms == 0) {
        client->timeout_ms = DEFAULT_TIMEOUT_MS;
    }
    if (config->is_async) {
        client->is_async = true;
    }

    return ESP_OK;
}

static esp_err_t _clear_connection_info(esp_http_client_handle_t client)
{
    if (client->connection_info.path) {
        free(client->connection_info.path);
    }
    free(client->connection_info.host);
    if (client->connection_info.query) {
        free(client->connection_info.query);
    }
    free(client->connection_info.username);
    if (client->connection_info.password) {
        memset(client->connection_info.password, 0, strlen(client->connection_info.password));
        free(client->connection_info.password);
    }
    free(client->connection_info.scheme);
    memset(&client->connection_info, 0, sizeof(connection_info_t));
    return ESP_OK;
}

static esp_err_t _clear_auth_data(esp_http_client_handle_t client)
{
    if (client->auth_data == NULL) {
        return ESP_FAIL;
    }

    free(client->auth_data->method);
    free(client->auth_data->realm);
    free(client->auth_data->algorithm);
    free(client->auth_data->qop);
    free(client->auth_data->nonce);
    free(client->auth_data->opaque);
    memset(client->auth_data, 0, sizeof(esp_http_auth_data_t));
    return ESP_OK;
}

static esp_err_t esp_http_client_prepare(esp_http_client_handle_t client)
{
    client->process_again = 0;
    client->response->data_process = 0;
    client->req_send_state.stage = REQ_SEND_STAGE_INIT;
    http_parser_init(client->parser, HTTP_RESPONSE);
    if (client->connection_info.username) {
        char *auth_response = NULL;

        if (client->connection_info.auth_type == HTTP_AUTH_TYPE_BASIC) {
            auth_response = http_auth_basic(client->connection_info.username, client->connection_info.password);
        } else if (client->connection_info.auth_type == HTTP_AUTH_TYPE_DIGEST && client->auth_data) {
            client->auth_data->uri = client->connection_info.path;
            client->auth_data->cnonce = ((uint64_t)esp_random() << 32) + esp_random();
            auth_response = http_auth_digest(client->connection_info.username, client->connection_info.password, client->auth_data);
            client->auth_data->nc ++;
        }

        if (auth_response) {
            ESP_LOGD(TAG, "auth_response=%s", auth_response);
            esp_http_client_set_header(client, "Authorization", auth_response);
            free(auth_response);
        }
    }
    return ESP_OK;
}

static char *_get_host_header(char *host, int port)
{
    int err = 0;
    char *host_name;
    if (port != DEFAULT_HTTP_PORT && port != DEFAULT_HTTPS_PORT) {
        err = asprintf(&host_name, "%s:%d", host, port);
    } else {
        err = asprintf(&host_name, "%s", host);
    }
    if (err == -1) {
        return NULL;
    }
    return host_name;
}

esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t *config)
{

    esp_http_client_handle_t client;
    esp_transport_handle_t tcp = NULL;
    char *host_name;
    bool _success;

    _success = (
                   (client                         = calloc(1, sizeof(esp_http_client_t)))           &&
                   (client->parser                 = calloc(1, sizeof(struct http_parser)))          &&
                   (client->parser_settings        = calloc(1, sizeof(struct http_parser_settings))) &&
                   (client->auth_data              = calloc(1, sizeof(esp_http_auth_data_t)))        &&
                   (client->request                = calloc(1, sizeof(esp_http_data_t)))             &&
                   (client->request->headers       = http_header_init())                             &&
                   (client->request->buffer        = calloc(1, sizeof(esp_http_buffer_t)))           &&
                   (client->response               = calloc(1, sizeof(esp_http_data_t)))             &&
                   (client->response->headers      = http_header_init())                             &&
                   (client->response->buffer       = calloc(1, sizeof(esp_http_buffer_t))));

    if (!_success) {
        ESP_LOGE(TAG, "Error allocate memory");
        goto error;
    }
    if (NULL != config->cb_extra_headers_stream_reader) {
        if (0 == config->cb_extra_headers_stream_reader_ctx_size) {
            ESP_LOGE(TAG, "cb_extra_headers_stream_reader_ctx_size must be greater than 0 when cb_extra_headers_stream_reader is set");
            goto error;
        }
        client->stream_reader_desc_extra_headers.p_ctx = calloc(1, config->cb_extra_headers_stream_reader_ctx_size);
        if (NULL == client->stream_reader_desc_extra_headers.p_ctx) {
            ESP_LOGE(TAG, "Error allocate memory for extra headers stream reader context");
            goto error;
        }
    }
    if (NULL != config->cb_path_stream_reader)
    {
        if (0 == config->cb_path_stream_reader_ctx_size) {
            ESP_LOGE(TAG, "cb_path_stream_reader_ctx_size must be greater than 0 when cb_path_stream_reader is set");
            goto error;
        }
        client->connection_info.stream_reader_desc_path.p_ctx = calloc(1, config->cb_path_stream_reader_ctx_size);
        if (NULL == client->connection_info.stream_reader_desc_path.p_ctx) {
            ESP_LOGE(TAG, "Error allocate memory for path stream reader context");
            goto error;
        }
    }
    if (NULL != config->cb_query_stream_reader)
    {
        if (0 == config->cb_query_stream_reader_ctx_size) {
            ESP_LOGE(TAG, "cb_query_stream_reader_ctx_size must be greater than 0 when cb_query_stream_reader is set");
            goto error;
        }
        client->connection_info.stream_reader_desc_query.p_ctx = calloc(1, config->cb_query_stream_reader_ctx_size);
        if (NULL == client->connection_info.stream_reader_desc_query.p_ctx) {
            ESP_LOGE(TAG, "Error allocate memory for query stream reader context");
            goto error;
        }
    }

    _success = (
                   (client->transport_list = esp_transport_list_init()) &&
                   (tcp = esp_transport_tcp_init()) &&
                   (esp_transport_set_default_port(tcp, DEFAULT_HTTP_PORT) == ESP_OK) &&
                   (esp_transport_list_add(client->transport_list, tcp, "http") == ESP_OK)
               );
    if (!_success) {
        ESP_LOGE(TAG, "Error initialize transport");
        // Ownership transfers to the list only after a successful add.
        esp_transport_destroy(tcp);
        goto error;
    }
    if (config->keep_alive_enable == true) {
        client->keep_alive_cfg.keep_alive_enable = true;
        client->keep_alive_cfg.keep_alive_idle = (config->keep_alive_idle == 0) ? DEFAULT_KEEP_ALIVE_IDLE : config->keep_alive_idle;
        client->keep_alive_cfg.keep_alive_interval = (config->keep_alive_interval == 0) ? DEFAULT_KEEP_ALIVE_INTERVAL : config->keep_alive_interval;
        client->keep_alive_cfg.keep_alive_count =  (config->keep_alive_count == 0) ? DEFAULT_KEEP_ALIVE_COUNT : config->keep_alive_count;
        esp_transport_tcp_set_keep_alive(tcp, &client->keep_alive_cfg);
    }
#ifdef CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS
    esp_transport_handle_t ssl = NULL;
    _success = (
                   (ssl = esp_transport_ssl_init()) &&
                   (esp_transport_set_default_port(ssl, DEFAULT_HTTPS_PORT) == ESP_OK) &&
                   (esp_transport_list_add(client->transport_list, ssl, "https") == ESP_OK)
               );

    if (!_success) {
        ESP_LOGE(TAG, "Error initialize SSL Transport");
        esp_transport_destroy(ssl);
        goto error;
    }

    if (config->use_global_ca_store == true) {
        esp_transport_ssl_enable_global_ca_store(ssl);
    } else if (config->cert_pem) {
        esp_transport_ssl_set_cert_data(ssl, config->cert_pem, strlen(config->cert_pem));
    } else {
        esp_transport_ssl_crt_bundle_attach(ssl, &esp_crt_bundle_attach);
    }

    if (config->client_cert_pem) {
        esp_transport_ssl_set_client_cert_data(ssl, config->client_cert_pem, strlen(config->client_cert_pem));
    }

    if (config->client_key_pem) {
        esp_transport_ssl_set_client_key_data(ssl, config->client_key_pem, strlen(config->client_key_pem));
    }

    if (config->skip_cert_common_name_check) {
        esp_transport_ssl_skip_common_name_check(ssl);
    }

    if (config->keep_alive_enable == true) {
        esp_transport_ssl_set_keep_alive(ssl, &client->keep_alive_cfg);
    }
    ESP_LOGI(TAG, "%s: esp_transport_ssl_set_buffer: ssl_in_buf %zu bytes (content %zu bytes), ssl_out_buf %zu bytes (content %zu bytes)",
             __func__, config->ssl_buf_cfg.ssl_in_buf_len, config->ssl_buf_cfg.ssl_in_content_len,
             config->ssl_buf_cfg.ssl_out_buf_len, config->ssl_buf_cfg.ssl_out_content_len);
    ESP_LOGD(TAG, "%s: esp_transport_ssl_set_buffer: ssl_in_buf=%p, ssl_out_buf=%p",
             __func__, config->ssl_buf_cfg.p_ssl_in_buf, config->ssl_buf_cfg.p_ssl_out_buf);
    if (!esp_transport_ssl_set_buffer(ssl, &config->ssl_buf_cfg)) {
        ESP_LOGE(TAG, "%s: esp_transport_ssl_set_buffer failed: ssl_in_buf=%p %zu bytes (content %zu bytes), ssl_out_buf=%p %zu bytes (content %zu bytes)",
                 __func__, config->ssl_buf_cfg.p_ssl_in_buf, config->ssl_buf_cfg.ssl_in_buf_len, config->ssl_buf_cfg.ssl_in_content_len,
                 config->ssl_buf_cfg.p_ssl_out_buf, config->ssl_buf_cfg.ssl_out_buf_len, config->ssl_buf_cfg.ssl_out_content_len);
        goto error;
    }
#endif

    if (_set_config(client, config) != ESP_OK) {
        ESP_LOGE(TAG, "Error set configurations");
        goto error;
    }
    _success = (
                   (client->request->buffer->data  = malloc(client->buffer_size_tx))  &&
                   (client->response->buffer->data = malloc(client->buffer_size_rx))
               );

    if (!_success) {
        ESP_LOGE(TAG, "Allocation failed");
        goto error;
    }

    const char *user_agent = config->user_agent == NULL ? DEFAULT_HTTP_USER_AGENT : config->user_agent;

    if (config->host != NULL) {
        host_name = _get_host_header(client->connection_info.host, client->connection_info.port);
        if (host_name == NULL) {
            ESP_LOGE(TAG, "Failed to allocate memory for host header");
            goto error;
        }
        _success = (
            (esp_http_client_set_header(client, "User-Agent", user_agent) == ESP_OK) &&
            (esp_http_client_set_header(client, "Host", host_name) == ESP_OK)
        );
        free(host_name);
        if (!_success) {
            ESP_LOGE(TAG, "Error while setting default configurations");
            goto error;
        }
    } else if (config->url != NULL) {
        if (esp_http_client_set_url(client, config->url) != ESP_OK) {
            ESP_LOGE(TAG, "Failed to set URL");
            goto error;
        }
        host_name = _get_host_header(client->connection_info.host, client->connection_info.port);
        if (host_name == NULL) {
            ESP_LOGE(TAG, "Failed to allocate memory for host header");
            goto error;
        }

        _success = (
                    (esp_http_client_set_header(client, "User-Agent", user_agent) == ESP_OK) &&
                    (esp_http_client_set_header(client, "Host", host_name) == ESP_OK)
                );

        free(host_name);
        if (!_success) {
            ESP_LOGE(TAG, "Error while setting default configurations");
            goto error;
        }
    } else {
        ESP_LOGE(TAG, "config should have either URL or host & path");
        goto error;
    }

    client->parser_settings->on_message_begin = http_on_message_begin;
    client->parser_settings->on_url = http_on_url;
    client->parser_settings->on_status = http_on_status;
    client->parser_settings->on_header_field = http_on_header_field;
    client->parser_settings->on_header_value = http_on_header_value;
    client->parser_settings->on_headers_complete = http_on_headers_complete;
    client->parser_settings->on_body = http_on_body;
    client->parser_settings->on_message_complete = http_on_message_complete;
    client->parser_settings->on_chunk_complete = http_on_chunk_complete;
    client->parser_settings->on_chunk_header = http_on_chunk_header;
    client->parser->data = client;
    client->event.client = client;

    ESP_LOGD(TAG, "%s: Set client->state: %s", __func__, "HTTP_STATE_INIT");
    client->state = HTTP_STATE_INIT;
    return client;
error:
    esp_http_client_cleanup(client);
    return NULL;
}

esp_err_t esp_http_client_cleanup(esp_http_client_handle_t client)
{
    ESP_LOGD(TAG, "esp_http_client_cleanup");
    if (client == NULL) {
        return ESP_FAIL;
    }
    esp_http_client_close(client);
    if (client->transport_list) {
        esp_transport_list_destroy(client->transport_list);
    }
    if (client->request) {
        if (client->request->headers) {
            http_header_destroy(client->request->headers);
        }
        if (client->request->buffer) {
            free(client->request->buffer->data);
        }
        free(client->request->buffer);
        free(client->request);
    }
    if (client->response) {
        if (client->response->headers) {
            http_header_destroy(client->response->headers);
        }
        if (client->response->buffer) {
            free(client->response->buffer->data);
        }
        free(client->response->buffer);
        free(client->response);
    }

    free(client->parser);
    free(client->parser_settings);
    if (client->connection_info.stream_reader_desc_path.p_ctx) {
        free(client->connection_info.stream_reader_desc_path.p_ctx);
    }
    if (client->connection_info.stream_reader_desc_query.p_ctx) {
        free(client->connection_info.stream_reader_desc_query.p_ctx);
    }
    _clear_connection_info(client);
    _clear_auth_data(client);
    free(client->auth_data);
    free(client->current_header_key);
    free(client->location);
    free(client->auth_header);
    if (client->stream_reader_desc_extra_headers.p_ctx) {
        free(client->stream_reader_desc_extra_headers.p_ctx);
    }
    free(client);
    return ESP_OK;
}

esp_err_t esp_http_client_set_redirection(esp_http_client_handle_t client)
{
    if (client == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (client->location == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    ESP_LOGD(TAG, "Redirect to %s", client->location);
    return esp_http_client_set_url(client, client->location);
}

static esp_err_t esp_http_check_response(esp_http_client_handle_t client)
{
    if (client->response->status_code >= HttpStatus_Ok && client->response->status_code < HttpStatus_MultipleChoices) {
        return ESP_OK;
    }
    if (client->redirect_counter >= client->max_redirection_count || client->disable_auto_redirect) {
        ESP_LOGE(TAG, "Error, reach max_redirection_count count=%d", client->redirect_counter);
        return ESP_ERR_HTTP_MAX_REDIRECT;
    }
    switch (client->response->status_code) {
        case HttpStatus_MovedPermanently:
        case HttpStatus_Found:
        case HttpStatus_TemporaryRedirect:
            esp_http_client_set_redirection(client);
            client->redirect_counter ++;
            client->process_again = 1;
            break;
        case HttpStatus_Unauthorized:
            esp_http_client_add_auth(client);
    }
    return ESP_OK;
}

esp_err_t esp_http_client_set_url(esp_http_client_handle_t client, const char *url)
{
    char *old_host = NULL;
    struct http_parser_url purl;
    int old_port;

    if (client == NULL || url == NULL) {
        ESP_LOGE(TAG, "client or url must not NULL");
        return ESP_ERR_INVALID_ARG;
    }

    http_parser_url_init(&purl);

    int parser_status = http_parser_parse_url(url, strlen(url), 0, &purl);

    if (parser_status != 0) {
        ESP_LOGE(TAG, "Error parse url %s", url);
        return ESP_ERR_INVALID_ARG;
    }
    if (client->connection_info.host) {
        old_host = strdup(client->connection_info.host);
    }
    old_port = client->connection_info.port;

    if (purl.field_data[UF_HOST].len) {
        if (purl.field_data[UF_HOST].len > ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN) {
            ESP_LOGE(TAG, "Hostname '%.*s' is too long (%u bytes), max length is %u",
                purl.field_data[UF_HOST].len,
                url + purl.field_data[UF_HOST].off,
                purl.field_data[UF_HOST].len,
                ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN);
            free(old_host);
            return ESP_ERR_INVALID_ARG;
        }
        http_utils_assign_string(&client->connection_info.host, url + purl.field_data[UF_HOST].off, purl.field_data[UF_HOST].len);
        HTTP_MEM_CHECK(TAG, client->connection_info.host, {
            free(old_host);
            return ESP_ERR_NO_MEM;
        });
    }
    // Close the connection if host was changed
    if (old_host && client->connection_info.host
            && strcasecmp(old_host, (const void *)client->connection_info.host) != 0) {
        ESP_LOGD(TAG, "New host assign = %s", client->connection_info.host);
        if (esp_http_client_set_header(client, "Host", client->connection_info.host) != ESP_OK) {
            free(old_host);
            return ESP_ERR_NO_MEM;
        }
        esp_http_client_close(client);
    }

    if (old_host) {
        free(old_host);
        old_host = NULL;
    }

    if (purl.field_data[UF_SCHEMA].len) {
        http_utils_assign_string(&client->connection_info.scheme, url + purl.field_data[UF_SCHEMA].off, purl.field_data[UF_SCHEMA].len);
        HTTP_MEM_CHECK(TAG, client->connection_info.scheme, return ESP_ERR_NO_MEM);

        if (strcasecmp(client->connection_info.scheme, "http") == 0) {
            client->connection_info.port = DEFAULT_HTTP_PORT;
        } else if (strcasecmp(client->connection_info.scheme, "https") == 0) {
            client->connection_info.port = DEFAULT_HTTPS_PORT;
        }
    }

    if (purl.field_data[UF_PORT].len) {
        client->connection_info.port = strtol((const char*)(url + purl.field_data[UF_PORT].off), NULL, 10);
    }

    if (old_port != client->connection_info.port) {
        esp_http_client_close(client);
    }

    if (purl.field_data[UF_USERINFO].len) {
        char *user_info = NULL;
        http_utils_assign_string(&user_info,
                          url + purl.field_data[UF_USERINFO].off,
                                 purl.field_data[UF_USERINFO].len);
        if (user_info) {
            const char * const username = user_info;
            char *password = strchr(user_info, ':');
            if (password) {
                *password = 0;
                password ++;
                http_utils_assign_string(&client->connection_info.password, password, -1);
                HTTP_MEM_CHECK(TAG, client->connection_info.password, return ESP_ERR_NO_MEM);
            }
            http_utils_assign_string(&client->connection_info.username, username, -1);
            HTTP_MEM_CHECK(TAG, client->connection_info.username, return ESP_ERR_NO_MEM);
            free(user_info);
        } else {
            return ESP_ERR_NO_MEM;
        }
    }

    //Reset path and query if there are no information
    if (purl.field_data[UF_PATH].len) {
        http_utils_assign_string(&client->connection_info.path,
                                 url + purl.field_data[UF_PATH].off + 1, // Skip the leading '/'
                                 purl.field_data[UF_PATH].len - 1);
    } else {
        free(client->connection_info.path);
        client->connection_info.path = strdup("");
    }
    HTTP_MEM_CHECK(TAG, client->connection_info.path, return ESP_ERR_NO_MEM);

    if (purl.field_data[UF_QUERY].len) {
        http_utils_assign_string(&client->connection_info.query,
                                 url + purl.field_data[UF_QUERY].off,
                                 purl.field_data[UF_QUERY].len);
        HTTP_MEM_CHECK(TAG, client->connection_info.query, return ESP_ERR_NO_MEM);
    } else if (client->connection_info.query) {
        free(client->connection_info.query);
        client->connection_info.query = NULL;
    }

    return ESP_OK;
}

bool esp_http_client_config_set_from_url(esp_http_client_config_t *const p_cfg,
                                         char *const url)
{
    if (p_cfg == NULL || url == NULL) {
        ESP_LOGE(TAG, "%s: p_cfg or url must not be NULL", __func__);
        return false;
    }
    if (NULL != p_cfg->host) {
        ESP_LOGE(TAG, "%s: host should be NULL", __func__);
        return false;
    }

    struct http_parser_url purl;
    http_parser_url_init(&purl);

    const int parser_status = http_parser_parse_url(url, strlen(url), 0, &purl);
    if (parser_status != 0) {
        ESP_LOGE(TAG, "%s: Error parse url %s", __func__, url);
        return false;
    }

    if (purl.field_data[UF_SCHEMA].len) {
        char* p_schema = url + purl.field_data[UF_SCHEMA].off;
        p_schema[purl.field_data[UF_SCHEMA].len] = '\0';

        if (strcasecmp(p_schema, "http") == 0) {
            p_cfg->port = DEFAULT_HTTP_PORT;
            p_cfg->transport_type = HTTP_TRANSPORT_OVER_TCP;
        } else if (strcasecmp(p_schema, "https") == 0) {
            p_cfg->port = DEFAULT_HTTPS_PORT;
            p_cfg->transport_type = HTTP_TRANSPORT_OVER_SSL;
        } else
        {
            ESP_LOGE(TAG, "%s: Unsupported URL schema '%s'", __func__, p_schema);
            return false;
        }
    } else {
        p_cfg->port = DEFAULT_HTTP_PORT;
        p_cfg->transport_type = HTTP_TRANSPORT_OVER_TCP;
    }

    if (0 == purl.field_data[UF_HOST].len) {
        ESP_LOGE(TAG, "%s: Host is missing in URL '%s'", __func__, url);
        return false;
    }
    if (purl.field_data[UF_HOST].len > ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN) {
        ESP_LOGE(TAG, "%s: Hostname '%.*s' is too long (%u bytes), max length is %u",
            __func__,
            purl.field_data[UF_HOST].len,
            url + purl.field_data[UF_HOST].off,
            purl.field_data[UF_HOST].len,
            ESP_HTTP_CLIENT_MAX_HOSTNAME_LEN);
        return false;
    }
    char * p_host = url + purl.field_data[UF_HOST].off;
    p_host[purl.field_data[UF_HOST].len] = '\0';
    p_cfg->host = p_host;

    if (purl.field_data[UF_PORT].len) {
        char* p_port = url + purl.field_data[UF_PORT].off;
        p_port[purl.field_data[UF_PORT].len] = '\0';
        char* p_end = NULL;
        p_cfg->port = strtol(p_port, &p_end, 10);
        if ((p_end == p_port) || (*p_end != '\0')) {
            ESP_LOGE(TAG, "%s: Invalid port '%s' in URL '%s'", __func__, p_port, url);
            return false;
        }
    }

    if (purl.field_data[UF_USERINFO].len) {
        char *user_info = url + purl.field_data[UF_USERINFO].off;
        user_info[purl.field_data[UF_USERINFO].len] = '\0';
        char *username = user_info;
        char *password = strchr(user_info, ':');
        if (password) {
            *password = 0;
            password ++;
            p_cfg->password = password;
        }
        p_cfg->username = username;
    }

    if (purl.field_data[UF_PATH].len) {
        char* p_path = url + purl.field_data[UF_PATH].off;
        p_path[purl.field_data[UF_PATH].len] = '\0';
        p_cfg->path = p_path + 1; // Skip the leading '/'
    } else {
        p_cfg->path = NULL;
    }

    if (purl.field_data[UF_QUERY].len) {
        char* p_query = url + purl.field_data[UF_QUERY].off;
        p_query[purl.field_data[UF_QUERY].len] = '\0';
        p_cfg->query = p_query;
    } else {
        p_cfg->query = NULL;
    }

    return true;
}

esp_err_t esp_http_client_set_method(esp_http_client_handle_t client, esp_http_client_method_t method)
{
    client->connection_info.method = method;
    return ESP_OK;
}

static int esp_http_client_get_data(esp_http_client_handle_t client)
{
    if (client->state < HTTP_STATE_RES_COMPLETE_HEADER) {
        ESP_LOGE(TAG, "%s: client->state(%d) < HTTP_STATE_RES_COMPLETE_HEADER(%d)",
                 __func__, client->state, HTTP_STATE_RES_COMPLETE_HEADER);
        return ESP_FAIL;
    }

    esp_http_buffer_t *res_buffer = client->response->buffer;

    ESP_LOGD(TAG, "data_process=%d, content_length=%d", client->response->data_process, client->response->content_length);

    int rlen = esp_transport_read(client->transport, res_buffer->data, client->buffer_size_rx, client->timeout_ms);
    ESP_LOGD(TAG, "esp_transport_read: rlen=%d", rlen);
    if (rlen > 0) {
        http_parser_execute(client->parser, client->parser_settings, res_buffer->data, rlen);
    }
    if (ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN == rlen) {
        ESP_LOGW(TAG, "%s: esp_transport_read: connection closed by peer (FIN)", __func__);
    } else if (rlen < 0) {
        str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(esp_transport_translate_error(rlen));
        ESP_LOGE(TAG, "%s: esp_transport_read failed, res=-0x%04x(%d): %s",
            __func__, -rlen, rlen, (NULL != err_desc.buf) ? err_desc.buf : "");
        str_buf_free_buf(&err_desc);
    }
    return rlen;
}

bool esp_http_client_is_complete_data_received(esp_http_client_handle_t client)
{
    if (client->response->is_chunked) {
        if (!client->is_chunk_complete) {
            ESP_LOGD(TAG, "Chunks were not completely read");
            return false;
        }
    } else {
        if (client->response->data_process != client->response->content_length) {
            ESP_LOGD(TAG, "Data processed %d != Data specified in content length %d", client->response->data_process, client->response->content_length);
            return false;
        }
    }
    return true;
}

int esp_http_client_read(esp_http_client_handle_t client, char *buffer, int len)
{
    esp_http_buffer_t *res_buffer = client->response->buffer;

    int rlen = ESP_FAIL, ridx = 0;
    if (res_buffer->raw_len) {
        int remain_len = client->response->buffer->raw_len;
        if (remain_len > len) {
            remain_len = len;
        }
        memcpy(buffer, res_buffer->raw_data, remain_len);
        res_buffer->raw_len -= remain_len;
        res_buffer->raw_data += remain_len;
        ridx = remain_len;
    }
    int need_read = len - ridx;
    bool is_data_remain = true;
    while (need_read > 0 && is_data_remain) {
        if (client->response->is_chunked) {
            is_data_remain = !client->is_chunk_complete;
        } else {
            is_data_remain = client->response->data_process < client->response->content_length;
        }
        ESP_LOGD(TAG, "is_data_remain=%d, is_chunked=%d, content_length=%d", is_data_remain, client->response->is_chunked, client->response->content_length);
        if (!is_data_remain) {
            break;
        }
        int byte_to_read = need_read;
        if (byte_to_read > client->buffer_size_rx) {
            byte_to_read = client->buffer_size_rx;
        }
        errno = 0;
        rlen = esp_transport_read(client->transport, res_buffer->data, byte_to_read, client->timeout_ms);
        ESP_LOGD(TAG, "need_read=%d, byte_to_read=%d, rlen=%d, ridx=%d", need_read, byte_to_read, rlen, ridx);

        if (rlen <= 0) {
            if (rlen < 0) {
                str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(esp_transport_translate_error(rlen));
                ESP_LOGE(TAG, "%s: esp_transport_read failed, res=-0x%04x(%d): %s",
                    __func__, -rlen, rlen, err_desc.buf ? err_desc.buf : "");
                str_buf_free_buf(&err_desc);
            }
            if (errno != 0) {
                esp_log_level_t sev = ESP_LOG_WARN;
                /* On connection close from server, recv should ideally return 0 but we have error conversion
                 * in `tcp_transport` SSL layer which translates it `-1` and hence below additional checks */
                if (rlen == -1 && errno == ENOTCONN && client->response->is_chunked) {
                    /* Explicit call to parser for invoking `message_complete` callback */
                    http_parser_execute(client->parser, client->parser_settings, res_buffer->data, 0);
                    /* ...and lowering the message severity, as closed connection from server side is expected in chunked transport */
                    sev = ESP_LOG_DEBUG;
                }
                ESP_LOG_LEVEL(sev, TAG, "esp_transport_read returned:%d and errno:%d ", rlen, errno);
            }
            if (rlen < 0 && ridx == 0 && !esp_http_client_is_complete_data_received(client)) {
                return ESP_FAIL;
            } else {
                return ridx;
            }
        }
        res_buffer->output_ptr = buffer + ridx;
        http_parser_execute(client->parser, client->parser_settings, res_buffer->data, rlen);
        ridx += res_buffer->raw_len;
        need_read -= res_buffer->raw_len;

        res_buffer->raw_len = 0; //clear
        res_buffer->output_ptr = NULL;
    }

    return ridx;
}

esp_err_t esp_http_client_perform(esp_http_client_handle_t client)
{
    esp_err_t err;
    ESP_LOGD(TAG, "%s: client->state=%d, is_async=%d", __func__, client->state, client->is_async);
    do {
        if (client->process_again) {
            esp_http_client_prepare(client);
        }
        switch (client->state) {
        /* In case of blocking esp_http_client_perform(), the following states will fall through one after the after;
           in case of non-blocking esp_http_client_perform(), if there is an error condition, like EINPROGRESS or EAGAIN,
           then the esp_http_client_perform() API will return ESP_ERR_HTTP_EAGAIN error. The user may call
           esp_http_client_perform API again, and for this reason, we maintain the states */
            case HTTP_STATE_INIT:
                if ((err = esp_http_client_prepare(client)) != ESP_OK) {
                    ESP_LOGE(TAG, "Failed to initialize request data");
                    esp_http_client_close(client);
                    return err;
                }
                ESP_LOGD(TAG, "Begin connect to: %s://%s:%d", client->connection_info.scheme, client->connection_info.host, client->connection_info.port);
                client->transport = esp_transport_list_get_transport(client->transport_list, client->connection_info.scheme);
                ESP_LOGD(TAG, "%s: client->transport=%p", __func__, client->transport);
                if (client->transport == NULL) {
                    ESP_LOGE(TAG, "No transport found");
#ifndef CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS
                    if (strcasecmp(client->connection_info.scheme, "https") == 0) {
                        ESP_LOGE(TAG, "Please enable HTTPS at menuconfig to allow requesting via https");
                    }
#endif
                    return ESP_ERR_HTTP_INVALID_TRANSPORT;
                }

                ESP_LOGD(TAG, "%s: Set client->state: %s", __func__, "HTTP_STATE_CONNECTING");
                client->state = HTTP_STATE_CONNECTING;
                /* falls through */
#if defined(__GNUC__) && (__GNUC__ >= 7)
                __attribute__((fallthrough));
#endif
            case HTTP_STATE_CONNECTING:
                if (client->is_async) {
                    ESP_LOGD(TAG, "%s: esp_transport_connect_async", __func__);
                    const esp_transport_async_connect_result_e ret = esp_transport_connect_async(
                        client->transport,
                        client->connection_info.host,
                        client->connection_info.port,
                        client->timeout_ms);
                    ESP_LOGD(TAG, "%s: esp_transport_connect_async: res=%d", __func__, ret);
                    if (ret == ESP_TRANSPORT_ASYNC_CONNECT_RESULT_ERROR) {
                        esp_tls_error_handle_t err_handle = esp_transport_get_error_handle(client->transport);
                        if (NULL != err_handle) {
                            int esp_tls_code = 0;
                            int esp_tls_flags = 0;
                            esp_err_t esp_tls_last_esp_err = esp_tls_get_and_clear_last_error(
                                err_handle,
                                &esp_tls_code,
                                &esp_tls_flags);
                            const int sock_errno = esp_transport_get_errno(client->transport);
                            if (0 != esp_tls_last_esp_err) {
                                str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(esp_tls_last_esp_err);
                                ESP_LOGE(
                                    TAG,
                                    "Connection failed: error=0x%04X(%d) (%s)",
                                    esp_tls_last_esp_err,
                                    esp_tls_last_esp_err,
                                    (NULL != err_desc.buf) ? err_desc.buf : "");
                                str_buf_free_buf(&err_desc);
                                err_desc = esp_err_to_name_with_alloc_str_buf(esp_tls_code);
                                ESP_LOGE(
                                    TAG,
                                    "Connection failed: esp_tls_code=-0x%04X(%d) (%s)",
                                    -esp_tls_code,
                                    esp_tls_code,
                                    (NULL != err_desc.buf) ? err_desc.buf : "");
                                str_buf_free_buf(&err_desc);
                                return (0 != esp_tls_code) ? esp_tls_code : esp_tls_last_esp_err;
                            }
                            if (0 != sock_errno) {
                                str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(sock_errno);
                                ESP_LOGE(
                                    TAG,
                                    "Connection failed: sock_errno=%d (%s)",
                                    sock_errno,
                                    (NULL != err_desc.buf) ? err_desc.buf : "");
                                str_buf_free_buf(&err_desc);
                                return sock_errno;
                            }
                            ESP_LOGE(TAG, "Connection failed: Connection timeout");
                            return ESP_ERR_HTTP_CONNECT;
                        }
                        return ESP_ERR_HTTP_CONNECT;
                    }
                    if (ret == ESP_TRANSPORT_ASYNC_CONNECT_RESULT_IN_PROGRESS) {
                        ESP_LOGD(TAG, "Connection not yet established");
                        return ESP_ERR_HTTP_EAGAIN;
                    }
                } else {
                    ESP_LOGD(TAG, "%s: esp_transport_connect", __func__);
                    if (esp_transport_connect(
                            client->transport,
                            client->connection_info.host,
                            client->connection_info.port,
                            client->timeout_ms)
                        != ESP_TRANSPORT_SYNC_CONNECT_RESULT_CONNECTED)
                    {
                        ESP_LOGE(TAG, "Connection failed, sock < 0");
                        return ESP_ERR_HTTP_CONNECT;
                    }
                    ESP_LOGD(TAG, "%s: esp_transport_connect: connected", __func__);
                }
                ESP_LOGD(TAG, "%s: Set client->state: %s", __func__, "HTTP_STATE_CONNECTED");
                client->state = HTTP_STATE_CONNECTED;
                client->data_write_left = 0;
                client->req_send_state.stage = REQ_SEND_STAGE_INIT;
                http_dispatch_event(client, HTTP_EVENT_ON_CONNECTED, NULL, 0);
                /* falls through */
#if defined(__GNUC__) && (__GNUC__ >= 7)
                __attribute__((fallthrough));
#endif
            case HTTP_STATE_CONNECTED:
                if ((err = esp_http_client_request_send(client, client->post_len)) != ESP_OK) {
                    if (client->is_async && errno == EAGAIN) {
                        ESP_LOGD(TAG, "%s: HTTP_STATE_CONNECTED: esp_http_client_request_send: ESP_ERR_HTTP_EAGAIN", __func__);
                        return ESP_ERR_HTTP_EAGAIN;
                    }
                    ESP_LOGE(TAG, "%s: HTTP_STATE_CONNECTED: esp_http_client_request_send: err %d", __func__, err);
                    return err;
                }
                /* falls through */
#if defined(__GNUC__) && (__GNUC__ >= 7)
                __attribute__((fallthrough));
#endif
            case HTTP_STATE_REQ_COMPLETE_HEADER:
                ESP_LOGD(TAG, "%s: HTTP_STATE_REQ_COMPLETE_HEADER: esp_http_client_send_post_data", __func__);
                if ((err = esp_http_client_send_post_data(client)) != ESP_OK) {
                    if (client->is_async && ((err == ESP_ERR_HTTP_EAGAIN) || (errno == EAGAIN))) {
                        ESP_LOGD(TAG, "%s: HTTP_STATE_REQ_COMPLETE_HEADER: esp_http_client_send_post_data: ESP_ERR_HTTP_EAGAIN", __func__);
                        return ESP_ERR_HTTP_EAGAIN;
                    }
                    ESP_LOGE(TAG, "%s: HTTP_STATE_REQ_COMPLETE_HEADER: esp_http_client_send_post_data: err %d", __func__, err);
                    return err;
                }
                /* falls through */
#if defined(__GNUC__) && (__GNUC__ >= 7)
                __attribute__((fallthrough));
#endif
            case HTTP_STATE_REQ_COMPLETE_DATA:
                ESP_LOGD(TAG, "%s: HTTP_STATE_REQ_COMPLETE_DATA: esp_http_client_fetch_headers", __func__);
                if ((err = esp_http_client_fetch_headers(client)) < 0) {
                    if (client->is_async && errno == EAGAIN) {
                        ESP_LOGD(TAG, "%s: HTTP_STATE_REQ_COMPLETE_DATA: esp_http_client_fetch_headers: ESP_ERR_HTTP_EAGAIN", __func__);
                        return ESP_ERR_HTTP_EAGAIN;
                    }
                    ESP_LOGE(TAG, "%s: HTTP_STATE_REQ_COMPLETE_DATA: esp_http_client_fetch_headers: err %d", __func__, err);
                    return ESP_ERR_HTTP_FETCH_HEADER;
                }
                /* falls through */
#if defined(__GNUC__) && (__GNUC__ >= 7)
                __attribute__((fallthrough));
#endif
            case HTTP_STATE_RES_COMPLETE_HEADER:
                if ((err = esp_http_check_response(client)) != ESP_OK) {
                    ESP_LOGE(TAG, "%s: Error response, err %d", __func__, err);
                    return err;
                }
                ESP_LOGD(TAG, "HTTP_STATE_RES_COMPLETE_HEADER: is_chunked=%d, is_chunk_complete=%d",
                         client->response->is_chunked, client->is_chunk_complete);
                bool flag_error = false;
                if (client->connection_info.method != HTTP_METHOD_HEAD) {
                    while (client->response->is_chunked && !client->is_chunk_complete) {
                        const int rlen = esp_http_client_get_data(client);
                        if (rlen <= 0) {
                            if (client->is_async && errno == EAGAIN) {
                                ESP_LOGD(TAG, "%s: HTTP_STATE_RES_COMPLETE_HEADER: esp_http_client_get_data: ESP_ERR_HTTP_EAGAIN", __func__);
                                return ESP_ERR_HTTP_EAGAIN;
                            }
                            ESP_LOGD(TAG, "Read finish or server requests close");
                            if ((0 != rlen) && (ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN != rlen)) {
                                ESP_LOGE(TAG, "%s: esp_http_client_get_data failed, res=-0x%04x(%d)",
                                    __func__, -rlen, rlen);
                                flag_error = true;
                            }
                            break;
                        }
                    }
                    while (client->response->data_process < client->response->content_length) {
                        const int rlen = esp_http_client_get_data(client);
                        if (rlen <= 0) {
                            if (client->is_async && errno == EAGAIN) {
                                ESP_LOGD(TAG, "%s: HTTP_STATE_RES_COMPLETE_HEADER: esp_http_client_get_data: ESP_ERR_HTTP_EAGAIN", __func__);
                                return ESP_ERR_HTTP_EAGAIN;
                            }
                            ESP_LOGD(TAG, "Read finish or server requests close");
                            if ((0 != rlen) && (ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN != rlen)) {
                                ESP_LOGE(TAG, "%s: esp_http_client_get_data failed, res=-0x%04x(%d)",
                                    __func__, -rlen, rlen);
                                flag_error = true;
                            }
                            break;
                        }
                    }
                }
                if (flag_error) {
                    http_dispatch_event(client, HTTP_EVENT_ERROR, NULL, 0);
                    return ESP_ERR_HTTP_READ_DATA;
                }
                http_dispatch_event(client, HTTP_EVENT_ON_FINISH, NULL, 0);

                client->response->buffer->raw_len = 0;
                if (!http_should_keep_alive(client->parser)) {
                    ESP_LOGD(TAG, "Close connection");
                    esp_http_client_close(client);
                } else {
                    if (client->state > HTTP_STATE_CONNECTED) {
                        ESP_LOGD(TAG, "%s: Set client->state: %s", __func__, "HTTP_STATE_CONNECTED");
                        client->state = HTTP_STATE_CONNECTED;
                        client->req_send_state.stage = REQ_SEND_STAGE_INIT;
                    }
                }
                break;
            default:
                break;
        }
    } while (client->process_again);
    return ESP_OK;
}

int esp_http_client_fetch_headers(esp_http_client_handle_t client)
{
    if (client->state < HTTP_STATE_REQ_COMPLETE_HEADER) {
        return ESP_FAIL;
    }

    client->state = HTTP_STATE_REQ_COMPLETE_DATA;
    esp_http_buffer_t *buffer = client->response->buffer;
    client->response->status_code = -1;

    while (client->state < HTTP_STATE_RES_COMPLETE_HEADER) {
        ESP_LOGD(TAG, "%s: esp_transport_read", __func__);
        buffer->len = esp_transport_read(client->transport, buffer->data, client->buffer_size_rx, client->timeout_ms);
        ESP_LOGD(TAG, "%s: esp_transport_read, len=%d", __func__, buffer->len);
        if (buffer->len < 0) {
            str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(esp_transport_translate_error(buffer->len));
            ESP_LOGE(TAG, "%s: esp_transport_read failed, res=-0x%04x(%d): %s",
                __func__, -buffer->len, buffer->len, err_desc.buf ? err_desc.buf : "");
            str_buf_free_buf(&err_desc);
            return ESP_FAIL;
        }
        if (0 == buffer->len) {
            ESP_LOGD(TAG, "%s: esp_transport_read: no data", __func__);
            return ESP_FAIL;
        }
        http_parser_execute(client->parser, client->parser_settings, buffer->data, buffer->len);
    }
    ESP_LOGD(TAG, "content_length = %d", client->response->content_length);
    if (client->response->content_length <= 0) {
        client->response->is_chunked = true;
        return 0;
    }
    return client->response->content_length;
}

static esp_err_t esp_http_client_connect(esp_http_client_handle_t client)
{
    esp_err_t err;

    if (client->state == HTTP_STATE_UNINIT) {
        ESP_LOGE(TAG, "Client has not been initialized");
        return ESP_ERR_INVALID_STATE;
    }

    if ((err = esp_http_client_prepare(client)) != ESP_OK) {
        ESP_LOGE(TAG, "Failed to initialize request data");
        esp_http_client_close(client);
        return err;
    }

    if (client->state < HTTP_STATE_CONNECTED) {
        ESP_LOGD(TAG, "Begin connect to: %s://%s:%d", client->connection_info.scheme, client->connection_info.host, client->connection_info.port);
        client->transport = esp_transport_list_get_transport(client->transport_list, client->connection_info.scheme);
        ESP_LOGD(TAG, "%s: client->transport=%p", __func__, client->transport);
        if (client->transport == NULL) {
            ESP_LOGE(TAG, "No transport found");
#ifndef CONFIG_ESP_HTTP_CLIENT_ENABLE_HTTPS
            if (strcasecmp(client->connection_info.scheme, "https") == 0) {
                ESP_LOGE(TAG, "Please enable HTTPS at menuconfig to allow requesting via https");
            }
#endif
            return ESP_ERR_HTTP_INVALID_TRANSPORT;
        }
        if (!client->is_async) {
            ESP_LOGD(TAG, "%s: esp_transport_connect", __func__);
            if (esp_transport_connect(client->transport, client->connection_info.host, client->connection_info.port,
                                      client->timeout_ms) != ESP_TRANSPORT_SYNC_CONNECT_RESULT_CONNECTED) {
                ESP_LOGE(TAG, "Connection failed, sock < 0");
                return ESP_ERR_HTTP_CONNECT;
            }
        } else {
            ESP_LOGD(TAG, "%s: esp_transport_connect_async", __func__);
            const esp_transport_async_connect_result_e ret = esp_transport_connect_async(
                client->transport,
                client->connection_info.host,
                client->connection_info.port,
                client->timeout_ms);
            if (ret == ESP_TRANSPORT_ASYNC_CONNECT_RESULT_ERROR) {
                int esp_tls_code = 0;
                int esp_tls_flags = 0;
                const esp_err_t esp_tls_last_esp_err = esp_tls_get_and_clear_last_error(
                    esp_transport_get_error_handle(client->transport),
                    &esp_tls_code,
                    &esp_tls_flags);
                const int sock_errno = esp_transport_get_errno(client->transport);
                if (0 != esp_tls_last_esp_err) {
                    str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(esp_tls_last_esp_err);
                    ESP_LOGE(
                        TAG,
                        "Connection failed: error=0x%04X(%d) (%s)",
                        esp_tls_last_esp_err,
                        esp_tls_last_esp_err,
                        (NULL != err_desc.buf) ? err_desc.buf : "");
                    str_buf_free_buf(&err_desc);
                    err_desc = esp_err_to_name_with_alloc_str_buf(esp_tls_code);
                    ESP_LOGE(
                        TAG,
                        "Connection failed: esp_tls_code=-0x%04X(%d) (%s)",
                        -esp_tls_code,
                        esp_tls_code,
                        (NULL != err_desc.buf) ? err_desc.buf : "");
                    str_buf_free_buf(&err_desc);
                    if (0 != esp_tls_code) {
                        return esp_tls_code;
                    }
                    return esp_tls_last_esp_err;
                }
                if (0 != sock_errno) {
                    str_buf_t err_desc = esp_err_to_name_with_alloc_str_buf(sock_errno);
                    ESP_LOGE(
                        TAG,
                        "Connection failed: sock_errno=%d (%s)",
                        sock_errno,
                        (NULL != err_desc.buf) ? err_desc.buf : "");
                    str_buf_free_buf(&err_desc);
                    return sock_errno;
                }
                ESP_LOGE(TAG, "Connection failed: Unknown error");
                return ESP_ERR_HTTP_CONNECT;
            } else if (ret == ESP_TRANSPORT_ASYNC_CONNECT_RESULT_IN_PROGRESS) {
                ESP_LOGD(TAG, "Connection not yet established");
                return ESP_ERR_HTTP_CONNECTING;
            }
        }
        ESP_LOGD(TAG, "%s: Set client->state: %s", __func__, "HTTP_STATE_CONNECTED");
        client->state = HTTP_STATE_CONNECTED;
        http_dispatch_event(client, HTTP_EVENT_ON_CONNECTED, NULL, 0);
    }
    return ESP_OK;
}

static bool gen_req_token_from_str(esp_http_client_handle_t const client, const char *const p_str,
                                   size_t *const p_buf_ofs, bool *const p_is_buf_full) {
    http_stream_reader_string_ctx_t* const p_ctx = &client->stream_reader_string_ctx;
    if (NULL == p_ctx->p_str) {
        http_stream_reader_string_open(p_ctx, p_str);
        client->stream_reader_last_call.cb_stream_reader = &http_stream_reader_string;
        client->stream_reader_last_call.p_ctx = p_ctx;
    }
    const bool res = http_stream_reader_wrap_read_string(p_ctx,
                                   client->request->buffer->data,
                                   client->buffer_size_tx,
                                   p_buf_ofs,
                                   p_is_buf_full);
    if (!res) {
        http_stream_reader_string_close(p_ctx);
        client->stream_reader_last_call.cb_stream_reader = NULL;
        return false;
    }
    if (!*p_is_buf_full) {
        http_stream_reader_string_close(p_ctx);
        client->stream_reader_last_call.cb_stream_reader = NULL;
    }
    return true;
}

static ssize_t esp_http_client_generate_request(esp_http_client_handle_t const client, const ssize_t write_len) {
    bool flag_buf_full = false;
    size_t buf_ofs = 0;
    while (!flag_buf_full) {
        switch (client->req_send_state.stage) {
            case REQ_SEND_STAGE_INIT:
                if (write_len >= 0) {
                    http_header_set_format(client->request->headers, "Content-Length", "%zd", write_len);
                } else {
                    esp_http_client_set_header(client, "Transfer-Encoding", "chunked");
                    esp_http_client_set_method(client, HTTP_METHOD_POST);
                }
                client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_METHOD;
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_METHOD:
                if (!gen_req_token_from_str(
                        client,
                        HTTP_METHOD_MAPPING[client->connection_info.method],
                        &buf_ofs,
                        &flag_buf_full))
                {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_METHOD_SEPARATOR;
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_METHOD_SEPARATOR:
                if (!gen_req_token_from_str(client, " ", &buf_ofs, &flag_buf_full)) {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PATH_STARTING_SLASH;
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PATH_STARTING_SLASH:
                if (!gen_req_token_from_str(client, "/", &buf_ofs, &flag_buf_full)) {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PATH;
                    if (NULL != client->connection_info.stream_reader_desc_path.p_cb) {
                        if (!http_stream_reader_wrap_open(client->connection_info.stream_reader_desc_path.p_cb,
                                                          client->connection_info.stream_reader_desc_path.p_ctx,
                                                          client->connection_info.stream_reader_desc_path.p_param)) {
                            return -1;
                        }
                        client->stream_reader_last_call.cb_stream_reader = client->connection_info.stream_reader_desc_path.p_cb;
                        client->stream_reader_last_call.p_ctx = client->connection_info.stream_reader_desc_path.p_ctx;
                    }
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PATH:
                if (NULL != client->connection_info.stream_reader_desc_path.p_cb) {
                    const bool res = http_stream_reader_wrap_read(client->connection_info.stream_reader_desc_path.p_cb,
                                                                  client->connection_info.stream_reader_desc_path.p_ctx,
                                                                  client->request->buffer->data,
                                                                  client->buffer_size_tx,
                                                                  &buf_ofs,
                                                                  &flag_buf_full);
                    if (!res) {
                        http_stream_reader_wrap_close(client->connection_info.stream_reader_desc_path.p_cb,
                                                      client->connection_info.stream_reader_desc_path.p_ctx);
                        client->stream_reader_last_call.cb_stream_reader = NULL;
                        return -1;
                    }
                    if (!flag_buf_full) {
                        http_stream_reader_wrap_close(client->connection_info.stream_reader_desc_path.p_cb,
                                                      client->connection_info.stream_reader_desc_path.p_ctx);
                        client->stream_reader_last_call.cb_stream_reader = NULL;
                    }
                } else {
                    if ((NULL != client->connection_info.path) && ('\0' != client->connection_info.path[0])) {
                        if (!gen_req_token_from_str(client,
                                                    client->connection_info.path,
                                                    &buf_ofs,
                                                    &flag_buf_full)) {
                            return -1;
                        }
                    } else {
                        client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY_SEPARATOR;
                        break;
                    }
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY_SEPARATOR;
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY_SEPARATOR:
                if ((client->connection_info.query || (NULL != client->connection_info.stream_reader_desc_query.p_cb))
                    &&
                    (!gen_req_token_from_str(client, "?", &buf_ofs, &flag_buf_full))) {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY;
                    if (NULL != client->connection_info.stream_reader_desc_query.p_cb) {
                        if (!http_stream_reader_wrap_open(client->connection_info.stream_reader_desc_query.p_cb,
                                                          client->connection_info.stream_reader_desc_query.p_ctx,
                                                          client->connection_info.stream_reader_desc_query.p_param)) {
                            return -1;
                        }
                        client->stream_reader_last_call.cb_stream_reader = client->connection_info.stream_reader_desc_query.p_cb;
                        client->stream_reader_last_call.p_ctx = client->connection_info.stream_reader_desc_query.p_ctx;
                    }
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_QUERY:
                if (NULL != client->connection_info.stream_reader_desc_query.p_cb) {
                    const bool res = http_stream_reader_wrap_read(client->connection_info.stream_reader_desc_query.p_cb,
                                                                  client->connection_info.stream_reader_desc_query.p_ctx,
                                                                  client->request->buffer->data,
                                                                  client->buffer_size_tx,
                                                                  &buf_ofs,
                                                                  &flag_buf_full);
                    if (!res) {
                        http_stream_reader_wrap_close(client->connection_info.stream_reader_desc_query.p_cb,
                                                      client->connection_info.stream_reader_desc_query.p_ctx);
                        client->stream_reader_last_call.cb_stream_reader = NULL;
                        return -1;
                    }
                    if (!flag_buf_full) {
                        http_stream_reader_wrap_close(client->connection_info.stream_reader_desc_query.p_cb,
                                                      client->connection_info.stream_reader_desc_query.p_ctx);
                        client->stream_reader_last_call.cb_stream_reader = NULL;
                    }
                } else {
                    if (client->connection_info.query &&
                        (!gen_req_token_from_str(client, client->connection_info.query, &buf_ofs, &flag_buf_full))) {
                        return -1;
                    }
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PROTOCOL_SEPARATOR;
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PROTOCOL_SEPARATOR:
                if (!gen_req_token_from_str(client, " ", &buf_ofs, &flag_buf_full)) {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PROTOCOL;
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_HTTP_PROTOCOL:
                if (!gen_req_token_from_str(client, DEFAULT_HTTP_PROTOCOL, &buf_ofs, &flag_buf_full)) {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_FIRST_LINE_EOL;
                }
                break;
            case REQ_SEND_STAGE_GEN_FIRST_LINE_EOL:
                if (!gen_req_token_from_str(client, "\r\n", &buf_ofs, &flag_buf_full)) {
                    return -1;
                }
                if (!flag_buf_full) {
                    client->req_send_state.stage = REQ_SEND_STAGE_GEN_HTTP_HEADERS;
                    client->req_send_state.header_gen_state.stage = HTTP_HEADER_GENERATE_STAGE_INIT;
                }
                break;
            case REQ_SEND_STAGE_GEN_HTTP_HEADERS:
                if (!http_header_generate_string_with_extra(
                        &client->stream_reader_string_ctx,
                        &client->stream_reader_last_call,
                        &client->stream_reader_desc_extra_headers,
                        client->request->headers,
                        &client->req_send_state.header_gen_state,
                        client->request->buffer->data,
                        client->buffer_size_tx,
                        &buf_ofs)) {
                    return -1;
                }
                if (client->req_send_state.header_gen_state.stage == HTTP_HEADER_GENERATE_STAGE_FINISHED) {
                    client->req_send_state.stage = REQ_SEND_STAGE_FINISHED;
                } else {
                    flag_buf_full = true;
                }
                break;
            case REQ_SEND_STAGE_FINISHED:
                flag_buf_full = true;
                break;
        }
    }
    return buf_ofs;
}

static esp_err_t esp_http_client_request_send(esp_http_client_handle_t const client, const ssize_t write_len)
{
    if (client->data_write_left > 0) {
        /* sending leftover data from previous call to esp_http_client_request_send() API */
        int wret = 0;
        if (((wret = esp_http_client_write(client, client->request->buffer->data + client->data_written_index,
                                           client->data_write_left)) < 0)) {
            if (client->is_async && ((errno == EAGAIN) || (errno == EWOULDBLOCK))) {
                return ESP_ERR_HTTP_EAGAIN;
            }
            ESP_LOGE(TAG, "Error write request");
            return ESP_ERR_HTTP_WRITE_DATA;
        }
        client->data_write_left -= wret;
        client->data_written_index += wret;
        if (client->is_async && client->data_write_left > 0) {
            return ESP_ERR_HTTP_EAGAIN;
        }
    }

    while (client->req_send_state.stage != REQ_SEND_STAGE_FINISHED) {
        const ssize_t wlen = esp_http_client_generate_request(client, write_len);
        if (wlen < 0) {
            ESP_LOGE(TAG, "Error while generating HTTP request");
            esp_http_client_close(client);
            return ESP_ERR_HTTP_WRITE_DATA;
        }

        ESP_LOGD(TAG, "%s: Send request:", __func__);
        ESP_LOG_BUFFER_HEXDUMP(TAG, client->request->buffer->data, wlen, ESP_LOG_DEBUG);

        client->data_write_left = wlen;
        client->data_written_index = 0;
        while (client->data_write_left > 0) {
            int wret = esp_transport_write(client->transport,
                                           client->request->buffer->data + client->data_written_index,
                                           client->data_write_left, client->timeout_ms);
            if (client->is_async && (wret >= 0) && (wret < client->data_write_left)) {
                client->data_write_left -= wret;
                client->data_written_index += wret;
                return ESP_ERR_HTTP_EAGAIN;
            }
            if (wret <= 0) {
                if (client->is_async && ((errno == EAGAIN) || (errno == EWOULDBLOCK))) {
                    return ESP_ERR_HTTP_EAGAIN;
                }
                ESP_LOGE(TAG, "Error write request");
                esp_http_client_close(client);
                return ESP_ERR_HTTP_WRITE_DATA;
            }
            client->data_write_left -= wret;
            client->data_written_index += wret;
        }
    }

    client->data_written_index = 0;
    client->data_write_left = client->post_len;
    http_dispatch_event(client, HTTP_EVENT_HEADERS_SENT, NULL, 0);
    client->state = HTTP_STATE_REQ_COMPLETE_HEADER;
    return ESP_OK;
}

static esp_err_t esp_http_client_send_post_data(esp_http_client_handle_t client)
{
    if (client->state != HTTP_STATE_REQ_COMPLETE_HEADER) {
        ESP_LOGE(TAG, "Invalid state");
        return ESP_ERR_INVALID_STATE;
    }
    if (0 == client->post_len) {
        goto success;
    }

    if (NULL != client->post_data) {
        ESP_LOGD(TAG, "%s: post_data: esp_http_client_write", __func__);
        int wret = esp_http_client_write(client, client->post_data + client->data_written_index,
                                         client->data_write_left);
        ESP_LOGD(TAG, "%s: post_data: esp_http_client_write, wret=%d", __func__, wret);
        if (wret < 0) {
            return wret;
        }
        client->data_write_left -= wret;
        client->data_written_index += wret;
    } else {
        client->data_write_left = 0;
    }

    if (client->data_write_left <= 0) {
        if (client->cb_on_post_get_chunk) {
            const void* p_buf = NULL;
            size_t len = 0;
            ESP_LOGD(TAG, "%s: cb_on_post_get_chunk", __func__);
            if (!client->cb_on_post_get_chunk(client->p_cb_on_post_get_chunk_user_data, &p_buf, &len)) {
                ESP_LOGE(TAG, "%s:%d %s: cb_on_post_get_chunk failed", __FILE__, __LINE__, __func__);
                return -1;
            }
            ESP_LOGD(TAG, "%s: cb_on_post_get_chunk: len=%zd", __func__, len);
            if (0 != len) {
                client->post_data = p_buf;
                client->post_len = (int)len;
                client->data_write_left = (int)len;
                client->data_written_index = 0;
                errno = EAGAIN;
                ESP_LOGD(TAG, "%s: return ESP_ERR_HTTP_EAGAIN", __func__);
                return ESP_ERR_HTTP_EAGAIN;
            }
        }
        goto success;
    } else {
        ESP_LOGD(TAG, "%s: return ESP_ERR_HTTP_WRITE_DATA", __func__);
        return ESP_ERR_HTTP_WRITE_DATA;
    }

success:
    client->state = HTTP_STATE_REQ_COMPLETE_DATA;
    ESP_LOGD(TAG, "%s: return ESP_OK", __func__);
    return ESP_OK;
}

esp_err_t esp_http_client_open(esp_http_client_handle_t client, int write_len)
{
    client->post_len = write_len;
    esp_err_t err;
    if ((err = esp_http_client_connect(client)) != ESP_OK) {
        return err;
    }
    client->data_write_left = 0;
    client->req_send_state.stage = REQ_SEND_STAGE_INIT;
    if ((err = esp_http_client_request_send(client, write_len)) != ESP_OK) {
        return err;
    }
    return ESP_OK;
}

int esp_http_client_write(esp_http_client_handle_t client, const char *buffer, int len)
{
    ESP_LOGD(TAG, "%s: len=%d", __func__, len);
    if (client->state < HTTP_STATE_CONNECTED) {
        return ESP_FAIL;
    }

    int wlen = 0, widx = 0;
    while (len > 0) {
        ESP_LOGD(TAG, "%s: esp_transport_write: len=%d", __func__, len);
        wlen = esp_transport_write(client->transport, buffer + widx, len, client->timeout_ms);
        /* client->async_block is initialised in case of non-blocking IO, and in this case we return how
           much ever data was written by the esp_transport_write() API. */
        if (client->is_async || wlen <= 0) {
            ESP_LOGD(TAG, "%s: esp_transport_write: wlen=%d", __func__, wlen);
            return wlen;
        }
        widx += wlen;
        len -= wlen;
    }
    ESP_LOGD(TAG, "%s: esp_transport_write: widx=%d", __func__, widx);
    return widx;
}

esp_err_t esp_http_client_close(esp_http_client_handle_t client)
{
    ESP_LOGD(TAG, "%s: client->state=%d", __func__, client->state);
    if (client->state >= HTTP_STATE_INIT) {
        http_dispatch_event(client, HTTP_EVENT_DISCONNECTED, esp_transport_get_error_handle(client->transport), 0);
        client->state = HTTP_STATE_INIT;
        if (NULL != client->stream_reader_last_call.cb_stream_reader) {
            client->stream_reader_last_call.cb_stream_reader(HTTP_STREAM_READER_CMD_CLOSE,
                                                             (http_stream_reader_arg_t){
                                                                 .close = {},
                                                             },
                                                             client->stream_reader_last_call.p_ctx);
            client->stream_reader_last_call.cb_stream_reader = NULL;
        }
        return esp_transport_close(client->transport);
    }
    return ESP_OK;
}

esp_err_t esp_http_client_set_post_field(esp_http_client_handle_t client, const char *data, int len)
{
    esp_err_t err = ESP_OK;
    client->post_data = (char *)data;
    client->post_len = len;
    ESP_LOGD(TAG, "set post file length = %d", len);
    if (client->post_data || client->cb_on_post_get_chunk) {
        if (!esp_http_client_is_header_exist(client, "Content-Type")) {
            err = esp_http_client_set_header(client, "Content-Type", "application/x-www-form-urlencoded");
        }
    } else {
        client->post_len = 0;
        err = esp_http_client_set_header(client, "Content-Type", NULL);
    }
    return err;
}

int esp_http_client_get_post_field(esp_http_client_handle_t client, const char **data)
{
    if (client->post_data) {
        *data = client->post_data;
        return client->post_len;
    }
    return 0;
}

int esp_http_client_get_status_code(esp_http_client_handle_t client)
{
    return client->response->status_code;
}

int esp_http_client_get_content_length(esp_http_client_handle_t client)
{
    return client->response->content_length;
}

bool esp_http_client_is_chunked_response(esp_http_client_handle_t client)
{
    return client->response->is_chunked;
}

esp_http_client_transport_t esp_http_client_get_transport_type(esp_http_client_handle_t client)
{
    if (!strcasecmp(client->connection_info.scheme, "https") ) {
        return HTTP_TRANSPORT_OVER_SSL;
    } else if (!strcasecmp(client->connection_info.scheme, "http")) {
        return HTTP_TRANSPORT_OVER_TCP;
    } else {
        return HTTP_TRANSPORT_UNKNOWN;
    }
}

void esp_http_client_add_auth(esp_http_client_handle_t client)
{
    if (client == NULL) {
        return;
    }
    if (client->state != HTTP_STATE_RES_COMPLETE_HEADER) {
        return;
    }
    if (client->redirect_counter >= client->max_authorization_retries) {
        ESP_LOGE(TAG, "Error, reached max_authorization_retries count=%d", client->redirect_counter);
        return;
    }

    char *auth_header = client->auth_header;
    if (auth_header) {
        http_utils_trim_whitespace(&auth_header);
        ESP_LOGD(TAG, "UNAUTHORIZED: %s", auth_header);
        client->redirect_counter++;
        if (http_utils_str_starts_with(auth_header, "Digest") == 0) {
            ESP_LOGD(TAG, "type = Digest");
            client->connection_info.auth_type = HTTP_AUTH_TYPE_DIGEST;
#ifdef CONFIG_ESP_HTTP_CLIENT_ENABLE_BASIC_AUTH
        } else if (http_utils_str_starts_with(auth_header, "Basic") == 0) {
            ESP_LOGD(TAG, "type = Basic");
            client->connection_info.auth_type = HTTP_AUTH_TYPE_BASIC;
#endif
        } else {
            client->connection_info.auth_type = HTTP_AUTH_TYPE_NONE;
            ESP_LOGE(TAG, "This authentication method is not supported: %s", auth_header);
            return;
        }

        _clear_auth_data(client);

        client->auth_data->method = strdup(HTTP_METHOD_MAPPING[client->connection_info.method]);

        client->auth_data->nc = 1;
        client->auth_data->realm = http_utils_get_string_between(auth_header, "realm=\"", "\"");
        client->auth_data->algorithm = http_utils_get_string_between(auth_header, "algorithm=", ",");
        if (client->auth_data->algorithm == NULL) {
            client->auth_data->algorithm = strdup("MD5");
        }
        client->auth_data->qop = http_utils_get_string_between(auth_header, "qop=\"", "\"");
        client->auth_data->nonce = http_utils_get_string_between(auth_header, "nonce=\"", "\"");
        client->auth_data->opaque = http_utils_get_string_between(auth_header, "opaque=\"", "\"");
        client->process_again = 1;
    } else {
        client->connection_info.auth_type = HTTP_AUTH_TYPE_NONE;
        ESP_LOGW(TAG, "This request requires authentication, but does not provide header information for that");
    }
}

int esp_http_client_read_response(esp_http_client_handle_t client, char *buffer, int len)
{
    int read_len = 0;
    while (read_len < len) {
        int data_read = esp_http_client_read(client, buffer + read_len, len - read_len);
        if (data_read <= 0) {
            return read_len;
        }
        read_len += data_read;
    }
    return read_len;
}

esp_err_t esp_http_client_flush_response(esp_http_client_handle_t client, int *len)
{
    if (client == NULL) {
        ESP_LOGE(TAG, "client must not be NULL");
        return ESP_ERR_INVALID_ARG;
    }
    int read_len = 0;
    while (!esp_http_client_is_complete_data_received(client)) {
        int data_read = esp_http_client_get_data(client);
        if (data_read < 0) {
            return ESP_FAIL;
        }
        read_len += data_read;
    }
    if (len) {
        *len = read_len;
    }
    return ESP_OK;
}

esp_err_t esp_http_client_get_url(esp_http_client_handle_t client, char *url, const int len)
{
    if (client == NULL || url == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (client->connection_info.host && client->connection_info.scheme && client->connection_info.path) {
        snprintf(url, len, "%s://%s/%s", client->connection_info.scheme, client->connection_info.host,
                 client->connection_info.path);
        return ESP_OK;
    } else {
        ESP_LOGE(TAG, "Failed to get URL");
    }
    return ESP_FAIL;
}

esp_err_t esp_http_client_get_chunk_length(esp_http_client_handle_t client, int *len)
{
    if (client == NULL || len == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (esp_http_client_is_chunked_response(client)) {
        *len = client->response->chunk_length;
    } else {
        ESP_LOGE(TAG, "Response is not chunked");
        return ESP_FAIL;
    }
    return ESP_OK;
}

esp_err_t esp_http_client_set_cb_on_post_get_chunk(
    esp_http_client_handle_t             client,
    int                                  content_len,
    esp_http_client_cb_on_post_get_chunk cb_on_post_get_chunk,
    void*                                p_user_data)
{
    if (client == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    client->cb_on_post_get_chunk = cb_on_post_get_chunk;
    client->p_cb_on_post_get_chunk_user_data = p_user_data;
    return esp_http_client_set_post_field(client, NULL, content_len);
}
