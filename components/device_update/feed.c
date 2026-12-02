#include "device_update_feed.h"
#include "device_update.h"
#include "net_functions.h"

#include <string.h>
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_timer.h"

#define FEED_METADATA_MAX 768
#define FEED_IMAGE_MAX (1728U * 1024U)
#define FEED_DEADLINE_US (120LL * 1000000)

static bool valid_utf8(const unsigned char *text, size_t length) {
    for (size_t i = 0; i < length;) {
        unsigned char c = text[i++];
        if (c < 0x80) continue;
        unsigned count = c >= 0xc2 && c <= 0xdf ? 1 :
                         c >= 0xe0 && c <= 0xef ? 2 :
                         c >= 0xf0 && c <= 0xf4 ? 3 : 0;
        if (!count || i + count > length) return false;
        unsigned char first = text[i];
        if (first < 0x80 || first > 0xbf ||
            (c == 0xe0 && first < 0xa0) || (c == 0xed && first >= 0xa0) ||
            (c == 0xf0 && first < 0x90) || (c == 0xf4 && first >= 0x90)) return false;
        for (unsigned j = 0; j < count; ++j)
            if (text[i+j] < 0x80 || text[i+j] > 0xbf) return false;
        i += count;
    }
    return true;
}

/* URLs are bounded before entering esp_http_client. A literal userinfo or
 * fragment has no place in a configured unattended fetch. */
static size_t authority_end(const char *url) {
    if (!url || strncmp(url, "https://", 8)) return 0;
    size_t length = strnlen(url, 256);
    if (length < 10 || length > 255) return 0;
    size_t i = 8;
    for (; i < length && url[i] != '/' && url[i] != '?'; ++i) {
        unsigned char c = (unsigned char)url[i];
        if (c <= 32 || c >= 127 || c == '@' || c == '#' || c == '\\' || c == '"') return 0;
    }
    if (i == 8) return 0;
    for (size_t j = i; j < length; ++j) {
        unsigned char c = (unsigned char)url[j];
        if (c <= 32 || c == 127 || c == '#' || c == '\\' || c == '"') return 0;
    }
    return valid_utf8((const unsigned char *)url + i, length - i) ? i : 0;
}

bool device_update_feed_url_valid(const char *url) { return authority_end(url) != 0; }

static bool same_origin(const char *a, const char *b) {
    size_t ae = authority_end(a), be = authority_end(b);
    return ae && ae == be && memcmp(a, b, ae) == 0;
}

static bool cancelled(device_update_feed_cancel_t cancel, void *context) {
    return cancel && cancel(context);
}

static esp_http_client_handle_t open_feed(const char *url, int64_t *length) {
    esp_http_client_config_t config = {
        .url = url,
        .transport_type = HTTP_TRANSPORT_OVER_SSL,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .disable_auto_redirect = true,
        .skip_cert_common_name_check = false,
        .timeout_ms = 5000,
    };
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) return NULL;
    if (esp_http_client_open(client, 0) != ESP_OK) goto fail;
    *length = esp_http_client_fetch_headers(client);
    if (*length <= 0 || esp_http_client_get_status_code(client) != 200) goto fail;
    return client;
fail:
    esp_http_client_cleanup(client);
    return NULL;
}

static bool hex_hash(const char *text, uint8_t hash[32]) {
    if (!text || strlen(text) != 64) return false;
    for (unsigned i = 0; i < 32; ++i) {
        char a = text[i*2], b = text[i*2+1];
        int hi = a >= '0' && a <= '9' ? a-'0' : a >= 'a' && a <= 'f' ? a-'a'+10 : -1;
        int lo = b >= '0' && b <= '9' ? b-'0' : b >= 'a' && b <= 'f' ? b-'a'+10 : -1;
        if (hi < 0 || lo < 0) return false;
        hash[i] = (hi << 4) | lo;
    }
    return true;
}

static bool valid_version(const char *version) {
    if (!version || strlen(version) != 25 || version[0] != 's' ||
        version[11] != '-' || version[12] != 'g') return false;
    for (int i = 1; i <= 10; ++i) if (version[i] < '0' || version[i] > '9') return false;
    for (int i = 13; i < 25; ++i)
        if (!((version[i] >= '0' && version[i] <= '9') ||
              (version[i] >= 'a' && version[i] <= 'f'))) return false;
    return true;
}

static bool parse_metadata(const char *json, size_t length, const char *url,
                           device_update_feed_metadata_t *out) {
    const char *end = NULL;
    cJSON *root = cJSON_ParseWithLengthOpts(json, length + 1, &end, true);
    if (!root) return false;
    cJSON *version = cJSON_GetObjectItemCaseSensitive(root, "version");
    cJSON *project = cJSON_GetObjectItemCaseSensitive(root, "project");
    cJSON *size = cJSON_GetObjectItemCaseSensitive(root, "length");
    cJSON *sha = cJSON_GetObjectItemCaseSensitive(root, "sha256");
    cJSON *image = cJSON_GetObjectItemCaseSensitive(root, "url");
    unsigned fields = 0;
    for (cJSON *item = root->child; item; item = item->next) fields++;
    bool ok = cJSON_IsObject(root) && fields == 5 && cJSON_IsString(version) &&
        cJSON_IsString(project) && cJSON_IsNumber(size) && cJSON_IsString(sha) &&
        cJSON_IsString(image) &&
        (strcmp(project->valuestring, "s3pcm5102a-p1-wifi") == 0 ||
         strcmp(project->valuestring, "s3pcm5102a-p1-eth") == 0) &&
        strlen(image->valuestring) < sizeof(out->image_url) &&
        valid_version(version->valuestring) &&
        size->valuedouble >= 1 && size->valuedouble <= FEED_IMAGE_MAX &&
        (double)(size_t)size->valuedouble == size->valuedouble &&
        same_origin(url, image->valuestring) && hex_hash(sha->valuestring, out->sha256);
    if (ok) {
        strcpy(out->project, project->valuestring);
        strcpy(out->version, version->valuestring);
        strcpy(out->image_url, image->valuestring);
        out->length = (size_t)size->valuedouble;
        const esp_app_desc_t *running = esp_app_get_description();
        out->compatible = running &&
            strcmp(out->project, running->project_name) == 0 &&
            valid_version(running->version) &&
            strncmp(out->version + 1, running->version + 1, 10) > 0;
    }
    cJSON_Delete(root);
    return ok;
}

