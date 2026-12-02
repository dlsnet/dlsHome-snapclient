#include "management_update.h"
#include "ui_http_server.h"

#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "device_update.h"
#include "device_update_feed.h"
#include "store.h"
#include "esp_app_desc.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#define UPDATE_MAX_BYTES (1728U * 1024U)
#define UPDATE_CHUNK_BYTES 2048U
#define UPDATE_DEADLINE_US (120LL * 1000000)
#define CONFIRM_DEADLINE_US (60LL * 1000000)

enum { UPDATE_IDLE, UPDATE_RECEIVING, UPDATE_VERIFYING, UPDATE_COMMITTED, UPDATE_FAILED,
       UPDATE_CHECKING, UPDATE_DOWNLOADING };
enum { JOB_UPLOAD, JOB_FEED_CHECK, JOB_FEED_INSTALL };
enum { FEED_IDLE, FEED_ACTIVE, FEED_CANCELLED, FEED_CHECK_COMPLETE, FEED_COMMITTING };

typedef struct {
    httpd_req_t *request;
    size_t unread_bytes;
    uint32_t generation;
    uint8_t confirmed_hash[32];
    bool has_confirmation;
    int kind;
    char feed_url[256];
} update_job_t;

static QueueHandle_t update_queue;
static TaskHandle_t update_task;
static update_job_t job;
static atomic_bool busy;
static atomic_int phase;
static atomic_int last_error;
static atomic_uint received_bytes, total_bytes;
static atomic_int feed_state;
static atomic_bool feed_checked;
static device_update_feed_metadata_t checked_metadata;
static char checked_url[256];
static uint32_t checked_generation;
/* The HTTPS server task is the sole writer and reader of this pending confirmation. */
static struct {
    uint8_t hash[32];
    uint32_t generation;
    int64_t deadline;
    bool valid;
} confirmation;

static esp_err_t plain(httpd_req_t *req, const char *status, const char *message) {
    httpd_resp_set_status(req, status);
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_hdr(req, "Connection", "close");
    httpd_resp_set_type(req, "text/plain; charset=utf-8");
    return httpd_resp_sendstr(req, message);
}

static int reject_recv(httpd_handle_t server, int fd, char *buffer, size_t length, int flags) {
    (void)server; (void)fd; (void)buffer; (void)length; (void)flags;
    return HTTPD_SOCK_ERR_INVALID;
}

static int zero_pending(httpd_handle_t server, int fd) {
    (void)server; (void)fd;
    return 0;
}

static void guard_partial_work(void *context) {
    httpd_req_t *async = context;
    int fd = httpd_req_to_sockfd(async);
    if (fd < 0 ||
        httpd_sess_set_recv_override(async->handle, fd, reject_recv) != ESP_OK ||
        httpd_sess_set_pending_override(async->handle, fd, zero_pending) != ESP_OK) {
        esp_restart();
        return;
    }
    /* The override makes a read return immediately after any parser buffer
     * bytes. Consume only the unread body; surplus bytes are a next frame. */
    char discard[128];
    size_t remaining = job.unread_bytes;
    while (remaining) {
        size_t wanted = remaining < sizeof(discard) ? remaining : sizeof(discard);
        int n = httpd_req_recv(async, discard, wanted);
        if (n <= 0) break;
        remaining -= n;
    }
    xTaskNotifyGive(update_task);
}

/* IDF closes the session when a URI handler returns ESP_FAIL. Its
 * httpd_req_new() path then skips httpd_req_delete() and its body purge. */
static esp_err_t reject_with_close(httpd_req_t *req, const char *status, const char *message) {
    plain(req, status, message);
    return ESP_FAIL;
}

/* The server task guards its session while it is still async-owned. The
 * poisoned receive function then makes a later read close that session. */
