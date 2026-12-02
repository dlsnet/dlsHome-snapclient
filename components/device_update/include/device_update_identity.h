#pragma once

#include <stddef.h>
#include <stdint.h>
#include "esp_app_desc.h"

typedef enum {
    DEVICE_UPDATE_IDENTITY_REJECT = 0,
    DEVICE_UPDATE_IDENTITY_ACCEPT,
    DEVICE_UPDATE_IDENTITY_NOOP,
} device_update_identity_result_t;

typedef enum {
    DEVICE_UPDATE_DOWNGRADE_DENY = 0,
    // Task 5 may select this only after a second confirmation bound to the candidate hash and session.
    DEVICE_UPDATE_DOWNGRADE_CONFIRMED,
} device_update_downgrade_policy_t;

device_update_identity_result_t device_update_identity_accepts(
    const esp_app_desc_t *running, const esp_app_desc_t *candidate,
    const uint8_t running_image_sha256[32], const uint8_t candidate_image_sha256[32],
    uint32_t flash_size, uint32_t target_offset, size_t candidate_size,
    device_update_downgrade_policy_t downgrade_policy);