esp_err_t device_update_feed_check(const char *url, device_update_feed_metadata_t *out,
                                   device_update_feed_cancel_t cancel, void *context) {
    if (!out || !device_update_feed_url_valid(url)) return ESP_ERR_INVALID_ARG;
    memset(out, 0, sizeof(*out));
    if (cancelled(cancel, context)) return ESP_ERR_INVALID_STATE;
    esp_err_t err = net_time_ready(3000);
    if (err != ESP_OK) return err;
    int64_t length = 0;
    esp_http_client_handle_t client = open_feed(url, &length);
    if (!client) return ESP_FAIL;
    err = ESP_ERR_INVALID_SIZE;
    if (length <= FEED_METADATA_MAX) {
        char data[FEED_METADATA_MAX + 1];
        size_t used = 0;
        int64_t deadline = esp_timer_get_time() + 10000000LL;
        while (used < (size_t)length && !cancelled(cancel, context) &&
               esp_timer_get_time() < deadline) {
            int n = esp_http_client_read(client, data + used, (int)((size_t)length - used));
            if (n <= 0) break;
            used += n;
        }
        if (used == (size_t)length && !cancelled(cancel, context) &&
            esp_http_client_is_complete_data_received(client)) {
            data[used] = 0;
            err = parse_metadata(data, used, url, out) ? ESP_OK : ESP_ERR_INVALID_ARG;
        } else err = cancelled(cancel, context) ? ESP_ERR_INVALID_STATE : ESP_ERR_TIMEOUT;
    }
    esp_http_client_cleanup(client);
    return err;
}

static bool metadata_equal(const device_update_feed_metadata_t *a,
                           const device_update_feed_metadata_t *b) {
    return a->length == b->length && a->compatible && b->compatible &&
        strcmp(a->project, b->project) == 0 && strcmp(a->version, b->version) == 0 &&
        strcmp(a->image_url, b->image_url) == 0 && memcmp(a->sha256, b->sha256, 32) == 0;
}

esp_err_t device_update_feed_install(const char *url,
                                     const device_update_feed_metadata_t *expected,
                                     device_update_feed_cancel_t cancel,
                                     device_update_feed_progress_t progress,
                                     device_update_feed_commit_t commit, void *context,
                                     bool *committed) {
    if (!committed) return ESP_ERR_INVALID_ARG;
    *committed = false;
    if (!expected || !device_update_feed_url_valid(url)) return ESP_ERR_INVALID_ARG;
    device_update_feed_metadata_t actual;
    esp_err_t err = device_update_feed_check(url, &actual, cancel, context);
    if (err != ESP_OK) return err;
    if (!metadata_equal(expected, &actual)) return ESP_ERR_INVALID_STATE;
    int64_t length = 0;
    esp_http_client_handle_t client = open_feed(actual.image_url, &length);
    if (!client) return ESP_FAIL;
    if (length != (int64_t)actual.length) {
        esp_http_client_cleanup(client);
        return ESP_ERR_INVALID_SIZE;
    }
    device_update_txn_t txn = {0};
    device_update_request_t request = {
        .length = actual.length, .source = DEVICE_UPDATE_FEED,
        .expected_sha256 = actual.sha256,
        .expected_project = actual.project, .expected_version = actual.version,
    };
    err = device_update_begin(&request, &txn);
    if (err == ESP_OK) {
        uint8_t chunk[2048];
        size_t received = 0;
        int64_t deadline = esp_timer_get_time() + FEED_DEADLINE_US;
        while (received < actual.length) {
            if (cancelled(cancel, context)) { err = ESP_ERR_INVALID_STATE; break; }
            if (esp_timer_get_time() >= deadline) { err = ESP_ERR_TIMEOUT; break; }
            size_t wanted = actual.length - received;
            if (wanted > sizeof(chunk)) wanted = sizeof(chunk);
            int n = esp_http_client_read(client, (char *)chunk, wanted);
            if (n <= 0) { err = ESP_ERR_TIMEOUT; break; }
            err = device_update_write(&txn, chunk, n);
            if (err != ESP_OK) break;
            received += n;
            if (progress) progress(received, actual.length, context);
        }
        if (err == ESP_OK && !esp_http_client_is_complete_data_received(client))
            err = ESP_ERR_INVALID_SIZE;
        /* The owner may cancel after the final read. Reserve commit with the
         * HTTP handler's atomic gate before any boot-selection call. */
        if (err == ESP_OK && (!commit || !commit(context)))
            err = ESP_ERR_INVALID_STATE;
        if (err == ESP_OK) err = device_update_finish(&txn);
        *committed = txn.id && device_update_reboot_pending();
        if (err != ESP_OK && !*committed) device_update_abort(&txn);
    }
    esp_http_client_cleanup(client);
    return err;
}