static bool complete_partial(httpd_req_t *async) {
    for (unsigned attempt = 0; attempt < 3; attempt++) {
        if (httpd_queue_work(async->handle, guard_partial_work, async) == ESP_OK) {
            if (ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(5000)) != 1) {
                esp_restart();
                return false;
            }
            if (httpd_req_async_handler_complete(async) != ESP_OK) {
                esp_restart();
                return false;
            }
            job.request = NULL;
            atomic_store(&busy, false);
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    esp_restart(); /* A control-mailbox failure cannot safely release the socket. */
    return false;
}

static bool header_is(httpd_req_t *req, const char *name, const char *expected) {
    char value[48];
    size_t n = httpd_req_get_hdr_value_len(req, name);
    return n == strlen(expected) && n < sizeof(value) &&
           httpd_req_get_hdr_value_str(req, name, value, sizeof(value)) == ESP_OK &&
           strcmp(value, expected) == 0;
}

static int hex_digit(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

static bool same_hash(const uint8_t a[32], const uint8_t b[32]) {
    uint8_t difference = 0;
    for (size_t i = 0; i < 32; i++) difference |= a[i] ^ b[i];
    return difference == 0;
}

static bool authorize_downgrade(const uint8_t actual_sha256[32], void *context) {
    const update_job_t *current = context;
    return current->has_confirmation &&
           management_auth_session_current(current->generation) &&
           same_hash(actual_sha256, current->confirmed_hash);
}

static bool feed_cancelled(void *context) {
    const update_job_t *current = context;
    return atomic_load(&feed_state) == FEED_CANCELLED ||
           !management_auth_session_current(current->generation);
}

static bool feed_commit(void *context) {
    const update_job_t *current = context;
    if (!management_auth_session_current(current->generation)) return false;
    int active = FEED_ACTIVE;
    return atomic_compare_exchange_strong(&feed_state, &active, FEED_COMMITTING);
}

static void feed_progress(size_t received, size_t total, void *context) {
    (void)context;
    atomic_store(&received_bytes, received);
    atomic_store(&total_bytes, total);
}

bool management_update_busy(void) {
    return atomic_load(&busy) || device_update_reboot_pending();
}

bool management_update_active(void) {
    int current = atomic_load(&phase);
    return current == UPDATE_RECEIVING || current == UPDATE_VERIFYING ||
           current == UPDATE_COMMITTED || current == UPDATE_DOWNLOADING ||
           device_update_reboot_pending();
}

esp_err_t management_update_status(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL))
        return plain(req, "401 Unauthorized", "Sign in required");
    const esp_app_desc_t *app = esp_app_get_description();
    if (!app) return plain(req, "503 Service Unavailable", "Image identity unavailable");
    char body[512];
    int n = snprintf(body, sizeof(body),
        "{\"project\":\"%.31s\",\"version\":\"%.31s\",\"transport\":\"%s\","
        "\"phase\":%d,\"received\":%u,\"total\":%u,\"error\":%d,\"rollback\":%d,"
        "\"feedChecked\":%s,\"feedCompatible\":%s,\"feedProject\":\"%.31s\","
        "\"feedVersion\":\"%.31s\",\"feedLength\":%u}",
        app->project_name, app->version,
        strncmp(app->project_name, "s3pcm5102a-p1-eth", sizeof(app->project_name)) == 0
            ? "ethernet" : "wifi",
        atomic_load(&phase), atomic_load(&received_bytes), atomic_load(&total_bytes),
        atomic_load(&last_error), device_update_health_last_result(),
        atomic_load(&feed_checked) ? "true" : "false",
        atomic_load(&feed_checked) && checked_metadata.compatible ? "true" : "false",
        atomic_load(&feed_checked) ? checked_metadata.project : "",
        atomic_load(&feed_checked) ? checked_metadata.version : "",
        atomic_load(&feed_checked) ? (unsigned)checked_metadata.length : 0);
    if (n < 0 || (size_t)n >= sizeof(body)) return ESP_FAIL;
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, body, n);
}

esp_err_t management_update_confirm(httpd_req_t *req) {
    uint32_t generation;
    if (!management_auth_session_snapshot(req, &generation))
        return reject_with_close(req, "401 Unauthorized", "Sign in required");
    if (!management_auth_check(req))
        return reject_with_close(req, "403 Forbidden", "Origin or CSRF rejected");
    if (management_update_busy()) return reject_with_close(req, "409 Conflict", "Update busy");
    confirmation.valid = false;
    if (req->content_len != 64 || !header_is(req, "Content-Type", "text/plain"))
        return reject_with_close(req, "400 Bad Request", "Expected SHA-256 hex");
    char hex[64];
    size_t used = 0;
    int64_t deadline = esp_timer_get_time() + 5LL * 1000000;
    while (used < sizeof(hex)) {
        if (esp_timer_get_time() >= deadline)
            return reject_with_close(req, "408 Request Timeout", "Confirmation timed out");
        int n = httpd_req_recv(req, hex + used, sizeof(hex) - used);
        if (n <= 0) return reject_with_close(req, "408 Request Timeout", "Confirmation interrupted");
        used += n;
    }
    uint8_t hash[32];
    for (size_t i = 0; i < 32; i++) {
        int high = hex_digit(hex[2*i]), low = hex_digit(hex[2*i+1]);
        if (high < 0 || low < 0) return plain(req, "400 Bad Request", "Invalid SHA-256 hex");
        hash[i] = (high << 4) | low;
    }
    memcpy(confirmation.hash, hash, sizeof(hash));
    confirmation.generation = generation;
    confirmation.deadline = esp_timer_get_time() + CONFIRM_DEADLINE_US;
    confirmation.valid = true;
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, "{\"confirmed\":true}");
}

