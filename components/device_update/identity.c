#include "device_update_identity.h"

#include <string.h>

#define APP_SLOT_SIZE (1728U * 1024U)

static int known_name(const char *name)
{
    return strncmp(name, "s3pcm5102a-p1-wifi", 32) == 0 ||
           strncmp(name, "s3pcm5102a-p1-eth", 32) == 0;
}

static int sequence(const char *version, uint64_t *value)
{
    if (version[0] != 's' || version[11] != '-' || version[12] != 'g' || version[25] != '\0') {
        return 0;
    }
    *value = 0;
    for (int i = 1; i <= 10; ++i) {
        if (version[i] < '0' || version[i] > '9') {
            return 0;
        }
        *value = *value * 10 + (uint64_t)(version[i] - '0');
    }
    for (int i = 13; i < 25; ++i) {
        if (!((version[i] >= '0' && version[i] <= '9') ||
              (version[i] >= 'a' && version[i] <= 'f'))) {
            return 0;
        }
    }
    return *value != 0;
}

device_update_identity_result_t device_update_identity_accepts(
    const esp_app_desc_t *running, const esp_app_desc_t *candidate,
    const uint8_t running_image_sha256[32], const uint8_t candidate_image_sha256[32],
    uint32_t flash_size, uint32_t target_offset, size_t candidate_size,
    device_update_downgrade_policy_t downgrade_policy)
{
    uint64_t current, next;
    if (!running || !candidate || !running_image_sha256 || !candidate_image_sha256 ||
        flash_size != 16U * 1024U * 1024U ||
        (target_offset != 0x10000 && target_offset != 0x1c0000) ||
        candidate_size == 0 || candidate_size > APP_SLOT_SIZE ||
        !known_name(running->project_name) ||
        strncmp(running->project_name, candidate->project_name, 32) != 0 ||
        !sequence(running->version, &current) || !sequence(candidate->version, &next)) {
        return DEVICE_UPDATE_IDENTITY_REJECT;
    }
    if (next > current) {
        return DEVICE_UPDATE_IDENTITY_ACCEPT;
    }
    if (next < current && downgrade_policy == DEVICE_UPDATE_DOWNGRADE_CONFIRMED) {
        return DEVICE_UPDATE_IDENTITY_ACCEPT;
    }
    if (next == current && memcmp(running_image_sha256, candidate_image_sha256, 32) == 0) {
        return DEVICE_UPDATE_IDENTITY_NOOP;
    }
    return DEVICE_UPDATE_IDENTITY_REJECT;
}
