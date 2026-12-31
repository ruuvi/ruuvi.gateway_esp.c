/**
 * @file nrf52_boot_fault.c
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#include "nrf52_boot_fault.h"
#include <stdbool.h>
#include <esp_system.h>

nrf52_boot_fault_e
nrf52_boot_fault(void)
{
    static const bool power_on_only = RUUVI_NRF52_FAULT_POWER_ON_ONLY;

    // A software restart must be able to recover without reflashing the Gateway.
    if (power_on_only && (ESP_RST_POWERON != esp_reset_reason()))
    {
        return NRF52_FAULT_NONE;
    }
    return g_nrf52_configured_fault;
}