static void process_job(void) {
    httpd_req_t *req = job.request;
    size_t remaining = req->content_len;
    device_update_txn_t txn = {0};
    device_update_request_t request = {
        .length = req->content_len, .source = DEVICE_UPDATE_UPLOAD,
        .downgrade_authorize = authorize_downgrade, .downgrade_context = &job,
    };
    esp_err_t err = device_update_begin(&request, &txn);
    bool body_complete = false;
    const char *status = "422 Unprocessable Content", *message = "Image rejected";
    if (err == ESP_ERR_INVALID_STATE) {
        status = "409 Conflict";
        message = "Update busy";
    }
    if (err == ESP_OK) {
        uint8_t chunk[UPDATE_CHUNK_BYTES];
        int64_t deadline = esp_timer_get_time() + UPDATE_DEADLINE_US;
        while (remaining) {
            if (esp_timer_get_time() >= deadline) {
                err = ESP_ERR_TIMEOUT;
                break;
            }
            size_t wanted = remaining < sizeof(chunk) ? remaining : sizeof(chunk);
            int n = httpd_req_recv(req, (char *)chunk, wanted);
            if (n <= 0) {
                err = n == HTTPD_SOCK_ERR_TIMEOUT ? ESP_ERR_TIMEOUT : ESP_ERR_INVALID_SIZE;
                break;
            }
            if ((size_t)n > wanted) {
                err = ESP_ERR_INVALID_SIZE;
                break;
            }
            remaining -= n;
            err = device_update_write(&txn, chunk, n);
            if (err != ESP_OK) break;
            atomic_fetch_add(&received_bytes, n);
        }
        if (err == ESP_OK) {
            body_complete = true;
            atomic_store(&phase, UPDATE_VERIFYING);
            err = device_update_finish(&txn);
        }
    }
    bool committed = txn.id && device_update_reboot_pending();
    if (!committed && txn.id) device_update_abort(&txn);
    atomic_store(&last_error, err);
    if (committed) {
        atomic_store(&phase, UPDATE_COMMITTED);
        plain(req, "200 OK", "Image accepted; rebooting");
    } else {
        if (err == ESP_ERR_TIMEOUT) {
            status = "408 Request Timeout";
            message = "Upload timed out";
        } else if (err == ESP_ERR_INVALID_SIZE) {
            status = "400 Bad Request";
            message = "Upload length mismatch";
        }
        atomic_store(&phase, UPDATE_FAILED);
        plain(req, status, message);
    }
    if (!body_complete) {
        job.unread_bytes = remaining;
        if (!complete_partial(req)) return;
    } else {
        httpd_req_async_handler_complete(req);
        job.request = NULL;
    }
    if (committed) {
        vTaskDelay(pdMS_TO_TICKS(500));
        esp_restart();
    } else if (body_complete) {
        atomic_store(&busy, false);
    }
}

static void process_feed_job(void) {
    esp_err_t err;
    bool committed = false;
    if (job.kind == JOB_FEED_CHECK) {
        device_update_feed_metadata_t metadata;
        err = device_update_feed_check(job.feed_url, &metadata, feed_cancelled, &job);
        if (err == ESP_OK) {
            int active = FEED_ACTIVE;
            /* An accepted cancellation must win before the result becomes
             * visible. After this claim, cancel returns 409. */
            if (feed_cancelled(&job) ||
                !atomic_compare_exchange_strong(&feed_state, &active, FEED_CHECK_COMPLETE)) {
                err = ESP_ERR_INVALID_STATE;
            } else {
                checked_metadata = metadata;
                strcpy(checked_url, job.feed_url);
                checked_generation = job.generation;
                atomic_store(&feed_checked, true);
            }
        }
    } else {
        atomic_store(&phase, UPDATE_DOWNLOADING);
        err = device_update_feed_install(job.feed_url, &checked_metadata,
                                         feed_cancelled, feed_progress, feed_commit,
                                         &job, &committed);
    }
    atomic_store(&last_error, err);
    atomic_store(&phase, committed ? UPDATE_COMMITTED : err == ESP_OK ? UPDATE_IDLE : UPDATE_FAILED);
    if (committed) {
        vTaskDelay(pdMS_TO_TICKS(500));
        esp_restart();
    } else {
        atomic_store(&feed_state, FEED_IDLE);
        atomic_store(&busy, false);
    }
}

