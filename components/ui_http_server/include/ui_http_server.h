#pragma once

#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#include "esp_http_server.h"

typedef enum {
    MANAGEMENT_AUDIO_OK = 0,
    MANAGEMENT_AUDIO_BOARD_FAILED,
    MANAGEMENT_AUDIO_CODEC_FAILED,
    MANAGEMENT_AUDIO_PLAYER_FAILED,
    MANAGEMENT_AUDIO_COORDINATOR_FAILED,
} management_audio_fault_t;

esp_err_t management_entropy_start(void);
bool management_entropy_ready(void);
esp_err_t management_identity_load(const uint8_t **cert, size_t *cert_len,
                                   const uint8_t **key, size_t *key_len);
esp_err_t management_start(void);
esp_err_t management_playback_get(httpd_req_t *req);
esp_err_t management_diagnostics_get(httpd_req_t *req);
esp_err_t management_playback_put(httpd_req_t *req);
esp_err_t management_rgb_get(httpd_req_t *req);
esp_err_t management_rgb_put(httpd_req_t *req);
esp_err_t management_rgb_identify(httpd_req_t *req);
void management_set_audio_fault(management_audio_fault_t fault);
management_audio_fault_t management_get_audio_fault(void);
esp_err_t management_auth_init(void);
bool management_auth_enrolled(void);
esp_err_t management_auth_enroll(const uint8_t *password, size_t length);
bool management_auth_check(httpd_req_t *req);
/* Read-only requests need the session cookie but no Origin or CSRF header. */
bool management_auth_session_snapshot(httpd_req_t *req, uint32_t *generation);
bool management_auth_session_current(uint32_t generation);
bool management_auth_origin(httpd_req_t *req);
bool management_auth_bootstrap_check(httpd_req_t *req);
const char *management_auth_bootstrap(void);
/* Returns 0 on success, 1 on bad credentials, 2 while throttled. */
int management_auth_login(const uint8_t *password, size_t length,
                          char cookie[65], char csrf[65]);
void management_auth_logout(void);
esp_err_t management_certificate_fingerprint(uint8_t fingerprint[32]);
