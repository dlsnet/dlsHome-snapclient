#!/usr/bin/env python3
"""Run production authentication logic against deterministic host boundaries."""
from pathlib import Path
import hashlib
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/ui_http_server/management_auth.c").read_text()
body = "#define SESSION_US" + source.split("#define SESSION_US", 1)[1]
assert source.count("equal_secret(") >= 5
assert "PSA_KEY_DERIVATION_INPUT_COST, 100000" in source
assert "esp_fill_random(record, 16)" in source
assert "esp_fill_random(bytes, sizeof(bytes))" in source
assert "ESP_LOG" not in source and "printf(password" not in source
server = (root / "components/ui_http_server/ui_http_server.c").read_text()
login = server.split("static esp_err_t login_post_handler", 1)[1].split("static esp_err_t logout_post_handler", 1)[0]
logout = server.split("static esp_err_t logout_post_handler", 1)[1].split("esp_err_t management_start", 1)[0]
assert login.index("management_auth_bootstrap_check(req)") < login.index("httpd_req_recv")
assert "req->content_len > 64" in login and "mbedtls_platform_zeroize(password, sizeof(password))" in login
assert "management_auth_check(req)" in logout and "req->content_len != 0" in logout
assert "Secure; HttpOnly; SameSite=Strict" in server
assert "config.httpd.recv_wait_timeout = 5" in server
assert "config.httpd.send_wait_timeout = 5" in server
assert "httpd_start(" not in server
assert 'uri = "/api/status"' in server

