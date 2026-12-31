/**
 * @file test_ruuvi_gateway_main.cpp
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#include <cstdlib>
#include <cstring>
#include <set>
#include <string>
#include <string_view>
#include <vector>
#include "gtest/gtest.h"
#include "esp_log_wrapper.hpp"
#include "driver/gpio.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_transport_ssl.h"
#include "os_malloc.h"
#include "os_mutex.h"
#include "os_mutex_recursive.h"
#include "os_task.h"
#include "wrap_esp_err_to_name_r.h"
#include "ruuvi_gateway.h"
#include "adv_mqtt.h"
#include "adv_post.h"
#include "cjson_wrap.h"
#include "event_mgr.h"
#include "fw_update.h"
#include "gpio.h"
#include "gw_cfg_default_json.h"
#include "gw_cfg_log.h"
#include "gw_cfg_storage.h"
#include "gw_status.h"
#include "hmac_sha256.h"
#include "http_server_cb.h"
#include "leds.h"
#include "network_subsystem.h"
#include "nrf52fw.h"
#include "nrf52_boot_fault.h"
#include "partition_table.h"
#include "reset_info.h"
#include "reset_task.h"
#include "ruuvi_device_id.h"
#include "ruuvi_nvs.h"
#include "ruuvi_endpoint_ca_uart.h"
#include "time_task.h"
#include "wifi_manager.h"

extern "C" {
#include "api.h"

void
app_main(void);
}

namespace
{
constexpr nrf52_boot_fault_e EXPECTED_FAULT = NRF52_TEST_EXPECTED_FAULT;
static_assert(g_nrf52_configured_fault == EXPECTED_FAULT, "Fault mode does not match the Gateway startup test target");
static_assert(
    RUUVI_NRF52_FAULT_POWER_ON_ONLY == NRF52_TEST_EXPECTED_POWER_ON_ONLY,
    "Boot trigger does not match the Gateway startup test target");
static_assert(
    std::string_view { RUUVI_NRF52_FAULT_LABEL } == NRF52_TEST_EXPECTED_LABEL,
    "Fault label does not match the Gateway startup test target");

constexpr nrf52_device_id_t DEVICE_ID       = { { 0x10, 0x32, 0x54, 0x76, 0x98, 0xBA, 0xDC, 0xFE } };
constexpr char              DEVICE_ID_STR[] = "10:32:54:76:98:BA:DC:FE";
constexpr mac_address_bin_t DEVICE_MAC      = { { 0xA1, 0xB2, 0xC3, 0xD4, 0xE5, 0xF6 } };
constexpr mac_address_bin_t SAVED_MAC       = { { 0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF } };

// The real main loop and restart functions never return. End a simulated boot at those boundaries.
struct MainLoop
{
};
struct Restart
{
};
struct Rollback : Restart
{
};

struct SavedSettings
{
    mac_address_bin_t          mac {};
    std::string                coordinates;
    bool                       auto_update {};
    force_start_wifi_hotspot_e hotspot {};
};

struct Boot
{
    int                      reply_at_poll = -1;
    int                      polls {};
    int                      requests {};
    bool                     uart_started {};
    bool                     reply_before_request {};
    bool                     reply_after_timeout {};
    bool                     update_nrf52 {};
    bool                     fail_nrf52_fw {};
    bool                     manual_reset_mode {};
    bool                     fail_settings_load {};
    bool                     update_ap_active {};
    TickType_t               update_ap_ticks {};
    bool                     writes_prohibited {};
    bool                     nrf_ready {};
    bool                     failure_led {};
    esp_partition_t          running_partition {};
    esp_ota_img_states_t     image_state        = ESP_OTA_IMG_VALID;
    esp_err_t                image_state_result = ESP_OK;
    bool                     rollback_available = true;
    esp_err_t                rollback_result    = ESP_OK;
    std::vector<std::string> events;
    std::set<void*>          allocations;
    esp_reset_reason_t       reset_reason = ESP_RST_SW;
};

SavedSettings g_settings;
Boot          g_boot;

class TestGatewayStartup : public ::testing::Test
{
protected:
    void
    SetUp() override
    {
        esp_log_wrapper_init();
        g_settings = {};
        g_boot     = {};
    }

    static void
    reset_volatile_state()
    {
        if (g_boot.uart_started)
        {
            ruuvi_device_id_deinit();
        }
        gw_cfg_deinit();
        gw_cfg_default_deinit();
        EXPECT_TRUE(g_boot.allocations.empty());
        g_boot = {};
    }

    void
    TearDown() override
    {
        if (!IsSkipped())
        {
            reset_volatile_state();
        }
        esp_log_wrapper_deinit();
    }

    static void
    expect_nrf52_failure(
        const std::vector<std::string>& expected_events = { "read OTA state", "wait 30s", "restart" },
        const char*                     expected_log    = nullptr)
    {
        const SavedSettings before = g_settings;
        ASSERT_THROW(app_main(), Restart);
        EXPECT_EQ(!g_boot.fail_nrf52_fw, g_boot.uart_started);
        EXPECT_EQ(g_boot.fail_nrf52_fw ? 0 : 3, g_boot.requests);
        EXPECT_EQ(g_boot.fail_nrf52_fw ? 0 : 30, g_boot.polls);
        EXPECT_TRUE(g_boot.manual_reset_mode);
        EXPECT_FALSE(g_boot.nrf_ready);
        EXPECT_TRUE(g_boot.failure_led);
        EXPECT_FALSE(g_boot.update_ap_active);
        EXPECT_FALSE(gw_cfg_is_initialized());
        EXPECT_STREQ("", gw_cfg_default_device_info()->nrf52_device_id.str_buf);
        EXPECT_STREQ("", gw_cfg_default_get_lan_auth()->lan_auth_pass.buf);
        EXPECT_EQ(expected_events, g_boot.events);
        EXPECT_EQ(0, memcmp(&before.mac, &g_settings.mac, sizeof(before.mac)));
        EXPECT_EQ(before.coordinates, g_settings.coordinates);
        EXPECT_EQ(before.auto_update, g_settings.auto_update);
        EXPECT_EQ(before.hotspot, g_settings.hotspot);
        const std::string logs = esp_log_wrapper_get_logs();
        if (nullptr != expected_log)
        {
            EXPECT_NE(std::string::npos, logs.find(expected_log));
        }
        EXPECT_NE(
            std::string::npos,
            logs.find(
                g_boot.fail_nrf52_fw ? "nrf52fw_update_fw_if_necessary failed"
                                     : "Timed out waiting for the nRF52 device ID over UART after 3 attempts"));
        EXPECT_EQ("restart" == expected_events.back(), std::string::npos != logs.find("Restarting in 30 seconds"));
        if (g_boot.update_nrf52)
        {
            EXPECT_NE(std::string::npos, logs.find("Configure Ruuvi Gateway EEFF"));
        }
    }

    static void
    expect_success()
    {
        const bool auto_update = g_settings.auto_update;
        ASSERT_THROW(app_main(), MainLoop);
        EXPECT_FALSE(g_boot.manual_reset_mode);
        EXPECT_TRUE(g_boot.nrf_ready);
        EXPECT_FALSE(g_boot.failure_led);
        EXPECT_TRUE(gw_cfg_is_initialized());
        EXPECT_STREQ(DEVICE_ID_STR, gw_cfg_get_nrf52_device_id()->str_buf);
        EXPECT_EQ(0, memcmp(&DEVICE_MAC, &g_settings.mac, sizeof(DEVICE_MAC)));
        EXPECT_STRNE("", gw_cfg_default_get_lan_auth()->lan_auth_pass.buf);
        std::vector<std::string> expected = {
            "ready",         "check settings", "save MAC",       "MQTT task",           "device defaults",
            "read settings", "save settings",  "LAN auth",       "configuration ready", "enable writes",
            "Ruuvi key",     "custom key",     "statistics key", "subscribe",           "time",
            "network",
        };
        if (g_boot.update_nrf52)
        {
            expected.insert(expected.begin(), { "update successful", "clear update status", "stop update AP" });
        }
        // The default configuration uses an upstream endpoint, which confirms automatic updates later.
        expected.emplace_back(auto_update ? "write auto update flag" : "validate image");
        EXPECT_EQ(expected, g_boot.events);
        const std::string logs = esp_log_wrapper_get_logs();
        EXPECT_EQ(std::string::npos, logs.find("Timed out"));
        EXPECT_NE(std::string::npos, logs.find(std::string("### Init gw_cfg: device_id=") + DEVICE_ID_STR));
        if (NRF52_FAULT_NONE == EXPECTED_FAULT)
        {
            EXPECT_EQ(std::string::npos, logs.find("BENCH"));
        }
        else
        {
            EXPECT_NE(std::string::npos, logs.find("BENCH ONLY: nRF52 fault " NRF52_TEST_EXPECTED_LABEL));
        }
    }
};

TEST_F(TestGatewayStartup, immediate_response)
{
    g_boot.reply_at_poll = 0;
    expect_success();
    EXPECT_EQ(1, g_boot.requests);
    EXPECT_TRUE(gw_cfg_is_empty());
}

TEST_F(TestGatewayStartup, response_during_uart_startup)
{
    g_boot.reply_before_request = true;
    expect_success();
    EXPECT_EQ(0, g_boot.requests);
    EXPECT_EQ(0, g_boot.polls);
}

TEST_F(TestGatewayStartup, response_on_last_poll_of_last_attempt)
{
    g_boot.reply_at_poll = 30;
    expect_success();
    EXPECT_EQ(3, g_boot.requests);
    EXPECT_EQ(30, g_boot.polls);
}

TEST_F(TestGatewayStartup, successful_automatic_update_still_waits_for_upstream_confirmation)
{
    g_boot.image_state     = ESP_OTA_IMG_PENDING_VERIFY;
    g_settings.auto_update = true;
    g_boot.reply_at_poll   = 1;
    expect_success();
    EXPECT_FALSE(g_settings.auto_update);
}

TEST_F(TestGatewayStartup, timeout_on_unconfigured_gateway)
{
    expect_nrf52_failure();
}

class TestGatewayPowerOnFault : public TestGatewayStartup
{
protected:
    void
    SetUp() override
    {
        TestGatewayStartup::SetUp();
        if (NRF52_FAULT_ID_TIMEOUT_NO_BACKUP != EXPECTED_FAULT)
        {
            GTEST_SKIP() << "Requires the ID_TIMEOUT_NO_BACKUP test variant";
        }
    }
};

TEST_F(TestGatewayPowerOnFault, power_on_fault_ignores_uart_replies_then_recovers_on_software_restart)
{
    g_settings.mac              = SAVED_MAC;
    g_boot.reset_reason         = ESP_RST_POWERON;
    g_boot.reply_before_request = true;
    g_boot.reply_at_poll        = 0;
    g_boot.reply_after_timeout  = true;
    expect_nrf52_failure({ "read OTA state", "wait 30s", "restart" }, "BENCH: ignoring nRF52 device ID");

    reset_volatile_state();
    g_boot.reply_at_poll = 0;
    expect_success();
}

TEST_F(TestGatewayPowerOnFault, no_backup_fault_suppresses_rollback_of_pending_image_with_real_backup)
{
    g_boot.reset_reason       = ESP_RST_POWERON;
    g_boot.reply_at_poll      = 0;
    g_boot.image_state        = ESP_OTA_IMG_PENDING_VERIFY;
    g_boot.rollback_available = true;
    expect_nrf52_failure(
        { "read OTA state", "check rollback", "wait 30s", "restart" },
        "BENCH: simulating unavailable rollback");
}

TEST_F(TestGatewayPowerOnFault, no_backup_fault_does_not_mask_earlier_swd_failure)
{
    g_boot.reset_reason  = ESP_RST_POWERON;
    g_boot.image_state   = ESP_OTA_IMG_PENDING_VERIFY;
    g_boot.fail_nrf52_fw = true;
    expect_nrf52_failure({ "read OTA state", "check rollback", "rollback" });
}

TEST_F(TestGatewayPowerOnFault, no_backup_fault_does_not_mask_earlier_flash_failure)
{
    g_settings.mac       = SAVED_MAC;
    g_boot.reset_reason  = ESP_RST_POWERON;
    g_boot.image_state   = ESP_OTA_IMG_PENDING_VERIFY;
    g_boot.update_nrf52  = true;
    g_boot.fail_nrf52_fw = true;
    expect_nrf52_failure({ "update failed", "stop update AP", "read OTA state", "check rollback", "rollback" });
}

TEST_F(TestGatewayStartup, force_flash_is_active_on_both_power_on_and_software_restart)
{
    if (NRF52_FAULT_FORCE_FLASH != EXPECTED_FAULT)
    {
        GTEST_SKIP() << "Requires the FORCE_FLASH test variant";
    }
    g_boot.reset_reason  = ESP_RST_POWERON;
    g_boot.update_nrf52  = true;
    g_boot.reply_at_poll = 0;
    EXPECT_EQ(NRF52_FAULT_FORCE_FLASH, nrf52_boot_fault());
    expect_success();

    reset_volatile_state();
    g_boot.update_nrf52  = true;
    g_boot.reply_at_poll = 0;
    EXPECT_EQ(NRF52_FAULT_FORCE_FLASH, nrf52_boot_fault());
    expect_success();
}

TEST_F(TestGatewayStartup, timeout_with_saved_mac_and_configuration_then_recovery)
{
    g_settings.mac         = SAVED_MAC;
    g_settings.coordinates = "saved location";
    g_settings.hotspot     = FORCE_START_WIFI_HOTSPOT_ONCE;
    expect_nrf52_failure();

    reset_volatile_state();
    g_boot.reply_at_poll = 1;
    expect_success();
    EXPECT_FALSE(gw_cfg_is_empty());
    EXPECT_EQ("saved location", g_settings.coordinates);
}

TEST_F(TestGatewayStartup, confirmed_image_restarts_even_with_auto_update_flag_and_backup)
{
    g_settings.mac         = SAVED_MAC;
    g_settings.auto_update = true;
    expect_nrf52_failure();
}

TEST_F(TestGatewayStartup, uart_timeout_rolls_back_pending_image_immediately_then_delays_confirmed_image_restart)
{
    g_settings.mac         = SAVED_MAC;
    g_settings.coordinates = "saved location";
    g_boot.image_state     = ESP_OTA_IMG_PENDING_VERIFY;
    expect_nrf52_failure({ "read OTA state", "check rollback", "rollback" });

    reset_volatile_state();
    expect_nrf52_failure();

    reset_volatile_state();
    g_boot.reply_at_poll = 1;
    expect_success();
    EXPECT_EQ("saved location", g_settings.coordinates);
}

TEST_F(TestGatewayStartup, pending_image_without_backup_restarts_without_confirmation)
{
    g_boot.image_state        = ESP_OTA_IMG_PENDING_VERIFY;
    g_boot.rollback_available = false;
    expect_nrf52_failure({ "read OTA state", "check rollback", "wait 30s", "restart" });
}

TEST_F(TestGatewayStartup, rollback_error_falls_back_to_restart)
{
    g_boot.image_state     = ESP_OTA_IMG_PENDING_VERIFY;
    g_boot.rollback_result = ESP_FAIL;
    expect_nrf52_failure({ "read OTA state", "check rollback", "rollback", "wait 30s", "restart" });
}

TEST_F(TestGatewayStartup, corrupt_ota_record_cannot_authorize_rollback)
{
    // The patched state reader also returns the recorded state when its CRC is invalid.
    g_boot.image_state        = ESP_OTA_IMG_PENDING_VERIFY;
    g_boot.image_state_result = ESP_ERR_INVALID_CRC;
    expect_nrf52_failure();
}

TEST_F(TestGatewayStartup, failed_swd_check_restarts_confirmed_image_without_starting_uart)
{
    g_boot.fail_nrf52_fw = true;
    expect_nrf52_failure();
}

TEST_F(TestGatewayStartup, failed_swd_check_rolls_back_pending_image_immediately)
{
    g_boot.fail_nrf52_fw   = true;
    g_boot.image_state     = ESP_OTA_IMG_PENDING_VERIFY;
    g_settings.auto_update = true;
    expect_nrf52_failure({ "read OTA state", "check rollback", "rollback" });
}

TEST_F(TestGatewayStartup, failed_nrf52_update_reports_failure_for_five_seconds_then_rolls_back_pending_image)
{
    g_settings.mac       = SAVED_MAC;
    g_boot.update_nrf52  = true;
    g_boot.fail_nrf52_fw = true;
    g_boot.image_state   = ESP_OTA_IMG_PENDING_VERIFY;
    expect_nrf52_failure({ "update failed", "stop update AP", "read OTA state", "check rollback", "rollback" });
}

TEST_F(TestGatewayStartup, failed_nrf52_update_closes_hotspot_before_confirmed_image_restart_delay)
{
    g_settings.mac       = SAVED_MAC;
    g_boot.update_nrf52  = true;
    g_boot.fail_nrf52_fw = true;
    expect_nrf52_failure({ "update failed", "stop update AP", "read OTA state", "wait 30s", "restart" });
}

TEST_F(TestGatewayStartup, late_response_cannot_resume_startup_or_identify_the_next_boot)
{
    g_boot.reply_after_timeout = true;
    expect_nrf52_failure();

    reset_volatile_state();
    expect_nrf52_failure();
}

TEST_F(TestGatewayStartup, timeout_after_nrf52_update_keeps_configuration_writes_disabled)
{
    g_settings.mac      = SAVED_MAC;
    g_boot.update_nrf52 = true;
    expect_nrf52_failure(
        { "update successful", "clear update status", "stop update AP", "read OTA state", "wait 30s", "restart" });
    EXPECT_TRUE(g_boot.writes_prohibited);
}

TEST_F(TestGatewayStartup, failure_loading_final_settings_does_not_use_provisional_defaults)
{
    g_boot.reply_at_poll      = 1;
    g_boot.fail_settings_load = true;
    ASSERT_THROW(app_main(), Rollback);
    const std::vector<std::string> expected = {
        "ready",           "check settings", "save MAC",       "MQTT task",
        "device defaults", "read settings",  "check rollback", "rollback",
    };
    EXPECT_EQ(expected, g_boot.events);
    EXPECT_FALSE(gw_cfg_is_initialized());
    EXPECT_NE(std::string::npos, esp_log_wrapper_get_logs().find("Can't get settings from flash"));
}
} // namespace

extern "C" {

esp_reset_reason_t
esp_reset_reason(void)
{
    EXPECT_NE(NRF52_FAULT_NONE, g_nrf52_configured_fault);
    return g_boot.reset_reason;
}

void
adv_post_init(void)
{
    g_boot.uart_started = true;
    EXPECT_FALSE(g_boot.nrf_ready);
    EXPECT_FALSE(gw_cfg_is_initialized());
    if (g_boot.reply_before_request)
    {
        ruuvi_device_id_set(&DEVICE_ID, &DEVICE_MAC);
    }
}

int8_t
api_send_get_device_id(const uint32_t cmd)
{
    EXPECT_TRUE(g_boot.uart_started);
    EXPECT_EQ(RE_CA_UART_GET_DEVICE_ID, cmd);
    EXPECT_EQ(10 * g_boot.requests, g_boot.polls);
    ++g_boot.requests;
    if (0 == g_boot.reply_at_poll)
    {
        ruuvi_device_id_set(&DEVICE_ID, &DEVICE_MAC);
    }
    return 0;
}

void
vTaskDelay(const TickType_t ticks)
{
    if (g_boot.failure_led)
    {
        EXPECT_TRUE(g_boot.manual_reset_mode);
        EXPECT_FALSE(g_boot.update_ap_active);
        EXPECT_EQ(pdMS_TO_TICKS(30000), ticks);
        g_boot.events.emplace_back("wait 30s");
        if (g_boot.reply_after_timeout)
        {
            ruuvi_device_id_set(&DEVICE_ID, &DEVICE_MAC);
        }
        return;
    }
    if (g_boot.update_ap_active)
    {
        EXPECT_TRUE(g_boot.writes_prohibited);
        g_boot.update_ap_ticks += ticks;
        return;
    }
    if (!g_boot.uart_started)
    {
        EXPECT_TRUE(g_boot.events.empty()); // No extra delay between stopping the update AP and checking OTA state.
        return;
    }
    EXPECT_EQ(pdMS_TO_TICKS(100), ticks);
    ++g_boot.polls;
    if (g_boot.reply_at_poll == g_boot.polls)
    {
        ruuvi_device_id_set(&DEVICE_ID, &DEVICE_MAC);
    }
}

void
gw_status_set_nrf_status(void)
{
    g_boot.nrf_ready = true;
}

void
gw_status_clear_nrf_status(void)
{
    g_boot.nrf_ready = false;
}

void
leds_notify_nrf52_ready(void)
{
    EXPECT_TRUE(g_boot.nrf_ready);
    g_boot.events.emplace_back("ready");
}

void
leds_notify_nrf52_failure(void)
{
    EXPECT_FALSE(g_boot.nrf_ready);
    g_boot.failure_led = true;
}

mac_address_bin_t
settings_read_mac_addr(void)
{
    return g_settings.mac;
}

void
settings_update_mac_addr(const mac_address_bin_t mac)
{
    g_boot.events.emplace_back("save MAC");
    g_settings.mac = mac;
}

void
settings_write_mac_addr(const mac_address_bin_t* const p_mac)
{
    g_boot.events.emplace_back("write MAC");
    g_settings.mac = *p_mac;
}

bool
settings_check_in_flash(void)
{
    g_boot.events.emplace_back("check settings");
    return true;
}

void
ruuvi_nvs_erase(void)
{
    g_boot.events.emplace_back("erase settings");
    g_settings = SavedSettings {};
}

void
gw_cfg_storage_deinit_erase_init(void)
{
    ADD_FAILURE() << "Unexpected factory reset";
}

bool
gw_cfg_default_json_read(gw_cfg_t* const p_cfg)
{
    g_boot.events.emplace_back("device defaults");
    EXPECT_STREQ(DEVICE_ID_STR, p_cfg->device_info.nrf52_device_id.str_buf);
    return false;
}

const gw_cfg_t*
settings_get_from_flash(const bool allow_updates, settings_in_nvs_status_e* const p_status)
{
    g_boot.events.emplace_back("read settings");
    EXPECT_TRUE(allow_updates);
    if (g_boot.fail_settings_load)
    {
        return nullptr;
    }
    auto* p_cfg = static_cast<gw_cfg_t*>(os_calloc(1, sizeof(gw_cfg_t)));
    gw_cfg_default_get(p_cfg);
    *p_status = g_settings.coordinates.empty() ? SETTINGS_IN_NVS_STATUS_NOT_EXIST : SETTINGS_IN_NVS_STATUS_OK;
    snprintf(
        p_cfg->ruuvi_cfg.coordinates.buf,
        sizeof(p_cfg->ruuvi_cfg.coordinates.buf),
        "%s",
        g_settings.coordinates.c_str());
    return p_cfg;
}

void
settings_save_to_flash(const gw_cfg_t* const p_cfg)
{
    g_boot.events.emplace_back("save settings");
    g_settings.coordinates = (nullptr != p_cfg) ? p_cfg->ruuvi_cfg.coordinates.buf : "";
}

bool
settings_read_flag_rebooting_after_auto_update(void)
{
    return g_settings.auto_update;
}

void
settings_write_flag_rebooting_after_auto_update(const bool value)
{
    g_boot.events.emplace_back("write auto update flag");
    g_settings.auto_update = value;
}

force_start_wifi_hotspot_e
settings_read_flag_force_start_wifi_hotspot(void)
{
    return g_settings.hotspot;
}

void
settings_write_flag_force_start_wifi_hotspot(const force_start_wifi_hotspot_e value)
{
    g_boot.events.emplace_back("write hotspot flag");
    g_settings.hotspot = value;
}

void
event_mgr_notify(const event_mgr_ev_e event)
{
    EXPECT_EQ(EVENT_MGR_EV_GW_CFG_READY, event);
    g_boot.events.emplace_back("configuration ready");
}

void
adv_mqtt_init(void)
{
    g_boot.events.emplace_back("MQTT task");
}

bool
http_server_set_auth(
    const http_server_auth_type_e auth_type,
    const http_server_auth_user_t*,
    const http_server_auth_pass_t* const p_pass,
    const http_server_auth_api_key_t*,
    const http_server_auth_api_key_t*)
{
    if (HTTP_SERVER_AUTH_TYPE_ALLOW == auth_type)
    {
        EXPECT_TRUE(g_boot.writes_prohibited);
        return true;
    }
    EXPECT_EQ(HTTP_SERVER_AUTH_TYPE_DEFAULT, auth_type);
    EXPECT_STRNE("", p_pass->buf);
    g_boot.events.emplace_back("LAN auth");
    return true;
}

void
http_server_cb_prohibit_cfg_updating(void)
{
    g_boot.writes_prohibited = true;
}

void
http_server_cb_allow_cfg_updating(void)
{
    g_boot.writes_prohibited = false;
    g_boot.events.emplace_back("enable writes");
}

bool
hmac_sha256_set_key_for_http_ruuvi(const char* const p_key)
{
    EXPECT_STREQ(DEVICE_ID_STR, p_key);
    g_boot.events.emplace_back("Ruuvi key");
    return true;
}

bool
hmac_sha256_set_key_for_http_custom(const char* const p_key)
{
    EXPECT_STREQ(DEVICE_ID_STR, p_key);
    g_boot.events.emplace_back("custom key");
    return true;
}

bool
hmac_sha256_set_key_for_stats(const char* const p_key)
{
    EXPECT_STREQ(DEVICE_ID_STR, p_key);
    g_boot.events.emplace_back("statistics key");
    return true;
}

void
main_task_subscribe_events(void)
{
    g_boot.events.emplace_back("subscribe");
}

bool
time_task_init(void)
{
    g_boot.events.emplace_back("time");
    return true;
}

bool
network_subsystem_init(const force_start_wifi_hotspot_e hotspot, const gw_cfg_t* const p_cfg)
{
    EXPECT_EQ(g_settings.hotspot, hotspot);
    EXPECT_EQ(g_settings.coordinates, p_cfg->ruuvi_cfg.coordinates.buf);
    EXPECT_STREQ(DEVICE_ID_STR, p_cfg->device_info.nrf52_device_id.str_buf);
    g_boot.events.emplace_back("network");
    return true;
}

void
main_loop(void)
{
    throw MainLoop {};
}

void
gateway_restart_immediate_no_cleanup(const char* const p_msg)
{
    EXPECT_STREQ("nRF52 startup failed", p_msg);
    g_boot.events.emplace_back("restart");
    throw Restart {};
}

const esp_partition_t*
esp_ota_get_running_partition(void)
{
    return &g_boot.running_partition;
}

esp_err_t
esp_ota_get_state_partition_patched(const esp_partition_t* const p_partition, esp_ota_img_states_t* const p_ota_state)
{
    EXPECT_EQ(&g_boot.running_partition, p_partition);
    g_boot.events.emplace_back("read OTA state");
    *p_ota_state = g_boot.image_state;
    return g_boot.image_state_result;
}

bool
fw_update_mark_app_valid_cancel_rollback(void)
{
    g_boot.events.emplace_back("validate image");
    return true;
}

bool
esp_ota_check_rollback_is_possible(void)
{
    g_boot.events.emplace_back("check rollback");
    return g_boot.rollback_available;
}

esp_err_t
esp_ota_mark_app_invalid_rollback_and_reboot(void)
{
    g_boot.events.emplace_back("rollback");
    if (ESP_OK != g_boot.rollback_result)
    {
        return g_boot.rollback_result;
    }
    throw Rollback {};
}

void
esp_restart(void)
{
    ADD_FAILURE() << "Unexpected plain restart";
    throw Restart {};
}

bool
nrf52fw_update_fw_if_necessary(
    const char*,
    const nrf52fw_update_fw_cb_params_t* const p_callbacks,
    ruuvi_nrf52_fw_ver_t* const                p_version,
    const bool                                 flag_run_fw_after_update)
{
    EXPECT_TRUE(flag_run_fw_after_update);
    g_boot.manual_reset_mode = true;
    if (g_boot.update_nrf52)
    {
        p_callbacks->cb_before_updating();
        EXPECT_TRUE(g_boot.update_ap_active);
        p_callbacks->cb_after_updating(!g_boot.fail_nrf52_fw);
    }
    if (g_boot.fail_nrf52_fw)
    {
        return false;
    }
    g_boot.manual_reset_mode = false;
    p_version->version       = 0x02000000;
    return true;
}

void
nrf52fw_set_manual_reset_mode(const bool flag_manual_reset_mode)
{
    g_boot.manual_reset_mode = flag_manual_reset_mode;
}

bool
wifi_init(const bool connect_sta, const wifiman_config_t*, const char*)
{
    EXPECT_TRUE(g_boot.update_nrf52);
    EXPECT_FALSE(connect_sta);
    EXPECT_TRUE(g_boot.writes_prohibited);
    return true;
}

void
start_wifi_ap(void)
{
    EXPECT_TRUE(g_boot.update_nrf52);
    g_boot.update_ap_active = true;
}

void
wifi_manager_stop_ap(void)
{
    EXPECT_TRUE(g_boot.update_ap_active);
    EXPECT_EQ(pdMS_TO_TICKS(5000), g_boot.update_ap_ticks);
    g_boot.events.emplace_back("stop update AP");
    g_boot.update_ap_active = false;
}

void*
os_calloc(const size_t count, const size_t size)
{
    void* const ptr = calloc(count, size);
    EXPECT_NE(nullptr, ptr);
    EXPECT_TRUE(g_boot.allocations.insert(ptr).second);
    return ptr;
}

void*
os_malloc(const size_t size)
{
    return os_calloc(1, size);
}

void
os_free_internal(void* ptr)
{
    if (nullptr != ptr)
    {
        ASSERT_EQ(1U, g_boot.allocations.erase(ptr));
        free(ptr);
    }
}

os_mutex_t
os_mutex_create_static(os_mutex_static_t* const p_mem)
{
    return reinterpret_cast<os_mutex_t>(p_mem);
}

void
os_mutex_delete(os_mutex_t* const p_mutex)
{
    *p_mutex = nullptr;
}

void
os_mutex_lock(os_mutex_t mutex)
{
    EXPECT_NE(nullptr, mutex);
}

void
os_mutex_unlock(os_mutex_t mutex)
{
    EXPECT_NE(nullptr, mutex);
}

os_mutex_recursive_t
os_mutex_recursive_create_static(os_mutex_recursive_static_t* const p_mem)
{
    return reinterpret_cast<os_mutex_recursive_t>(p_mem);
}

void
os_mutex_recursive_delete(os_mutex_recursive_t* const p_mutex)
{
    *p_mutex = nullptr;
}

void
os_mutex_recursive_lock(os_mutex_recursive_t mutex)
{
    EXPECT_NE(nullptr, mutex);
}

void
os_mutex_recursive_unlock(os_mutex_recursive_t mutex)
{
    EXPECT_NE(nullptr, mutex);
}

const char*
os_task_get_name(void)
{
    return "main";
}

os_task_priority_t
os_task_get_priority(void)
{
    return 0;
}

const char*
wrap_esp_err_to_name_r(const esp_err_t code, char* const p_buf, const size_t len)
{
    snprintf(p_buf, len, "Error 0x%x(%d)", code, code);
    return p_buf;
}

int
gpio_get_level(gpio_num_t)
{
    return 1;
}

bool
gw_status_is_waiting_auto_cfg_by_wps(void)
{
    return false;
}

const char*
fw_update_get_current_fatfs_nrf52_partition_name(void)
{
    return "fatfs_nrf52";
}

const char*
fw_update_get_current_fatfs_gwui_partition_name(void)
{
    return "fatfs_gwui";
}

ruuvi_esp32_fw_ver_str_t
fw_update_get_cur_version(void)
{
    return { "v1.0.0" };
}

esp_err_t
esp_read_mac(uint8_t* const p_mac, esp_mac_type_t)
{
    memset(p_mac, 0, MAC_ADDRESS_NUM_BYTES);
    return ESP_OK;
}

esp_err_t
esp_task_wdt_reset(void)
{
    return ESP_OK;
}

bool
esp_transport_ssl_set_saved_ticket_hostname(uint32_t, const mbedtls_ssl_hostname_t*)
{
    return true;
}

bool
leds_init(bool)
{
    return true;
}

bool
main_loop_init(void)
{
    return true;
}

bool
fw_update_read_flash_info_and_check_signatures(void)
{
    return true;
}

bool
event_mgr_init(void)
{
    return true;
}

bool
gw_status_init(void)
{
    return true;
}

bool
reset_task_init(void)
{
    return true;
}

bool
ruuvi_nvs_init(void)
{
    return true;
}

bool
ruuvi_nvs_deinit(void)
{
    return true;
}

bool
ruuvi_nvs_init_gw_cfg_storage(void)
{
    return true;
}

void
reset_info_init(void)
{
}

void
reset_info_set_sw(const char*)
{
}

void
fw_update_init(void)
{
}

void
cjson_wrap_init(void)
{
}

void
partition_table_update_init_mutex(void)
{
}

void
gpio_init(void)
{
}

void
nrf52fw_hw_reset_nrf52(bool)
{
}

void
tls_shared_buf_init(void)
{
}

void
esp_tls_set_mode_mandatory_pre_allocated_in_out_buf(void)
{
}

void
esp_transport_ssl_init_saved_tickets_storage(void)
{
}

void
main_task_init_timers(void)
{
}

void
leds_notify_nrf52_fw_check(void)
{
}

void
leds_notify_nrf52_fw_updating(void)
{
}

void
leds_notify_cfg_erased(void)
{
}

void
fw_update_set_stage_nrf52_updating(void)
{
}

void
fw_update_nrf52fw_cb_progress(size_t, size_t, void*)
{
}

void
fw_update_set_extra_info_for_status_json_update_successful(void)
{
    EXPECT_TRUE(g_boot.update_ap_active);
    EXPECT_EQ(0U, g_boot.update_ap_ticks);
    g_boot.events.emplace_back("update successful");
}

void
fw_update_set_extra_info_for_status_json_update_reset(void)
{
    EXPECT_TRUE(g_boot.update_ap_active);
    EXPECT_EQ(pdMS_TO_TICKS(5000), g_boot.update_ap_ticks);
    g_boot.events.emplace_back("clear update status");
}

void
fw_update_set_extra_info_for_status_json_update_failed_nrf52(const char* const p_message)
{
    EXPECT_TRUE(g_boot.update_ap_active);
    EXPECT_EQ(0U, g_boot.update_ap_ticks);
    EXPECT_STREQ("Failed to update nRF52 firmware", p_message);
    g_boot.events.emplace_back("update failed");
}

void
main_task_send_sig_deactivate_cfg_mode(void)
{
}

void
gw_cfg_log(const gw_cfg_t*, const char*, bool)
{
}

} // extern "C"
