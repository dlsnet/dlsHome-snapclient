#include <assert.h>
#include <string.h>
#include "device_update_identity.h"

int main(void)
{
    esp_app_desc_t running = {0}, candidate = {0};
    uint8_t old_hash[32] = {0}, new_hash[32] = {1};
    strcpy(running.project_name, "s3pcm5102a-p1-wifi");
    strcpy(candidate.project_name, running.project_name);
    strcpy(running.version, "s0000000001-g123456789abc");
    strcpy(candidate.version, "s0000000002-g123456789abc");
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x1000000, 0x1c0000, 1728 * 1024, DEVICE_UPDATE_DOWNGRADE_DENY) ==
           DEVICE_UPDATE_IDENTITY_ACCEPT);
    strcpy(candidate.version, running.version);
    assert(device_update_identity_accepts(&running, &candidate, old_hash, old_hash,
                                          0x1000000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_DENY) ==
           DEVICE_UPDATE_IDENTITY_NOOP);
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x1000000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_DENY) ==
           DEVICE_UPDATE_IDENTITY_REJECT);
    strcpy(candidate.version, "s0000000000-g123456789abc");
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x1000000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_DENY) ==
           DEVICE_UPDATE_IDENTITY_REJECT);
    strcpy(candidate.version, "s0000000002-g123456789abc");
    strcpy(running.version, "s0000000003-g123456789abc");
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x1000000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_DENY) ==
           DEVICE_UPDATE_IDENTITY_REJECT);
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x1000000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_CONFIRMED) ==
           DEVICE_UPDATE_IDENTITY_ACCEPT);
    strcpy(candidate.version, running.version);
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x1000000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_CONFIRMED) ==
           DEVICE_UPDATE_IDENTITY_REJECT);
    strcpy(candidate.version, "s0000000002-g123456789abc");
    assert(device_update_identity_accepts(&running, &candidate, old_hash, new_hash,
                                          0x800000, 0x1c0000, 4096, DEVICE_UPDATE_DOWNGRADE_DENY) ==
           DEVICE_UPDATE_IDENTITY_REJECT);
    return 0;
}
