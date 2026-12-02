#include "ui_http_server.h"
#include "player.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

static esp_err_t reply(httpd_req_t *req, const char *status, const char *message) {
    httpd_resp_set_status(req, status);
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "text/plain; charset=utf-8");
    return httpd_resp_sendstr(req, message);
}

esp_err_t management_playback_get(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL))
        return reply(req, "401 Unauthorized", "Sign in required");
    player_status_snapshot_t status;
    player_get_status_snapshot(&status);
    char body[384];
    int length = snprintf(body, sizeof(body),
        "{\"connected\":%s,\"ready\":%s,\"codec\":%u,\"rate\":%ld,\"bits\":%u,\"channels\":%u,"
        "\"serverMuted\":%s,\"serverVolume\":%u,\"localEnabled\":%s,\"localTrim\":%u,"
        "\"effectiveMuted\":%s,\"effectiveVolume\":%u,\"effectiveGainBps\":%u,\"queuedFrames\":%" PRIu64 ","
        "\"transmittedFrames\":%" PRIu64 ",\"audioFault\":%u}",
        status.connected ? "true" : "false", status.ready ? "true" : "false",
        (unsigned)status.codec, (long)status.sample_rate, (unsigned)status.bits,
        (unsigned)status.channels, status.server_muted ? "true" : "false",
        (unsigned)status.server_volume, status.local_enabled ? "true" : "false",
        (unsigned)status.local_trim, status.effective_muted ? "true" : "false",
        (unsigned)status.effective_volume, (unsigned)status.effective_gain_bps, status.queued_frames,
        status.transmitted_frames, (unsigned)management_get_audio_fault());
    if (length < 0 || (size_t)length >= sizeof(body)) return ESP_FAIL;
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, body, length);
}

esp_err_t management_playback_put(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL)) {
        reply(req, "401 Unauthorized", "Sign in required");
        return ESP_FAIL;
    }
    if (!management_auth_check(req)) {
        reply(req, "403 Forbidden", "Origin or CSRF rejected");
        return ESP_FAIL;
    }
    if (req->content_len < 3 || req->content_len > 5) {
        reply(req, "400 Bad Request", "Expected enabled,trim");
        return ESP_FAIL;
    }
    char body[6] = {0};
    int used = 0;
    while (used < req->content_len) {
        int got = httpd_req_recv(req, body + used, req->content_len - used);
        if (got <= 0) {
            reply(req, "408 Request Timeout", "Request interrupted");
            return ESP_FAIL;
        }
        used += got;
    }
    unsigned enabled, trim;
    int consumed = 0;
    if (sscanf(body, "%u,%u%n", &enabled, &trim, &consumed) != 2 ||
        consumed != used || enabled > 1 || trim > 100)
        return reply(req, "400 Bad Request", "Invalid playback controls");
    esp_err_t err = player_set_local_controls(enabled, trim);
    if (err == ESP_ERR_INVALID_STATE)
        return reply(req, "503 Service Unavailable", "Player unavailable");
    if (err != ESP_OK)
        return reply(req, "500 Internal Server Error", "Playback control failed; output resync pending");
    return reply(req, "200 OK", "Playback controls saved");
}
