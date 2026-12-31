# A cached selector alone must never authorize a subsequent hardware test build.
if(NOT "$ENV{RUUVI_NRF52_BENCH}" STREQUAL "1")
    message(FATAL_ERROR
        "This build directory selects an nRF52 hardware test. "
        "Reconfigure with -D RUUVI_NRF52_FAULT=NONE for normal firmware, "
        "or prefix the test build command with RUUVI_NRF52_BENCH=1.")
endif()