static void update_worker(void *unused) {
    (void)unused;
    httpd_req_t *request;
    for (;;) {
        if (xQueueReceive(update_queue, &request, portMAX_DELAY) == pdTRUE) {
            if (job.kind == JOB_UPLOAD) process_job();
            else process_feed_job();
        }
    }
}

esp_err_t management_update_upload(httpd_req_t *req) {
    uint32_t generation;
    if (!management_auth_session_snapshot(req, &generation))
        return reject_with_close(req, "401 Unauthorized", "Sign in required");
    if (!management_auth_check(req))
        return reject_with_close(req, "403 Forbidden", "Origin or CSRF rejected");
    if (!header_is(req, "Content-Type", "application/octet-stream"))
        return reject_with_close(req, "400 Bad Request", "Expected raw app image");
    if (req->content_len <= 0) return reject_with_close(req, "400 Bad Request", "Empty image");
    if ((size_t)req->content_len > UPDATE_MAX_BYTES)
        return reject_with_close(req, "413 Content Too Large", "Image exceeds app slot");
    bool idle = false;
    if (!atomic_compare_exchange_strong(&busy, &idle, true))
        return reject_with_close(req, "409 Conflict", "Update busy");
    if (device_update_reboot_pending()) {
        atomic_store(&busy, false);
        return reject_with_close(req, "409 Conflict", "Reboot pending");
    }
    if (!update_queue) {
        atomic_store(&busy, false);
        return reject_with_close(req, "503 Service Unavailable", "Update worker unavailable");
    }
    httpd_req_t *async = NULL;
    esp_err_t err = httpd_req_async_handler_begin(req, &async);
    if (err != ESP_OK) {
        atomic_store(&busy, false);
        return reject_with_close(req, "503 Service Unavailable", "Update worker unavailable");
    }
    job.request = async;
    job.kind = JOB_UPLOAD;
    job.generation = generation;
    job.has_confirmation = confirmation.valid && confirmation.generation == generation &&
                           esp_timer_get_time() < confirmation.deadline;
    if (job.has_confirmation) memcpy(job.confirmed_hash, confirmation.hash, 32);
    confirmation.valid = false;
    atomic_store(&phase, UPDATE_RECEIVING);
    atomic_store(&last_error, ESP_OK);
    atomic_store(&received_bytes, 0);
    atomic_store(&total_bytes, req->content_len);
    if (xQueueSend(update_queue, &async, 0) != pdTRUE) {
        plain(async, "503 Service Unavailable", "Update worker unavailable");
        atomic_store(&phase, UPDATE_FAILED);
        atomic_store(&last_error, ESP_ERR_NO_MEM);
        /* The queue was created empty and busy admits one job. An unexpected
         * send failure cannot release a partly owned async socket safely. */
        esp_restart();
        return ESP_FAIL;
    }
    return ESP_OK;
}

esp_err_t management_update_feed_get(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL))
        return plain(req, "401 Unauthorized", "Sign in required");
    char url[256], body[280];
    esp_err_t err = device_store_feed_load(url);
    if (err != ESP_OK || (url[0] && !device_update_feed_url_valid(url)))
        return plain(req, "503 Service Unavailable", "Feed configuration unavailable");
    int n = snprintf(body, sizeof(body), "{\"url\":\"%s\"}", url);
    if (n < 0 || (size_t)n >= sizeof(body)) return ESP_FAIL;
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, body, n);
}