harness = r'''
#include <assert.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define ESP_ERR_INVALID_STATE 2
#define PSA_SUCCESS 0
#define PSA_ALG_SHA_256 7
#define PSA_ALG_PBKDF2_HMAC(x) (x)
#define PSA_KEY_DERIVATION_INPUT_COST 1
#define PSA_KEY_DERIVATION_INPUT_SALT 2
#define PSA_KEY_DERIVATION_INPUT_PASSWORD 3
#define PSA_KEY_DERIVATION_OPERATION_INIT {0}
typedef int esp_err_t;
typedef int psa_status_t;
typedef struct { uint8_t salt[16], pass[64]; size_t len; } psa_key_derivation_operation_t;
typedef struct { const char *host, *origin, *cookie, *token; } httpd_req_t;
static int64_t clock_us = 1000000;
static uint8_t saved[48];
static bool present, entropy = true;
static unsigned random_calls, derive_calls, compare_calls;
static int64_t esp_timer_get_time(void) { return clock_us; }
static bool management_entropy_ready(void) { return entropy; }
static void esp_fill_random(void *out, size_t n) {
    uint8_t *p = out; random_calls++;
    for (size_t i = 0; i < n; i++) p[i] = (uint8_t)(random_calls + i);
}
static int device_store_admin_load(uint8_t record[48], bool *enrolled) {
    *enrolled = present; if (present) memcpy(record, saved, 48); return ESP_OK;
}
static int device_store_admin_save(const uint8_t record[48]) {
    if (present) return ESP_ERR_INVALID_STATE;
    memcpy(saved, record, 48); present = true; return ESP_OK;
}
static int psa_crypto_init(void) { return PSA_SUCCESS; }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p,0,n); }
static int psa_hash_compute(int alg, const uint8_t *input, size_t length,
    uint8_t *hash, size_t size, size_t *hash_length) {
    assert(alg == PSA_ALG_SHA_256 && size >= 32);
    for (size_t i=0;i<32;i++) hash[i] = (uint8_t)i;
    for (size_t i=0;i<length;i++) hash[i%32] ^= input[i];
    *hash_length = 32; return PSA_SUCCESS;
}
static int psa_hash_compare(int alg, const uint8_t *input, size_t length,
    const uint8_t *hash, size_t hash_length) {
    uint8_t actual[32]; size_t n;
    assert(hash_length == 32);
    compare_calls++;
    psa_hash_compute(alg, input, length, actual, sizeof(actual), &n);
    uint8_t diff = 0;
    for (size_t i=0;i<32;i++) diff |= actual[i] ^ hash[i];
    return diff ? 1 : PSA_SUCCESS;
}
static int psa_key_derivation_setup(psa_key_derivation_operation_t *op, int alg) {
    (void)op; assert(alg == PSA_ALG_SHA_256); return PSA_SUCCESS;
}
static int psa_key_derivation_input_integer(psa_key_derivation_operation_t *op, int step, unsigned value) {
    (void)op; assert(step == PSA_KEY_DERIVATION_INPUT_COST && value == 100000); return PSA_SUCCESS;
}
static int psa_key_derivation_input_bytes(psa_key_derivation_operation_t *op,
    int step, const uint8_t *bytes, size_t n) {
    if (step == PSA_KEY_DERIVATION_INPUT_SALT) {
        assert(n == 16); memcpy(op->salt, bytes, n);
    } else {
        assert(step == PSA_KEY_DERIVATION_INPUT_PASSWORD && n <= 64);
        memcpy(op->pass, bytes, n); op->len = n;
    }
    return PSA_SUCCESS;
}
static int psa_key_derivation_output_bytes(psa_key_derivation_operation_t *op, uint8_t *out, size_t n) {
    assert(n == 32); derive_calls++;
    for (size_t i=0;i<n;i++) out[i] = op->salt[i%16] ^ op->pass[i%op->len] ^ op->len;
    return PSA_SUCCESS;
}
static void psa_key_derivation_abort(psa_key_derivation_operation_t *op) { memset(op,0,sizeof(*op)); }
static const char *get_header(httpd_req_t *r, const char *name) {
    if (!strcmp(name,"Host")) return r->host;
    if (!strcmp(name,"Origin")) return r->origin;
    if (!strcmp(name,"Cookie")) return r->cookie;
    if (!strcmp(name,"X-CSRF-Token")) return r->token;
    return NULL;
}
static size_t httpd_req_get_hdr_value_len(httpd_req_t *r, const char *name) {
    const char *value = get_header(r,name); return value ? strlen(value) : 0;
}
static int httpd_req_get_hdr_value_str(httpd_req_t *r, const char *name, char *out, size_t size) {
    const char *value = get_header(r,name);
    if (!value || strlen(value) >= size) return 1;
    strcpy(out,value); return ESP_OK;
}
''' + body + r'''
int main(void) {
    const uint8_t good[] = "correctpassword";
    const uint8_t bad[] = "incorrectpassword";
    char cookie[65], csrf_out[65], cookie_header[70];
    httpd_req_t req = {.host="device.local:443", .origin="https://device.local:443"};
    assert(management_auth_init() == ESP_OK && !management_auth_enrolled());
    assert(management_auth_login(good, sizeof(good)-1, cookie, csrf_out) == 1);
    assert(management_auth_enroll((const uint8_t *)"short", 5) != ESP_OK);
    assert(management_auth_enroll(good, sizeof(good)-1) == ESP_OK);
    assert(management_auth_enroll(good, sizeof(good)-1) != ESP_OK);
    req.token = management_auth_bootstrap();
    assert(management_auth_bootstrap_check(&req));
    req.origin = NULL;
    assert(!management_auth_bootstrap_check(&req));
    req.origin = "https://foreign.local";
    assert(!management_auth_bootstrap_check(&req));
    req.origin = "https://device.local:443";
    clock_us += 11LL * 60 * 1000000;
    for (int i=0;i<5;i++) assert(management_auth_login(bad, sizeof(bad)-1, cookie, csrf_out) == 1);
    assert(management_auth_login(good, sizeof(good)-1, cookie, csrf_out) == 2);
    clock_us += 61000000;
    assert(management_auth_login(good, sizeof(good)-1, cookie, csrf_out) == 0);
    assert(strlen(cookie) == 64 && strlen(csrf_out) == 64 && random_calls >= 4);
    snprintf(cookie_header, sizeof(cookie_header), "sid=%s", cookie);
    req.cookie = cookie_header;
    req.token = csrf_out;
    assert(management_auth_check(&req));
    uint32_t generation = 0;
    assert(management_auth_session_snapshot(&req, &generation) && generation);
    assert(management_auth_session_current(generation));
    req.token = NULL;
    assert(!management_auth_check(&req));
    req.origin = NULL;
    assert(management_auth_session_snapshot(&req, NULL));
    req.token = "wrong";
    assert(!management_auth_check(&req));
    req.token = csrf_out;
    req.origin = NULL;
    assert(!management_auth_check(&req));
    req.origin = "https://foreign.local";
    assert(!management_auth_check(&req));
    req.origin = "https://device.local:443";
    clock_us += 15LL * 60 * 1000000;
    assert(!management_auth_check(&req));
    assert(!management_auth_session_current(generation));
    assert(derive_calls >= 7 && compare_calls >= 7);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="management-auth-") as temp:
    path = Path(temp) / "check.c"
    binary = Path(temp) / "check"
    path.write_text(harness)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Production auth: enrollment, throttle, session expiry, origin, cookie and CSRF checks pass")

for variant in ("wifi", "ethernet"):
    build = root / f"build-release-{variant}"
    images = list(build.glob("s3pcm5102a-p1-*.bin"))
    for image in images:
        data = image.read_bytes()
        assert b"correctpassword" not in data and b"incorrectpassword" not in data
        known_verifier = hashlib.pbkdf2_hmac("sha256", b"correctpassword", bytes(range(16)), 100000)
        assert known_verifier not in data
if any((root / f"build-release-{variant}").exists() for variant in ("wifi", "ethernet")):
    print("Known test passwords and verifier absent from local release app images")
