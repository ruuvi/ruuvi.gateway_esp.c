/**
 * @file nrf52_boot_fault.h
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#ifndef RUUVI_NRF52_BOOT_FAULT_H
#define RUUVI_NRF52_BOOT_FAULT_H

#ifdef __cplusplus
extern "C" {
#endif

typedef enum nrf52_boot_fault_e
{
    NRF52_FAULT_NONE,
    NRF52_FAULT_ID_TIMEOUT,
    NRF52_FAULT_ID_TIMEOUT_NO_BACKUP,
    NRF52_FAULT_SWD_INIT,
    NRF52_FAULT_NVMC_BUSY,
    NRF52_FAULT_UPDATE_FAILED,
    NRF52_FAULT_FORCE_FLASH,
} nrf52_boot_fault_e;

// Keep the initializer visible in every translation unit. The compiler checks all
// bench paths and can remove them for NONE without link-time optimization.
static const nrf52_boot_fault_e g_nrf52_configured_fault = RUUVI_NRF52_FAULT;

/** The active fault for this boot, or NONE if the trigger did not match. */
nrf52_boot_fault_e
nrf52_boot_fault(void);

/** Exercise the NVMC timeout using only READY reads, without starting a flash operation. */
void
nrf52swd_inject_nvmc_busy(void);

#ifdef __cplusplus
}
#endif

#endif // RUUVI_NRF52_BOOT_FAULT_H
