#pragma once

#include "../include/sdkconfig.h"
#define IDF_VER "v4.2.5"

// The firmware overrides these three Kconfig defaults in the root CMakeLists.txt.
#define CONFIG_MQTT_BUFFER_SIZE     1024
#define CONFIG_MQTT_OUTBOX_MAX_SIZE 4096
#define CONFIG_MQTT_TASK_PRIORITY   7
