#!/usr/bin/env python3
"""Compile production RGB handlers at the auth, NVS and LED boundaries."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'components/ui_http_server/management_rgb.c').read_text()
source = '\n'.join(line for line in source.splitlines() if not line.startswith('#include "'))
code = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL -1
typedef int esp_err_t;
typedef struct { int content_len, pos; const char *body; char response[64]; const char *status; } httpd_req_t;
static bool authenticated, csrf_ok, off, fail_save;
static uint8_t brightness = 12;
static int saves, identifies;
static bool management_auth_session_snapshot(httpd_req_t *req, void *generation) {
    (void)req;(void)generation;return authenticated;
}
static bool management_auth_check(httpd_req_t *req) { (void)req;return authenticated && csrf_ok; }
static void led_manager_rgb_get_settings(bool *o, uint8_t *b) { *o=off;*b=brightness; }
static void led_manager_rgb_settings(bool o, uint8_t b) { off=o;brightness=b; }
static void led_manager_rgb_identify(void) { identifies++; }
static int device_store_rgb_save(bool o, uint8_t b) { (void)o;(void)b;saves++;return fail_save ? ESP_FAIL : ESP_OK; }
static int httpd_resp_set_status(httpd_req_t *req,const char *value) { req->status=value;return ESP_OK; }
static int httpd_resp_set_hdr(httpd_req_t *req,const char *key,const char *value) { (void)req;(void)key;(void)value;return ESP_OK; }
static int httpd_resp_set_type(httpd_req_t *req,const char *value) { (void)req;(void)value;return ESP_OK; }
static int httpd_resp_sendstr(httpd_req_t *req,const char *value) { strcpy(req->response,value);return ESP_OK; }
static int httpd_resp_send(httpd_req_t *req,const char *value,int length) { memcpy(req->response,value,length);req->response[length]=0;return ESP_OK; }
static int httpd_req_recv(httpd_req_t *req,char *dest,int wanted) {
    int left=req->content_len-req->pos;
    if (left<=0) return 0;
    int size=left<wanted?left:wanted;
    memcpy(dest,req->body+req->pos,size);req->pos+=size;return size;
}
''' + source + r'''
int main(void) {
    httpd_req_t req={0};
    assert(management_rgb_get(&req)==ESP_OK && !strcmp(req.status,"401 Unauthorized"));
    assert(management_rgb_identify(&req)==ESP_FAIL && identifies==0);
    authenticated=true;
    assert(management_rgb_get(&req)==ESP_OK && strstr(req.response,"\"brightness\":12"));
    req=(httpd_req_t){.body="1,24",.content_len=4};
    assert(management_rgb_put(&req)==ESP_FAIL && saves==0);
    assert(management_rgb_identify(&req)==ESP_FAIL && identifies==0);
    csrf_ok=true;
    assert(management_rgb_put(&req)==ESP_OK && saves==1 && off && brightness==24);
    req=(httpd_req_t){.body="0,101",.content_len=5};
    assert(management_rgb_put(&req)==ESP_OK && saves==1);
    fail_save=true;
    req=(httpd_req_t){.body="0,8",.content_len=3};
    assert(management_rgb_put(&req)==ESP_OK && saves==2 && off && brightness==24);
    req=(httpd_req_t){0};
    assert(management_rgb_identify(&req)==ESP_OK && identifies==1);
    return 0;
}
'''
with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / 'check.c'
    binary = Path(temp) / 'check'
    path.write_text(code)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(path), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('management RGB: pass')
