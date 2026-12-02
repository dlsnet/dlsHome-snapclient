#include "ui_http_server.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include "esp_random.h"
#include "esp_timer.h"
#include "psa/crypto.h"
#include "mbedtls/platform_util.h"
#include "store.h"

#define SESSION_US (15LL * 60 * 1000000)
#define WINDOW_US (10LL * 60 * 1000000)
#define RETRY_US (60LL * 1000000)

static uint8_t verifier_record[48];
static atomic_bool enrolled;
static char bootstrap[65], session[65], csrf[65];
static atomic_int_fast64_t session_deadline;
static atomic_uint session_generation;
static int64_t failure_window, retry_deadline;
static unsigned failures;

static void hex32(const uint8_t bytes[32], char out[65]) {
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < 32; i++) {
        out[2*i] = digits[bytes[i] >> 4];
        out[2*i+1] = digits[bytes[i] & 15];
    }
    out[64] = 0;
}

static void random_hex(char out[65]) {
    uint8_t bytes[32];
    esp_fill_random(bytes, sizeof(bytes));
    hex32(bytes, out);
    mbedtls_platform_zeroize(bytes, sizeof(bytes));
}

static bool equal_secret(const void *a, const void *b, size_t length) {
    uint8_t expected_hash[32];
    size_t hash_length = 0;
    if (psa_crypto_init() != PSA_SUCCESS ||
        psa_hash_compute(PSA_ALG_SHA_256, b, length, expected_hash,
                         sizeof(expected_hash), &hash_length) != PSA_SUCCESS ||
        hash_length != sizeof(expected_hash)) return false;
    bool equal = psa_hash_compare(PSA_ALG_SHA_256, a, length,
                                  expected_hash, hash_length) == PSA_SUCCESS;
    mbedtls_platform_zeroize(expected_hash, sizeof(expected_hash));
    return equal;
}

static bool password_valid(const uint8_t *s, size_t n) {
    if (!s || n < 12 || n > 64) return false;
    for (size_t i = 0; i < n;) {
        uint8_t c = s[i++];
        if (c == 0 || c < 0x20 || c == 0x7f) return false;
        if (c < 0x80) continue;
        unsigned more = c >= 0xf0 && c <= 0xf4 ? 3 :
                        c >= 0xe0 && c <= 0xef ? 2 :
                        c >= 0xc2 && c <= 0xdf ? 1 : 0;
        if (!more || i + more > n) return false;
        uint8_t first = s[i];
        if ((c == 0xe0 && first < 0xa0) || (c == 0xed && first >= 0xa0) ||
            (c == 0xf0 && first < 0x90) || (c == 0xf4 && first >= 0x90)) return false;
        while (more--) if ((s[i++] & 0xc0) != 0x80) return false;
    }
    return true;
}

static bool derive(const uint8_t *password, size_t length,
                   const uint8_t salt[16], uint8_t out[32]) {
    psa_key_derivation_operation_t operation = PSA_KEY_DERIVATION_OPERATION_INIT;
    psa_status_t status = psa_crypto_init();
    if (status == PSA_SUCCESS)
        status = psa_key_derivation_setup(&operation, PSA_ALG_PBKDF2_HMAC(PSA_ALG_SHA_256));
    if (status == PSA_SUCCESS)
        status = psa_key_derivation_input_integer(&operation, PSA_KEY_DERIVATION_INPUT_COST, 100000);
    if (status == PSA_SUCCESS)
        status = psa_key_derivation_input_bytes(&operation, PSA_KEY_DERIVATION_INPUT_SALT, salt, 16);
    if (status == PSA_SUCCESS)
        status = psa_key_derivation_input_bytes(&operation, PSA_KEY_DERIVATION_INPUT_PASSWORD,
                                                 password, length);
    if (status == PSA_SUCCESS)
        status = psa_key_derivation_output_bytes(&operation, out, 32);
    psa_key_derivation_abort(&operation);
    return status == PSA_SUCCESS;
}

esp_err_t management_auth_init(void) {
    if (!management_entropy_ready()) return ESP_ERR_INVALID_STATE;
    bool present = false;
    esp_err_t err = device_store_admin_load(verifier_record, &present);
    if (err != ESP_OK) return err;
    atomic_store(&enrolled, present);
    atomic_store(&session_deadline, 0);
    atomic_fetch_add(&session_generation, 1);
    memset(session, 0, sizeof(session));
    memset(csrf, 0, sizeof(csrf));
    random_hex(bootstrap);
    return ESP_OK;
}

bool management_auth_enrolled(void) { return atomic_load(&enrolled); }

