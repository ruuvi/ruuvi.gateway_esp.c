/**
 * @file ruuvi_gateway_main.c
 * @author Jukka Saari
 * @date 2019-11-27
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#include "ruuvi_gateway.h"
#include <esp_attr.h>
#include <esp_task_wdt.h>
#include <driver/gpio.h>
#include <esp_system.h>
#include <esp_heap_caps.h>
#include "freertos/FreeRTOS.h"
#include "lwip/sockets.h"
#include "esp_type_wrapper.h"
#include "adv_post.h"
#include "adv_mqtt.h"
#include "os_task.h"
#include "os_malloc.h"
#include "leds.h"
#include "gpio.h"
#include "ruuvi_nvs.h"
#include "ruuvi_boards.h"
#include "time_task.h"
#include "wifi_manager.h"
#include "nrf52fw.h"
#include "attribs.h"
#include "http_server_cb.h"
#include "event_mgr.h"
#include "cjson_wrap.h"
#include "reset_task.h"
#include "http_server.h"
#include "fw_update.h"
#include "hmac_sha256.h"
#include "ruuvi_device_id.h"
#include "nrf52_boot_fault.h"
#include "gw_cfg.h"
#include "gw_cfg_default.h"
#include "gw_cfg_default_json.h"
#include "gw_cfg_log.h"
#include "gw_status.h"
#include "reset_info.h"
#include "network_subsystem.h"
#include "gw_cfg_storage.h"
#include "esp_transport_ssl.h"
#include "tls_shared_buf.h"

#define LOG_LOCAL_LEVEL LOG_LEVEL_INFO
#include "http_parser.h"
#include "log.h"
#include "partition_table.h"

static const char TAG[] = "ruuvi_gateway";

#define RUUVI_GATEWAY_WIFI_AP_PREFIX  "Configure Ruuvi Gateway "
#define RUUVI_GATEWAY_HOSTNAME_PREFIX "RuuviGateway"

#define MAC_ADDRESS_IDX_OF_LAST_BYTE        (MAC_ADDRESS_NUM_BYTES - 1U)
#define MAC_ADDRESS_IDX_OF_PENULTIMATE_BYTE (MAC_ADDRESS_NUM_BYTES - 2U)

#define RUUVI_GATEWAY_DELAY_AFTER_NRF52_UPDATING_SECONDS  (5)
#define RUUVI_GATEWAY_RESTART_DELAY_NRF52_FAILURE_SECONDS (30U)

#define RUUVI_GATEWAY_DELAY_BEFORE_REBOOT_AFTER_FW_ROLLBACK_MS (5000)

#define RUUVI_GATEWAY_SSL_SAVED_SESSION_TICKET_IDX_RUUVI  (0U)
#define RUUVI_GATEWAY_SSL_SAVED_SESSION_TICKET_IDX_CUSTOM (1U)

volatile uint32_t IRAM_ATTR g_network_disconnect_cnt;
volatile uint32_t IRAM_ATTR g_wifi_cnt_mic_failure;

static os_mutex_t IRAM_ATTR g_http_server_mutex_incoming_connection;
static os_mutex_static_t    g_http_server_mutex_incoming_connection_mem;

void
http_server_mutex_activate(void)
{
    http_server_use_mutex_for_incoming_connection_handling(g_http_server_mutex_incoming_connection);
}

void
http_server_mutex_deactivate(void)
{
    http_server_use_mutex_for_incoming_connection_handling(NULL);
}

bool
http_server_mutex_try_lock(void)
{
    return os_mutex_try_lock(g_http_server_mutex_incoming_connection);
}

void
http_server_mutex_unlock(void)
{
    os_mutex_unlock(g_http_server_mutex_incoming_connection);
}

static void
ruuvi_cb_on_change_cfg(const gw_cfg_t* const p_gw_cfg);

static mac_address_bin_t
gateway_read_mac_addr(const esp_mac_type_t mac_type)
{
    mac_address_bin_t mac_addr = { 0 };
    const esp_err_t   err      = esp_read_mac(mac_addr.mac, mac_type);
    if (err != ESP_OK)
    {
        LOG_ERR_ESP(err, "Can't get mac address for mac_type %d", (printf_int_t)mac_type);
    }
    return mac_addr;
}

static wifiman_wifi_ssid_t
generate_wifi_ap_ssid(const mac_address_bin_t mac_addr)
{
    wifiman_wifi_ssid_t wifi_ap_ssid   = { 0 };
    bool                flag_mac_valid = false;
    for (uint32_t i = 0; i < sizeof(mac_addr.mac); ++i)
    {
        if (0 != mac_addr.mac[i])
        {
            flag_mac_valid = true;
            break;
        }
    }

    if (!flag_mac_valid)
    {
        sniprintf(wifi_ap_ssid.ssid_buf, sizeof(wifi_ap_ssid.ssid_buf), "%sXXXX", RUUVI_GATEWAY_WIFI_AP_PREFIX);
    }
    else
    {
        sniprintf(
            wifi_ap_ssid.ssid_buf,
            sizeof(wifi_ap_ssid.ssid_buf),
            "%s%02X%02X",
            RUUVI_GATEWAY_WIFI_AP_PREFIX,
            mac_addr.mac[MAC_ADDRESS_IDX_OF_PENULTIMATE_BYTE],
            mac_addr.mac[MAC_ADDRESS_IDX_OF_LAST_BYTE]);
    }
    return wifi_ap_ssid;
}

static wifiman_hostname_t
generate_hostname(const mac_address_bin_t mac_addr)
{
    wifiman_hostname_t hostname       = { 0 };
    bool               flag_mac_valid = false;
    for (uint32_t i = 0; i < sizeof(mac_addr.mac); ++i)
    {
        if (0 != mac_addr.mac[i])
        {
            flag_mac_valid = true;
            break;
        }
    }

    if (!flag_mac_valid)
    {
        sniprintf(hostname.buf, sizeof(hostname.buf), "%sXXXX", RUUVI_GATEWAY_HOSTNAME_PREFIX);
    }
    else
    {
        sniprintf(
            hostname.buf,
            sizeof(hostname.buf),
            "%s%02X%02X",
            RUUVI_GATEWAY_HOSTNAME_PREFIX,
            mac_addr.mac[MAC_ADDRESS_IDX_OF_PENULTIMATE_BYTE],
            mac_addr.mac[MAC_ADDRESS_IDX_OF_LAST_BYTE]);
    }
    return hostname;
}

static const gw_cfg_default_init_param_t*
ruuvi_generate_init_params(
    const ruuvi_nrf52_fw_ver_t* const p_nrf52_fw_ver,
    const nrf52_device_info_t* const  p_nrf52_device_info)
{
    gw_cfg_default_init_param_t* const p_init_params = os_calloc(1, sizeof(*p_init_params));
    if (NULL == p_init_params)
    {
        return NULL;
    }
    // A saved MAC can name the firmware update hotspot, but cannot identify the device.
    const mac_address_bin_t nrf52_mac_addr = (NULL != p_nrf52_device_info) ? p_nrf52_device_info->nrf52_mac_addr
                                                                           : settings_read_mac_addr();
    if (NULL != p_nrf52_device_info)
    {
        p_init_params->device_id = p_nrf52_device_info->nrf52_device_id;
    }

    p_init_params->wifi_ap_ssid        = generate_wifi_ap_ssid(nrf52_mac_addr);
    p_init_params->hostname            = generate_hostname(nrf52_mac_addr);
    p_init_params->esp32_fw_ver        = fw_update_get_cur_version();
    p_init_params->nrf52_fw_ver        = nrf52_fw_ver_get_str(p_nrf52_fw_ver);
    p_init_params->nrf52_mac_addr      = nrf52_mac_addr;
    p_init_params->esp32_mac_addr_wifi = gateway_read_mac_addr(ESP_MAC_WIFI_STA);
    p_init_params->esp32_mac_addr_eth  = gateway_read_mac_addr(ESP_MAC_ETH);
    return p_init_params;
}

static bool
ruuvi_init_gw_cfg(
    const ruuvi_nrf52_fw_ver_t* const p_nrf52_fw_ver,
    const nrf52_device_info_t* const  p_nrf52_device_info)
{
    const gw_cfg_default_init_param_t* p_gw_cfg_default_init_param = ruuvi_generate_init_params(
        p_nrf52_fw_ver,
        p_nrf52_device_info);
    if (NULL == p_gw_cfg_default_init_param)
    {
        return false;
    }

    const bool provisional = (NULL == p_nrf52_device_info);
    const bool initialized = provisional ? gw_cfg_default_init_basic(p_gw_cfg_default_init_param)
                                         : gw_cfg_default_init(p_gw_cfg_default_init_param, &gw_cfg_default_json_read);
    os_free(p_gw_cfg_default_init_param);
    if (!initialized)
    {
        return false;
    }
    if (provisional)
    {
        // Only the firmware update UI and UART task use this configuration.
        gw_cfg_init(NULL);
        return true;
    }
    gw_cfg_default_log();

    const gw_cfg_device_info_t* const p_dev_info = gw_cfg_default_device_info();

    LOG_INFO(
        "### Init gw_cfg: device_id=%s, MAC=%s, nRF52_fw_ver=%s, WiFi_AP=%s",
        p_dev_info->nrf52_device_id.str_buf,
        p_dev_info->nrf52_mac_addr.str_buf,
        p_dev_info->nrf52_fw_ver.buf,
        p_dev_info->wifi_ap.ssid_buf);

    gw_cfg_init(&ruuvi_cb_on_change_cfg);

    settings_in_nvs_status_e settings_status = SETTINGS_IN_NVS_STATUS_NOT_EXIST;
    const gw_cfg_t*          p_gw_cfg_tmp    = settings_get_from_flash(true, &settings_status);
    if (NULL == p_gw_cfg_tmp)
    {
        LOG_ERR("Can't get settings from flash");
        return false;
    }
    gw_cfg_log(p_gw_cfg_tmp, "Gateway SETTINGS (from flash)", false);
    switch (settings_status)
    {
        case SETTINGS_IN_NVS_STATUS_OK:
            LOG_INFO("##### Config exists in NVS");
            break;
        case SETTINGS_IN_NVS_STATUS_NOT_EXIST:
            LOG_INFO("##### Config not exists in NVS");
            break;
        case SETTINGS_IN_NVS_STATUS_EMPTY:
            LOG_INFO("##### Config is empty in NVS");
            break;
    }
    (void)gw_cfg_update((SETTINGS_IN_NVS_STATUS_OK == settings_status) ? p_gw_cfg_tmp : NULL);
    os_free(p_gw_cfg_tmp);
    return true;
}

static void
ruuvi_deinit_gw_cfg(void)
{
    LOG_INFO("### Deinit gw_cfg");
    gw_cfg_deinit();
    gw_cfg_default_deinit();
}

static void
cb_before_nrf52_fw_updating(void)
{
    leds_notify_nrf52_fw_updating();
    fw_update_set_stage_nrf52_updating();

    http_server_cb_prohibit_cfg_updating();
    // Here we do not yet know the value of nRF52 DeviceID, so we cannot use it as the default password.
    if (!http_server_set_auth(HTTP_SERVER_AUTH_TYPE_ALLOW, NULL, NULL, NULL, NULL))
    {
        LOG_ERR("%s failed", "http_server_set_auth");
    }

    const wifiman_wifi_ssid_t* const p_wifi_ap_ssid = gw_cfg_get_wifi_ap_ssid();
    LOG_INFO("Read saved WiFi SSID: %s", p_wifi_ap_ssid->ssid_buf);
    const wifiman_hostname_t* const p_hostname = gw_cfg_get_hostname();
    LOG_INFO("Read saved hostname: %s", p_hostname->buf);
    const ruuvi_esp32_fw_ver_str_t* const p_fw_ver       = gw_cfg_get_esp32_fw_ver();
    const ruuvi_nrf52_fw_ver_str_t* const p_nrf52_fw_ver = gw_cfg_get_nrf52_fw_ver();

    wifiman_hostinfo_t hostinfo = { 0 };
    (void)snprintf(hostinfo.hostname.buf, sizeof(hostinfo.hostname.buf), "%s", p_hostname->buf);
    (void)snprintf(hostinfo.fw_ver.buf, sizeof(hostinfo.fw_ver.buf), "%s", p_fw_ver->buf);
    (void)snprintf(hostinfo.nrf52_fw_ver.buf, sizeof(hostinfo.nrf52_fw_ver.buf), "%s", p_nrf52_fw_ver->buf);

    const wifiman_config_t* const p_wifi_cfg             = wifi_manager_default_config_init(p_wifi_ap_ssid, &hostinfo);
    const bool                    flag_connect_sta_false = false;
    if (!wifi_init(flag_connect_sta_false, p_wifi_cfg, fw_update_get_current_fatfs_gwui_partition_name()))
    {
        LOG_ERR("%s failed", "wifi_init");
        return;
    }
    start_wifi_ap();
}

void
sleep_with_task_watchdog_feeding(const int32_t delay_seconds)
{
    for (int32_t i = 0; i < delay_seconds; ++i)
    {
        esp_task_wdt_reset();
        vTaskDelay(pdMS_TO_TICKS(1 * 1000));
    }
}

static void
cb_after_nrf52_fw_updating(const bool flag_success)
{
    if (flag_success)
    {
        fw_update_set_extra_info_for_status_json_update_successful();
        LOG_INFO("nRF52 firmware has been successfully updated");
    }
    else
    {
        LOG_INFO("Failed to update nRF52 firmware");
        fw_update_set_extra_info_for_status_json_update_failed_nrf52("Failed to update nRF52 firmware");
    }

    // Keep the final result available on the hotspot for five seconds so a Web UI client
    // polling /status.json every three seconds can see it, even if we are about to roll back.
    sleep_with_task_watchdog_feeding(RUUVI_GATEWAY_DELAY_AFTER_NRF52_UPDATING_SECONDS);
    if (flag_success)
    {
        fw_update_set_extra_info_for_status_json_update_reset();
    }
    wifi_manager_stop_ap();
    main_task_send_sig_deactivate_cfg_mode();
}

ATTR_NORETURN
static void
handle_reset_button_is_pressed_during_boot(void)
{
    LOG_INFO("Reset button is pressed during boot - erase settings in flash");

    const mac_address_bin_t mac_addr = settings_read_mac_addr();

    ruuvi_nvs_deinit();
    ruuvi_nvs_erase();
    ruuvi_nvs_init();

    gw_cfg_storage_deinit_erase_init();

    const mac_address_bin_t mac_addr_zero = { 0 };
    if (0 != memcmp(&mac_addr_zero, &mac_addr, sizeof(mac_addr)))
    {
        LOG_INFO("Restore previous MAC addr: %s", mac_address_to_str(&mac_addr).str_buf);
        settings_write_mac_addr(&mac_addr);
    }

    settings_write_flag_rebooting_after_auto_update(false);
    settings_write_flag_force_start_wifi_hotspot(FORCE_START_WIFI_HOTSPOT_ONCE);

    LOG_INFO("Wait until the CONFIGURE button is released");
    leds_notify_cfg_erased();
    while (0 == gpio_get_level(RB_BUTTON_RESET_PIN))
    {
        vTaskDelay(1);
    }
    gateway_restart_immediate_no_cleanup("The CONFIGURE button has been released - restart system");
}

static void
set_saved_ssl_ticket_hostname(const uint32_t idx, const mbedtls_ssl_hostname_t* const p_hostname)
{
    if (!esp_transport_ssl_set_saved_ticket_hostname(idx, p_hostname))
    {
        LOG_ERR(
            "esp_transport_ssl_set_saved_ticket_hostname failed for hostname '%s' at idx %" PRIu32,
            (NULL != p_hostname) ? p_hostname->buf : "<NULL>",
            idx);
    }
}

static void
ruuvi_cb_on_change_cfg_set_hostnames_for_ssl_saved_tickets(
    const gw_cfg_t* const         p_gw_cfg,
    mbedtls_ssl_hostname_t* const p_hostname)
{
    _Static_assert(sizeof(RUUVI_GATEWAY_HTTP_HOST) <= sizeof(p_hostname->buf), "RUUVI_GATEWAY_HTTP_HOST is too long");
    snprintf(
        p_hostname->buf,
        sizeof(p_hostname->buf),
        "%s",
        ((NULL != p_gw_cfg) && p_gw_cfg->ruuvi_cfg.http.use_http_ruuvi) ? RUUVI_GATEWAY_HTTP_HOST : "");
    set_saved_ssl_ticket_hostname(RUUVI_GATEWAY_SSL_SAVED_SESSION_TICKET_IDX_RUUVI, p_hostname);

    memset(p_hostname->buf, 0, sizeof(p_hostname->buf));
    if ((NULL != p_gw_cfg) && p_gw_cfg->ruuvi_cfg.http.use_http)
    {
        struct http_parser_url u = { 0 };
        http_parser_url_init(&u);
        const char* const p_url = p_gw_cfg->ruuvi_cfg.http.http_url.buf;
        if (0 == http_parser_parse_url(p_url, strlen(p_url), 0, &u))
        {
            if (0 != (u.field_set & (1U << UF_HOST)))
            {
                const uint16_t host_len = u.field_data[UF_HOST].len;
                if (host_len < sizeof(p_hostname->buf))
                {
                    memcpy(p_hostname->buf, &p_url[u.field_data[UF_HOST].off], host_len);
                    p_hostname->buf[host_len] = '\0';
                }
                else
                {
                    LOG_ERR("Hostname in URL is too long for saved session ticket: %" PRIu16, host_len);
                }
            }
        }
    }
    set_saved_ssl_ticket_hostname(RUUVI_GATEWAY_SSL_SAVED_SESSION_TICKET_IDX_CUSTOM, p_hostname);
}

static void
ruuvi_cb_on_change_cfg(const gw_cfg_t* const p_gw_cfg)
{
    LOG_INFO("%s: settings_save_to_flash", __func__);
    settings_save_to_flash(p_gw_cfg);

    const ruuvi_gw_cfg_lan_auth_t* const p_lan_auth = (NULL != p_gw_cfg) ? &p_gw_cfg->ruuvi_cfg.lan_auth
                                                                         : gw_cfg_default_get_lan_auth();
    LOG_INFO("%s: http_server_set_auth: %s", __func__, http_server_auth_type_to_str(p_lan_auth->lan_auth_type));

    if (!http_server_set_auth(
            p_lan_auth->lan_auth_type,
            &p_lan_auth->lan_auth_user,
            &p_lan_auth->lan_auth_pass,
            &p_lan_auth->lan_auth_api_key,
            &p_lan_auth->lan_auth_api_key_rw))
    {
        LOG_ERR("%s failed", "http_server_set_auth");
    }

    mbedtls_ssl_hostname_t* p_hostname = os_calloc(1, sizeof(*p_hostname));
    if (NULL == p_hostname)
    {
        LOG_ERR("os_calloc failed for mbedtls_ssl_hostname_t");
        set_saved_ssl_ticket_hostname(RUUVI_GATEWAY_SSL_SAVED_SESSION_TICKET_IDX_RUUVI, NULL);
        set_saved_ssl_ticket_hostname(RUUVI_GATEWAY_SSL_SAVED_SESSION_TICKET_IDX_CUSTOM, NULL);
    }
    else
    {
        ruuvi_cb_on_change_cfg_set_hostnames_for_ssl_saved_tickets(p_gw_cfg, p_hostname);
        os_free(p_hostname);
    }

    if (gw_status_is_waiting_auto_cfg_by_wps())
    {
        main_task_send_sig_deactivate_cfg_mode();
    }
}

static bool
main_task_initial_initialization(void)
{
    reset_info_init();
    fw_update_init();
    cjson_wrap_init();
    partition_table_update_init_mutex();

    g_http_server_mutex_incoming_connection = os_mutex_create_static(&g_http_server_mutex_incoming_connection_mem);

    if (!main_loop_init())
    {
        LOG_ERR("%s failed", "main_loop_init");
        return false; // app_main() will roll back the firmware.
    }

    if (!fw_update_read_flash_info_and_check_signatures())
    {
        LOG_ERR("%s failed", "fw_update_read_flash_info");
        return false; // app_main() will roll back the firmware.
    }

    if (!event_mgr_init())
    {
        LOG_ERR("%s failed", "event_mgr_init");
        return false; // app_main() will roll back the firmware.
    }

    if (!gw_status_init())
    {
        LOG_ERR("%s failed", "gw_status_init");
        return false; // app_main() will roll back the firmware.
    }

    gpio_init();

    return true;
}

typedef enum main_task_init_result_e
{
    MAIN_TASK_INIT_OK,
    MAIN_TASK_INIT_NRF52_FAILED,
    MAIN_TASK_INIT_NRF52_ID_TIMEOUT,
    MAIN_TASK_INIT_FAILED,
} main_task_init_result_e;

static main_task_init_result_e
main_task_init(void)
{
    esp_log_level_set(TAG, ESP_LOG_INFO);

    if (NRF52_FAULT_NONE != g_nrf52_configured_fault)
    {
        LOG_WARN(
            "BENCH ONLY: nRF52 fault %s (%s)",
            RUUVI_NRF52_FAULT_LABEL,
            (NRF52_FAULT_NONE == nrf52_boot_fault()) ? "inactive" : "active");
    }

    if (!main_task_initial_initialization())
    {
        return MAIN_TASK_INIT_FAILED;
    }

    const bool is_configure_button_pressed = (0 == gpio_get_level(RB_BUTTON_RESET_PIN)) ? true : false;
    nrf52fw_hw_reset_nrf52(true);
    leds_init(is_configure_button_pressed);

    if (!reset_task_init())
    {
        LOG_ERR("Can't create thread");
        return MAIN_TASK_INIT_FAILED;
    }

    ruuvi_nvs_init();
    ruuvi_nvs_init_gw_cfg_storage();

    LOG_INFO(
        "Checking the state of CONFIGURE button during startup: is_pressed: %s",
        is_configure_button_pressed ? "yes" : "no");
    if (is_configure_button_pressed)
    {
        handle_reset_button_is_pressed_during_boot();
        assert(0); // handle_reset_button_is_pressed_during_boot reboots the gateway when CONFIGURE button is released
    }

    tls_shared_buf_init();
    esp_tls_set_mode_mandatory_pre_allocated_in_out_buf();
    esp_transport_ssl_init_saved_tickets_storage();

    if (!ruuvi_init_gw_cfg(NULL, NULL))
    {
        LOG_ERR("%s failed", "ruuvi_init_gw_cfg");
        return MAIN_TASK_INIT_FAILED;
    }

    main_task_init_timers();

    leds_notify_nrf52_fw_check();
    vTaskDelay(pdMS_TO_TICKS(750)); // give time for leds_task to turn off the red LED
    ruuvi_nrf52_fw_ver_t                nrf52_fw_ver        = { 0 };
    const nrf52fw_update_fw_cb_params_t update_fw_cb_params = {
        .cb_progress         = &fw_update_nrf52fw_cb_progress,
        .p_param_cb_progress = NULL,
        .cb_before_updating  = &cb_before_nrf52_fw_updating,
        .cb_after_updating   = &cb_after_nrf52_fw_updating,
    };
    if (!nrf52fw_update_fw_if_necessary(
            fw_update_get_current_fatfs_nrf52_partition_name(),
            &update_fw_cb_params,
            &nrf52_fw_ver,
            true))
    {
        LOG_ERR("%s failed", "nrf52fw_update_fw_if_necessary");
        return MAIN_TASK_INIT_NRF52_FAILED;
    }

    ruuvi_device_id_init();
    adv_post_init(); // Registers the nRF52 UART callbacks.
    nrf52_device_info_t nrf52_device_info = { 0 };
    if (!ruuvi_device_id_request_and_wait(&nrf52_device_info))
    {
        return MAIN_TASK_INIT_NRF52_ID_TIMEOUT;
    }
    gw_status_set_nrf_status();
    leds_notify_nrf52_ready();

    if (!settings_check_in_flash())
    {
        LOG_ERR("There is no configuration in flash, try to erase flash and use default configuration");
        ruuvi_nvs_deinit();
        ruuvi_nvs_erase();
        ruuvi_nvs_init();
    }
    settings_update_mac_addr(nrf52_device_info.nrf52_mac_addr);

    adv_mqtt_init();
    ruuvi_deinit_gw_cfg();
    if (!ruuvi_init_gw_cfg(&nrf52_fw_ver, &nrf52_device_info))
    {
        LOG_ERR("%s failed", "ruuvi_init_gw_cfg");
        return MAIN_TASK_INIT_FAILED;
    }
    http_server_cb_allow_cfg_updating();
    LOG_INFO("### Config is empty: %s", gw_cfg_is_empty() ? "true" : "false");

    hmac_sha256_set_key_for_http_ruuvi(gw_cfg_get_nrf52_device_id()->str_buf);  // set default encryption key
    hmac_sha256_set_key_for_http_custom(gw_cfg_get_nrf52_device_id()->str_buf); // set default encryption key
    hmac_sha256_set_key_for_stats(gw_cfg_get_nrf52_device_id()->str_buf);       // set default encryption key

    main_task_subscribe_events();

    time_task_init();

    const force_start_wifi_hotspot_e force_start_wifi_hotspot = settings_read_flag_force_start_wifi_hotspot();

    const gw_cfg_t* p_gw_cfg = gw_cfg_lock_ro();
    if (!network_subsystem_init(force_start_wifi_hotspot, p_gw_cfg))
    {
        LOG_ERR("%s failed", "network_subsystem_init");
        gw_cfg_unlock_ro(&p_gw_cfg);
        return MAIN_TASK_INIT_FAILED;
    }
    gw_cfg_unlock_ro(&p_gw_cfg);

    return MAIN_TASK_INIT_OK;
}

static void
main_task_try_rollback(const bool rollback_available)
{
    if (!rollback_available)
    {
        LOG_ERR("Firmware rollback is not possible");
        reset_info_set_sw("Rollback firmware (impossible, plain restart)");
        return;
    }
    LOG_ERR("Attempting firmware rollback");
    reset_info_set_sw("Rollback firmware");
    const esp_err_t err = esp_ota_mark_app_invalid_rollback_and_reboot();
    if (ESP_OK != err)
    {
        LOG_ERR_ESP(err, "%s failed", "esp_ota_mark_app_invalid_rollback_and_reboot");
    }
}

ATTR_NORETURN
static void
main_task_restart_after_nrf52_failure(const main_task_init_result_e reason)
{
    if (MAIN_TASK_INIT_NRF52_ID_TIMEOUT == reason)
    {
        // A failed firmware check already leaves the nRF52 in manual reset mode.
        nrf52fw_set_manual_reset_mode(true);
    }
    gw_status_clear_nrf_status();
    leds_notify_nrf52_failure();

    // The patched reader can return a state even on a CRC error. Only trust it on success.
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    const esp_err_t      err   = esp_ota_get_state_partition_patched(esp_ota_get_running_partition(), &state);
    if (ESP_OK != err)
    {
        LOG_ERR_ESP(err, "Can't determine the running firmware state");
    }
    else if (ESP_OTA_IMG_PENDING_VERIFY == state)
    {
        bool rollback_available = esp_ota_check_rollback_is_possible();
        // A genuine SWD or flash failure can precede the injected UART timeout. Keep its real backup.
        if ((NRF52_FAULT_NONE != g_nrf52_configured_fault) && (MAIN_TASK_INIT_NRF52_ID_TIMEOUT == reason)
            && (NRF52_FAULT_ID_TIMEOUT_NO_BACKUP == nrf52_boot_fault()))
        {
            LOG_WARN("BENCH: simulating unavailable rollback");
            rollback_available = false;
        }
        main_task_try_rollback(rollback_available);
    }

    // A successful rollback reboots immediately. Delay only a plain restart.
    LOG_ERR("nRF52 startup failed. Restarting in %u seconds", RUUVI_GATEWAY_RESTART_DELAY_NRF52_FAILURE_SECONDS);
    vTaskDelay(pdMS_TO_TICKS(RUUVI_GATEWAY_RESTART_DELAY_NRF52_FAILURE_SECONDS * TIME_UNITS_MS_PER_SECOND));
    gateway_restart_immediate_no_cleanup("nRF52 startup failed");
}

ATTR_NORETURN
void
app_main(void)
{
    const main_task_init_result_e result = main_task_init();
    if ((MAIN_TASK_INIT_NRF52_FAILED == result) || (MAIN_TASK_INIT_NRF52_ID_TIMEOUT == result))
    {
        main_task_restart_after_nrf52_failure(result);
    }
    if (MAIN_TASK_INIT_OK != result)
    {
        LOG_ERR("main_task_init failed");
        main_task_try_rollback(esp_ota_check_rollback_is_possible());
        LOG_INFO("Restarting system in 5 seconds...");
        vTaskDelay(pdMS_TO_TICKS(RUUVI_GATEWAY_DELAY_BEFORE_REBOOT_AFTER_FW_ROLLBACK_MS));
        esp_restart();
    }
    else
    {
        const bool is_upstream_used = gw_cfg_get_http_use_http_ruuvi() || gw_cfg_get_http_use_http()
                                      || gw_cfg_get_mqtt_use_mqtt(); // Do not take into account statistics endpoint
        const bool is_rebooted_after_autoupdate = settings_read_flag_rebooting_after_auto_update();
        if (is_rebooted_after_autoupdate)
        {
            settings_write_flag_rebooting_after_auto_update(false);
        }
        if (is_upstream_used && is_rebooted_after_autoupdate)
        {
            LOG_INFO("Rebooted after firmware autoupdate and upstream is used");
            LOG_INFO("http_post_advs or mqtt_event_handler will mark app valid and cancel rollback");
        }
        else
        {
            if (!fw_update_mark_app_valid_cancel_rollback())
            {
                LOG_ERR("%s failed", "fw_update_mark_app_valid_cancel_rollback");
            }
        }
        main_loop();
    }
}

void
ruuvi_log_heap_usage(void)
{
    LOG_INFO(
        "Cur free heap: default: max block %u, free %u; IRAM: max block %u, free %u",
        (printf_uint_t)heap_caps_get_largest_free_block(MALLOC_CAP_DEFAULT),
        (printf_uint_t)heap_caps_get_free_size(MALLOC_CAP_DEFAULT),
        (printf_uint_t)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_32BIT | MALLOC_CAP_EXEC),
        (printf_uint_t)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_32BIT | MALLOC_CAP_EXEC));
}

bool
ruuvi_gw_mark_app_valid_cancel_rollback(void)
{
    return fw_update_mark_app_valid_cancel_rollback();
}

bool
ruuvi_gw_fw_update_is_in_progress(void)
{
    return fw_update_is_in_progress();
}