esp_err_t management_update_feed_put(httpd_req_t *req) {
    if (!management_auth_check(req))
        return reject_with_close(req, "403 Forbidden", "Origin or CSRF rejected");
    if (management_update_busy()) return reject_with_close(req, "409 Conflict", "Update busy");
    if (req->content_len > 255 ||
        !header_is(req, "Content-Type", "text/plain"))
        return reject_with_close(req, "400 Bad Request", "Expected bounded HTTPS URL");
    char url[256];
    size_t used = 0;
    int64_t deadline = esp_timer_get_time() + 5000000LL;
    while (used < (size_t)req->content_len) {
        if (esp_timer_get_time() >= deadline)
            return reject_with_close(req, "408 Request Timeout", "Feed URL timed out");
        int n = httpd_req_recv(req, url + used, req->content_len - used);
        if (n <= 0) return reject_with_close(req, "408 Request Timeout", "Feed URL interrupted");
        used += n;
    }
    url[used] = 0;
    if (strlen(url) != used || (used && !device_update_feed_url_valid(url)))
        return plain(req, "400 Bad Request", "Invalid HTTPS URL");
    esp_err_t err = device_store_feed_save(url);
    if (err != ESP_OK) return plain(req, "503 Service Unavailable", "Feed save failed");
    atomic_store(&feed_checked, false);
    return plain(req, "200 OK", "Feed URL saved");
}

static esp_err_t queue_feed(httpd_req_t *req, int kind) {
    uint32_t generation;
    if (!management_auth_session_snapshot(req, &generation))
        return reject_with_close(req, "401 Unauthorized", "Sign in required");
    if (!management_auth_check(req))
        return reject_with_close(req, "403 Forbidden", "Origin or CSRF rejected");
    if (req->content_len != 0) return reject_with_close(req, "400 Bad Request", "No body expected");
    bool idle = false;
    if (!atomic_compare_exchange_strong(&busy, &idle, true))
        return reject_with_close(req, "409 Conflict", "Update busy");
    if (device_update_reboot_pending() || !update_queue) {
        atomic_store(&busy, false);
        return reject_with_close(req, "409 Conflict", "Update unavailable");
    }
    char url[256];
    esp_err_t err = device_store_feed_load(url);
    if (err != ESP_OK || !device_update_feed_url_valid(url)) {
        atomic_store(&busy, false);
        return reject_with_close(req, "400 Bad Request", "Configure feed URL first");
    }
    if (kind == JOB_FEED_INSTALL &&
        (!atomic_load(&feed_checked) || checked_generation != generation ||
         strcmp(checked_url, url) != 0 || !checked_metadata.compatible)) {
        atomic_store(&busy, false);
        return reject_with_close(req, "409 Conflict", "Check a compatible feed first");
    }
    if (kind == JOB_FEED_CHECK) atomic_store(&feed_checked, false);
    strcpy(job.feed_url, url);
    job.generation = generation;
    job.kind = kind;
    atomic_store(&feed_state, FEED_ACTIVE);
    atomic_store(&received_bytes, 0);
    atomic_store(&total_bytes, 0);
    atomic_store(&last_error, ESP_OK);
    atomic_store(&phase, kind == JOB_FEED_CHECK ? UPDATE_CHECKING : UPDATE_DOWNLOADING);
    httpd_req_t *none = NULL;
    if (xQueueSend(update_queue, &none, 0) != pdTRUE) {
        atomic_store(&feed_state, FEED_IDLE);
        atomic_store(&busy, false);
        return reject_with_close(req, "503 Service Unavailable", "Update worker unavailable");
    }
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_status(req, "202 Accepted");
    return httpd_resp_sendstr(req, "{\"accepted\":true}");
}

esp_err_t management_update_feed_check(httpd_req_t *req) { return queue_feed(req, JOB_FEED_CHECK); }
esp_err_t management_update_feed_install(httpd_req_t *req) { return queue_feed(req, JOB_FEED_INSTALL); }

esp_err_t management_update_feed_cancel(httpd_req_t *req) {
    if (!management_auth_check(req))
        return reject_with_close(req, "403 Forbidden", "Origin or CSRF rejected");
    if (req->content_len != 0) return reject_with_close(req, "400 Bad Request", "No body expected");
    if (!atomic_load(&busy) || job.kind == JOB_UPLOAD)
        return plain(req, "409 Conflict", "No feed job running");
    int active = FEED_ACTIVE;
    if (!atomic_compare_exchange_strong(&feed_state, &active, FEED_CANCELLED))
        return plain(req, "409 Conflict", "Feed commit already started");
    return plain(req, "202 Accepted", "Cancellation requested");
}

esp_err_t management_update_start(void) {
    if (update_queue) return ESP_OK;
    update_queue = xQueueCreate(1, sizeof(httpd_req_t *));
    if (!update_queue) return ESP_ERR_NO_MEM;
    if (xTaskCreatePinnedToCore(update_worker, "update", 12288, NULL, 3, &update_task, 1) != pdPASS) {
        vQueueDelete(update_queue);
        update_queue = NULL;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}
