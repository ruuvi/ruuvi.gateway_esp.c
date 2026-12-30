#pragma once

#include "esp_log_test.h"

// Route the IDF log macros through the same host recorder as gateway tests.
#define ESP_LOGE(tag, fmt, ...) esp_log_write(ESP_LOG_ERROR, tag, LOG_FORMAT(E, fmt), 0, tag, ##__VA_ARGS__)
#define ESP_LOGW(tag, fmt, ...) esp_log_write(ESP_LOG_WARN, tag, LOG_FORMAT(W, fmt), 0, tag, ##__VA_ARGS__)
#define ESP_LOGI(tag, fmt, ...) esp_log_write(ESP_LOG_INFO, tag, LOG_FORMAT(I, fmt), 0, tag, ##__VA_ARGS__)
#define ESP_LOGD(tag, fmt, ...) esp_log_write(ESP_LOG_DEBUG, tag, LOG_FORMAT(D, fmt), 0, tag, ##__VA_ARGS__)
#define ESP_LOGV(tag, fmt, ...) esp_log_write(ESP_LOG_VERBOSE, tag, LOG_FORMAT(V, fmt), 0, tag, ##__VA_ARGS__)
