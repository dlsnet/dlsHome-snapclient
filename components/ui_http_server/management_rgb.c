#include "ui_http_server.h"
#include "led_manager.h"
#include "store.h"

#include <stdio.h>

static esp_err_t reply(httpd_req_t *req, const char *status, const char *message) {
    httpd_resp_set_status(req, status);
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "text/plain; charset=utf-8");
    return httpd_resp_sendstr(req, message);
}

esp_err_t management_rgb_get(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL))
        return reply(req, "401 Unauthorized", "Sign in required");
    bool off;
    uint8_t brightness;
    led_manager_rgb_get_settings(&off, &brightness);
    char body[48];
    int length = snprintf(body, sizeof(body), "{\"off\":%s,\"brightness\":%u}",
                          off ? "true" : "false", (unsigned)brightness);
    if (length < 0 || (size_t)length >= sizeof(body)) return ESP_FAIL;
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, body, length);
}

esp_err_t management_rgb_put(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL)) {
        reply(req, "401 Unauthorized", "Sign in required");
        return ESP_FAIL;
    }
    if (!management_auth_check(req)) {
        reply(req, "403 Forbidden", "Origin or CSRF rejected");
        return ESP_FAIL;
    }
    if (req->content_len < 3 || req->content_len > 5) {
        reply(req, "400 Bad Request", "Expected off,brightness");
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
    unsigned off, brightness;
    int consumed = 0;
    if (sscanf(body, "%u,%u%n", &off, &brightness, &consumed) != 2 ||
        consumed != used || off > 1 || brightness > 100)
        return reply(req, "400 Bad Request", "Invalid RGB settings");
    esp_err_t err = device_store_rgb_save(off, brightness);
    if (err != ESP_OK) return reply(req, "500 Internal Server Error", "RGB settings not saved");
    led_manager_rgb_settings(off, brightness);
    return reply(req, "200 OK", "RGB settings saved");
}

esp_err_t management_rgb_identify(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL)) {
        reply(req, "401 Unauthorized", "Sign in required");
        return ESP_FAIL;
    }
    if (!management_auth_check(req)) {
        reply(req, "403 Forbidden", "Origin or CSRF rejected");
        return ESP_FAIL;
    }
    if (req->content_len) {
        reply(req, "400 Bad Request", "Unexpected body");
        return ESP_FAIL;
    }
    led_manager_rgb_identify();
    return reply(req, "200 OK", "Identify started for 10 seconds");
}
