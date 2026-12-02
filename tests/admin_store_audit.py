#!/usr/bin/env python3
"""Check the production admin NVS record remains write-once and length checked."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
store = (root / "components/device_management/store.c").read_text()
body = ("esp_err_t device_store_admin_load" +
        store.split("esp_err_t device_store_admin_load", 1)[1].split("esp_err_t device_store_playback_load", 1)[0])
check = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 1
#define ESP_ERR_NVS_NOT_FOUND 2
#define ESP_ERR_INVALID_SIZE 3
#define ESP_ERR_INVALID_STATE 4
#define NVS_READONLY 0
#define NVS_READWRITE 1
typedef int esp_err_t;
typedef int nvs_handle_t;
static uint8_t stored[48];
static bool present;
static size_t stored_len;
static int writes, commits;
static char feed_url[256];
static bool feed_present;
static int nvs_open(const char *name, int mode, nvs_handle_t *handle) {
    assert(mode==NVS_READONLY || mode==NVS_READWRITE);
    *handle=!strcmp(name,"mgmt_auth") ? 1 : !strcmp(name,"mgmt_feed") ? 2 : 0;
    assert(*handle);
    return mode==NVS_READONLY && !(*handle==1 ? present : feed_present)
        ? ESP_ERR_NVS_NOT_FOUND : ESP_OK;
}
static int nvs_get_blob(int handle,const char *key,void *out,size_t *length) {
    assert(handle==1 && strcmp(key,"admin_v1")==0);
    if (!present) return ESP_ERR_NVS_NOT_FOUND;
    if (out) { assert(*length >= stored_len); memcpy(out,stored,stored_len); }
    *length=stored_len; return ESP_OK;
}
static int nvs_set_blob(int handle,const char *key,const void *data,size_t length) {
    assert(handle==1 && strcmp(key,"admin_v1")==0 && length==48);
    memcpy(stored,data,length); stored_len=length; present=true; writes++; return ESP_OK;
}
static int nvs_get_str(int handle,const char *key,char *out,size_t *length) {
    assert(handle==2 && !strcmp(key,"url_v1"));
    if (!feed_present) return ESP_ERR_NVS_NOT_FOUND;
    size_t n=strlen(feed_url)+1;
    if (*length<n) return ESP_ERR_INVALID_SIZE;
    memcpy(out,feed_url,n);*length=n;return ESP_OK;
}
static int nvs_set_str(int handle,const char *key,const char *value) {
    assert(handle==2 && !strcmp(key,"url_v1"));
    strcpy(feed_url,value);feed_present=true;writes++;return ESP_OK;
}
static int nvs_erase_key(int handle,const char *key) {
    assert(handle==2 && !strcmp(key,"url_v1"));
    if (!feed_present) return ESP_ERR_NVS_NOT_FOUND;
    feed_present=false;feed_url[0]=0;return ESP_OK;
}
static int nvs_commit(int handle) { assert(handle==1 || handle==2); commits++; return ESP_OK; }
static void nvs_close(int handle) { assert(handle==1 || handle==2); }
''' + body + r'''
int main(void) {
    uint8_t in[48], out[48]; bool enrolled=true;
    for (int i=0;i<48;i++) in[i]=(uint8_t)i;
    assert(device_store_admin_load(out,&enrolled)==ESP_OK && !enrolled);
    assert(device_store_admin_save(in)==ESP_OK && writes==1 && commits==1);
    assert(device_store_admin_load(out,&enrolled)==ESP_OK && enrolled && memcmp(in,out,48)==0);
    assert(device_store_admin_save(in)==ESP_ERR_INVALID_STATE && writes==1);
    stored_len=47;
    assert(device_store_admin_load(out,&enrolled)==ESP_ERR_INVALID_SIZE);
    assert(device_store_admin_save(in)==ESP_ERR_INVALID_STATE && writes==1);
    char url[256];
    assert(device_store_feed_load(url)==ESP_OK && !url[0]);
    assert(device_store_feed_save("https://feed.example/feed.json")==ESP_OK);
    assert(device_store_feed_load(url)==ESP_OK && !strcmp(url,"https://feed.example/feed.json"));
    assert(device_store_feed_save("")==ESP_OK);
    assert(device_store_feed_load(url)==ESP_OK && !url[0]);
    char oversized[257];memset(oversized,'a',256);oversized[256]=0;
    assert(device_store_feed_save(oversized)==ESP_ERR_INVALID_ARG);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="admin-store-") as temp:
    path, binary = Path(temp) / "check.c", Path(temp) / "check"
    path.write_text(check)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Production admin NVS record and bounded feed URL storage pass")
