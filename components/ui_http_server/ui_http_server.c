#include "ui_http_server.h"
#include "management_update.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include "esp_https_server.h"
#include "mbedtls/platform_util.h"

extern const unsigned char index_html_start[] asm("_binary_index_html_start");
extern const unsigned char index_html_end[] asm("_binary_index_html_end");

static atomic_int audio_fault;

void management_set_audio_fault(management_audio_fault_t fault) {
    atomic_store(&audio_fault, fault);
}

management_audio_fault_t management_get_audio_fault(void) {
    return atomic_load(&audio_fault);
}

static esp_err_t root_get_handler(httpd_req_t *req) {
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    const char *start = (const char *)index_html_start;
    size_t length = index_html_end - index_html_start;
    const char *mark = strstr(start, "__CSRF__");
    if (!mark || (size_t)(mark - start) >= length) return ESP_FAIL;
    if (httpd_resp_send_chunk(req, start, mark - start) != ESP_OK ||
        httpd_resp_send_chunk(req, management_auth_bootstrap(), 64) != ESP_OK)
        return ESP_FAIL;
    return httpd_resp_send_chunk(req, mark + 8, length - (mark + 8 - start)) == ESP_OK
           ? httpd_resp_send_chunk(req, NULL, 0) : ESP_FAIL;
}

static esp_err_t login_post_handler(httpd_req_t *req) {
    if (!management_auth_bootstrap_check(req))
        return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Forbidden");
    if (req->content_len < 12 || req->content_len > 64)
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid request");
    uint8_t password[64];
    int received = 0;
    while (received < req->content_len) {
        int n = httpd_req_recv(req, (char *)password + received, req->content_len - received);
        if (n <= 0) {
            mbedtls_platform_zeroize(password, sizeof(password));
            return httpd_resp_send_err(req, HTTPD_408_REQ_TIMEOUT, "Request timeout");
        }
        received += n;
    }
    char cookie[65], csrf[65];
    int result = management_auth_login(password, received, cookie, csrf);
    mbedtls_platform_zeroize(password, sizeof(password));
    if (result == 2) {
        httpd_resp_set_status(req, "429 Too Many Requests");
        httpd_resp_set_hdr(req, "Retry-After", "60");
        return httpd_resp_sendstr(req, "Sign in failed");
    }
    if (result) return httpd_resp_send_err(req, HTTPD_401_UNAUTHORIZED, "Sign in failed");
    char set_cookie[128], body[80];
    snprintf(set_cookie, sizeof(set_cookie), "sid=%s; Max-Age=900; Path=/; Secure; HttpOnly; SameSite=Strict", cookie);
    snprintf(body, sizeof(body), "{\"csrf\":\"%s\"}", csrf);
    httpd_resp_set_hdr(req, "Set-Cookie", set_cookie);
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, body);
}

static esp_err_t logout_post_handler(httpd_req_t *req) {
    if (req->content_len != 0)
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid request");
    if (!management_auth_check(req))
        return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Forbidden");
    management_auth_logout();
    httpd_resp_set_hdr(req, "Set-Cookie", "sid=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, NULL, 0);
}

esp_err_t management_start(void) {
    const uint8_t *cert, *key;
    size_t cert_len, key_len;
    esp_err_t err = management_identity_load(&cert, &cert_len, &key, &key_len);
    if (err != ESP_OK) return err;
    err = management_auth_init();
    if (err != ESP_OK) return err;
    err = management_update_start();
    if (err != ESP_OK) return err;

    httpd_ssl_config_t config = HTTPD_SSL_CONFIG_DEFAULT();
    config.servercert = cert;
    config.servercert_len = cert_len;
    config.prvtkey_pem = key;
    config.prvtkey_len = key_len;
    config.httpd.max_open_sockets = 3;
    config.httpd.lru_purge_enable = true;
    config.httpd.max_uri_handlers = 17;
    config.httpd.recv_wait_timeout = 5;
    config.httpd.send_wait_timeout = 5;
    httpd_handle_t server = NULL;
    err = httpd_ssl_start(&server, &config);
    if (err != ESP_OK) return err;
    const httpd_uri_t root = {
        .uri = "/", .method = HTTP_GET, .handler = root_get_handler,
    };
    err = httpd_register_uri_handler(server, &root);
    const httpd_uri_t login = {
        .uri = "/api/login", .method = HTTP_POST, .handler = login_post_handler,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &login);
    const httpd_uri_t logout = {
        .uri = "/api/logout", .method = HTTP_POST, .handler = logout_post_handler,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &logout);
    const httpd_uri_t status = {
        .uri = "/api/status", .method = HTTP_GET, .handler = management_update_status,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &status);
    const httpd_uri_t playback_get = {
        .uri = "/api/playback", .method = HTTP_GET, .handler = management_playback_get,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &playback_get);
    const httpd_uri_t diagnostics = {
        .uri = "/api/diagnostics", .method = HTTP_GET, .handler = management_diagnostics_get,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &diagnostics);
    const httpd_uri_t playback_put = {
        .uri = "/api/playback", .method = HTTP_PUT, .handler = management_playback_put,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &playback_put);
    const httpd_uri_t rgb_get = {
        .uri = "/api/rgb", .method = HTTP_GET, .handler = management_rgb_get,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &rgb_get);
    const httpd_uri_t rgb_put = {
        .uri = "/api/rgb", .method = HTTP_PUT, .handler = management_rgb_put,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &rgb_put);
    const httpd_uri_t rgb_identify = {
        .uri = "/api/rgb/identify", .method = HTTP_POST, .handler = management_rgb_identify,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &rgb_identify);
    const httpd_uri_t confirm = {
        .uri = "/api/update/confirm", .method = HTTP_POST, .handler = management_update_confirm,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &confirm);
    const httpd_uri_t upload = {
        .uri = "/api/update/upload", .method = HTTP_POST, .handler = management_update_upload,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &upload);
    const httpd_uri_t feed_get = {
        .uri = "/api/update/feed", .method = HTTP_GET, .handler = management_update_feed_get,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &feed_get);
    const httpd_uri_t feed_put = {
        .uri = "/api/update/feed", .method = HTTP_PUT, .handler = management_update_feed_put,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &feed_put);
    const httpd_uri_t feed_check = {
        .uri = "/api/update/check", .method = HTTP_POST, .handler = management_update_feed_check,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &feed_check);
    const httpd_uri_t feed_install = {
        .uri = "/api/update/install", .method = HTTP_POST, .handler = management_update_feed_install,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &feed_install);
    const httpd_uri_t feed_cancel = {
        .uri = "/api/update/cancel", .method = HTTP_POST, .handler = management_update_feed_cancel,
    };
    if (err == ESP_OK) err = httpd_register_uri_handler(server, &feed_cancel);
    if (err != ESP_OK) httpd_ssl_stop(server);
    return err;
}
