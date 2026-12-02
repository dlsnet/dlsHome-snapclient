#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

typedef struct {
    char project[32];
    char version[32];
    char image_url[256];
    size_t length;
    uint8_t sha256[32];
    bool compatible;
} device_update_feed_metadata_t;
typedef bool (*device_update_feed_cancel_t)(void *context);
typedef void (*device_update_feed_progress_t)(size_t received, size_t total, void *context);
/* Atomically reserves the right to select boot after the complete image body. */
typedef bool (*device_update_feed_commit_t)(void *context);

bool device_update_feed_url_valid(const char *url);
esp_err_t device_update_feed_check(const char *metadata_url,
                                   device_update_feed_metadata_t *metadata,
                                   device_update_feed_cancel_t cancel, void *context);
esp_err_t device_update_feed_install(const char *metadata_url,
                                     const device_update_feed_metadata_t *expected,
                                     device_update_feed_cancel_t cancel,
                                     device_update_feed_progress_t progress,
                                     device_update_feed_commit_t commit, void *context,
                                     bool *committed);