esp_err_t management_auth_enroll(const uint8_t *password, size_t length) {
    if (!management_entropy_ready() || !password_valid(password, length) ||
        management_auth_enrolled()) return ESP_ERR_INVALID_STATE;
    uint8_t record[48];
    esp_fill_random(record, 16);
    if (!derive(password, length, record, record + 16)) {
        mbedtls_platform_zeroize(record, sizeof(record));
        return ESP_FAIL;
    }
    esp_err_t err = device_store_admin_save(record);
    if (err == ESP_OK) {
        memcpy(verifier_record, record, sizeof(record));
        atomic_store(&enrolled, true);
    }
    mbedtls_platform_zeroize(record, sizeof(record));
    return err;
}

const char *management_auth_bootstrap(void) { return bootstrap; }

static bool header(httpd_req_t *req, const char *name, char *out, size_t size) {
    size_t n = httpd_req_get_hdr_value_len(req, name);
    return n > 0 && n < size &&
           httpd_req_get_hdr_value_str(req, name, out, size) == ESP_OK;
}

bool management_auth_origin(httpd_req_t *req) {
    char host[96], origin[104], expected[104];
    if (!header(req, "Host", host, sizeof(host)) ||
        !header(req, "Origin", origin, sizeof(origin))) return false;
    int n = snprintf(expected, sizeof(expected), "https://%s", host);
    return n > 0 && (size_t)n < sizeof(expected) && strcmp(origin, expected) == 0;
}

bool management_auth_bootstrap_check(httpd_req_t *req) {
    char provided[66];
    if (!management_auth_origin(req) || !header(req, "X-CSRF-Token", provided, sizeof(provided)))
        return false;
    return strlen(provided) == 64 && equal_secret(provided, bootstrap, 64);
}

int management_auth_login(const uint8_t *password, size_t length,
                          char cookie[65], char token[65]) {
    int64_t now = esp_timer_get_time();
    if (now < retry_deadline) return 2;
    if (!failure_window || now - failure_window > WINDOW_US) {
        failure_window = now;
        failures = 0;
    }
    uint8_t computed[32] = {0};
    bool valid = management_auth_enrolled() && password_valid(password, length) &&
                 derive(password, length, verifier_record, computed);
    bool match = equal_secret(computed, verifier_record + 16, 32);
    mbedtls_platform_zeroize(computed, sizeof(computed));
    if (!valid || !match) {
        if (++failures >= 5) retry_deadline = now + RETRY_US;
        return 1;
    }
    failures = 0;
    failure_window = retry_deadline = 0;
    random_hex(session);
    random_hex(csrf);
    random_hex(bootstrap);
    atomic_store(&session_deadline, now + SESSION_US);
    atomic_fetch_add(&session_generation, 1);
    memcpy(cookie, session, 65);
    memcpy(token, csrf, 65);
    return 0;
}

bool management_auth_session_snapshot(httpd_req_t *req, uint32_t *generation) {
    char cookies[200], candidate[65] = {0};
    int64_t deadline = atomic_load(&session_deadline);
    if (!management_auth_enrolled() || !deadline ||
        esp_timer_get_time() >= deadline ||
        !header(req, "Cookie", cookies, sizeof(cookies))) return false;
    bool found = false;
    for (char *p = cookies; *p;) {
        while (*p == ' ' || *p == ';') p++;
        char *end = strchr(p, ';');
        size_t n = end ? (size_t)(end - p) : strlen(p);
        if (n >= 4 && memcmp(p, "sid=", 4) == 0) {
            if (found || n != 68) return false;
            memcpy(candidate, p + 4, 64);
            found = true;
        }
        if (!end) break;
        p = end + 1;
    }
    if (!found || !equal_secret(candidate, session, 64)) return false;
    if (generation) *generation = atomic_load(&session_generation);
    return true;
}

bool management_auth_session_current(uint32_t generation) {
    int64_t deadline = atomic_load(&session_deadline);
    return generation && generation == atomic_load(&session_generation) &&
           management_auth_enrolled() && deadline && esp_timer_get_time() < deadline;
}

bool management_auth_check(httpd_req_t *req) {
    char provided[66];
    if (!management_auth_session_snapshot(req, NULL) || !management_auth_origin(req)) return false;
    if (!header(req, "X-CSRF-Token", provided, sizeof(provided)) ||
        strlen(provided) != 64 || !equal_secret(provided, csrf, 64)) return false;
    return true;
}

void management_auth_logout(void) {
    atomic_fetch_add(&session_generation, 1);
    memset(session, 0, sizeof(session));
    memset(csrf, 0, sizeof(csrf));
    atomic_store(&session_deadline, 0);
}
