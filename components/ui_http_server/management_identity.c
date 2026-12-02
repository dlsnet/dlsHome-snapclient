#include "ui_http_server.h"

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "bootloader_random.h"
#include "esp_random.h"
#include "mbedtls/pk.h"
#include "mbedtls/x509_crt.h"
#include "nvs.h"
#include "psa/crypto.h"

#define CERT_CAP 2048
#define KEY_CAP 512
#define BLOB_CAP (4 + CERT_CAP + KEY_CAP)

static uint8_t cert[CERT_CAP], key[KEY_CAP];
static size_t cert_len, key_len;
static bool entropy_ready;

bool management_entropy_ready(void) { return entropy_ready; }

esp_err_t management_entropy_start(void) {
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET && CONFIG_IDF_TARGET_ESP32S3
    // Owns both SAR ADC units for the device lifetime. An ADC consumer must
    // explicitly redesign this ownership before using either unit.
    bootloader_random_enable();
    entropy_ready = true;
#elif CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    return ESP_ERR_NOT_SUPPORTED;
#else
    // wifi_init starts RF before management_start; RF feeds the hardware RNG.
    entropy_ready = true;
#endif
    return ESP_OK;
}

static esp_err_t generate_identity(void) {
    psa_key_attributes_t attrs = PSA_KEY_ATTRIBUTES_INIT;
    mbedtls_svc_key_id_t key_id = 0;
    mbedtls_pk_context pk;
    mbedtls_x509write_cert crt;
    uint8_t serial[16];
    int result = -1;
    mbedtls_pk_init(&pk);
    mbedtls_x509write_crt_init(&crt);
    if (psa_crypto_init() != PSA_SUCCESS) goto done;
    psa_set_key_type(&attrs, PSA_KEY_TYPE_ECC_KEY_PAIR(PSA_ECC_FAMILY_SECP_R1));
    psa_set_key_bits(&attrs, 256);
    psa_set_key_usage_flags(&attrs, PSA_KEY_USAGE_SIGN_HASH | PSA_KEY_USAGE_EXPORT);
    psa_set_key_algorithm(&attrs, PSA_ALG_ECDSA(PSA_ALG_SHA_256));
    if (psa_generate_key(&attrs, &key_id) != PSA_SUCCESS ||
        mbedtls_pk_wrap_psa(&pk, key_id) != 0) goto done;
    esp_fill_random(serial, sizeof(serial));
    serial[0] &= 0x7f;
    serial[0] |= 0x01;
    mbedtls_x509write_crt_set_subject_key(&crt, &pk);
    mbedtls_x509write_crt_set_issuer_key(&crt, &pk);
    mbedtls_x509write_crt_set_md_alg(&crt, MBEDTLS_MD_SHA256);
    if (mbedtls_x509write_crt_set_subject_name(&crt, "CN=Snapclient recovery") != 0 ||
        mbedtls_x509write_crt_set_issuer_name(&crt, "CN=Snapclient recovery") != 0 ||
        mbedtls_x509write_crt_set_serial_raw(&crt, serial, sizeof(serial)) != 0 ||
        // Fixed validity allows recovery before SNTP has set the device clock.
        mbedtls_x509write_crt_set_validity(&crt, "20200101000000", "20491231235959") != 0 ||
        mbedtls_x509write_crt_set_basic_constraints(&crt, 0, -1) != 0 ||
        mbedtls_x509write_crt_pem(&crt, cert, sizeof(cert)) != 0 ||
        mbedtls_pk_write_key_pem(&pk, key, sizeof(key)) != 0) goto done;
    cert_len = strlen((char *)cert) + 1;
    key_len = strlen((char *)key) + 1;
    result = 0;
done:
    mbedtls_x509write_crt_free(&crt);
    mbedtls_pk_free(&pk);
    if (key_id) psa_destroy_key(key_id);
    psa_reset_key_attributes(&attrs);
    return result == 0 ? ESP_OK : ESP_FAIL;
}

esp_err_t management_identity_load(const uint8_t **out_cert, size_t *out_cert_len,
                                   const uint8_t **out_key, size_t *out_key_len) {
    if (!entropy_ready || !out_cert || !out_cert_len || !out_key || !out_key_len)
        return ESP_ERR_INVALID_STATE;
    nvs_handle_t handle;
    esp_err_t err = nvs_open("mgmt_tls", NVS_READWRITE, &handle);
    if (err != ESP_OK) return err;
    static uint8_t blob[BLOB_CAP];
    size_t blob_len = sizeof(blob);
    err = nvs_get_blob(handle, "identity", blob, &blob_len);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        nvs_stats_t stats;
        err = nvs_get_stats(NULL, &stats);
        if (err == ESP_OK && stats.available_entries < 2 + (BLOB_CAP + 31) / 32)
            err = ESP_ERR_NVS_NOT_ENOUGH_SPACE;
        if (err == ESP_OK) err = generate_identity();
        if (err == ESP_OK) {
            blob[0] = cert_len & 0xff;
            blob[1] = cert_len >> 8;
            blob[2] = key_len & 0xff;
            blob[3] = key_len >> 8;
            memcpy(blob + 4, cert, cert_len);
            memcpy(blob + 4 + cert_len, key, key_len);
            blob_len = 4 + cert_len + key_len;
            err = nvs_set_blob(handle, "identity", blob, blob_len);
            if (err == ESP_OK) err = nvs_commit(handle);
        }
    } else if (err == ESP_OK) {
        if (blob_len < 6) err = ESP_ERR_INVALID_SIZE;
        if (err == ESP_OK) {
            cert_len = (size_t)blob[0] | ((size_t)blob[1] << 8);
            key_len = (size_t)blob[2] | ((size_t)blob[3] << 8);
            if (cert_len < 2 || cert_len > CERT_CAP || key_len < 2 || key_len > KEY_CAP ||
                blob_len != 4 + cert_len + key_len ||
                blob[4 + cert_len - 1] != 0 || blob[blob_len - 1] != 0)
                err = ESP_ERR_INVALID_SIZE;
            if (err == ESP_OK) {
                memcpy(cert, blob + 4, cert_len);
                memcpy(key, blob + 4 + cert_len, key_len);
            }
        }
    }
    nvs_close(handle);
    memset(blob, 0, sizeof(blob));
    if (err != ESP_OK) return err;
    *out_cert = cert; *out_cert_len = cert_len;
    *out_key = key; *out_key_len = key_len;
    return ESP_OK;
}

esp_err_t management_certificate_fingerprint(uint8_t fingerprint[32]) {
    if (!fingerprint) return ESP_ERR_INVALID_ARG;
    const uint8_t *cert_pem, *key_pem;
    size_t cert_size, key_size;
    esp_err_t err = management_identity_load(&cert_pem, &cert_size, &key_pem, &key_size);
    if (err != ESP_OK) return err;
    mbedtls_x509_crt parsed;
    mbedtls_x509_crt_init(&parsed);
    int result = mbedtls_x509_crt_parse(&parsed, cert_pem, cert_size);
    size_t digest_len = 0;
    if (result == 0)
        result = psa_crypto_init() == PSA_SUCCESS &&
                 psa_hash_compute(PSA_ALG_SHA_256, parsed.raw.p, parsed.raw.len,
                                  fingerprint, 32, &digest_len) == PSA_SUCCESS && digest_len == 32 ? 0 : -1;
    mbedtls_x509_crt_free(&parsed);
    return result == 0 ? ESP_OK : ESP_FAIL;
}
