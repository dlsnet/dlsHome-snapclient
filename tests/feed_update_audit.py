#!/usr/bin/env python3
"""Production feed path against fake IDF HTTP/TLS, clock and OTA boundaries."""
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FEED = ROOT / 'components/device_update/feed.c'
SERVER = (ROOT / 'components/ui_http_server/ui_http_server.c').read_text()
WORKER = (ROOT / 'components/ui_http_server/management_update.c').read_text()
CONFIG = (ROOT / 'sdkconfig.release').read_text()
assert FEED.exists()
for path in ('/api/update/feed', '/api/update/check', '/api/update/install', '/api/update/cancel'):
    assert path in SERVER
assert 'config.httpd.max_uri_handlers = 17' in SERVER
assert 'CONFIG_MBEDTLS_CERTIFICATE_BUNDLE_DEFAULT_FULL=y' in CONFIG
for feature in ('device_update_feed_check', 'device_update_feed_install', 'xQueueSend',
                'atomic_compare_exchange_strong', 'device_store_feed_load'):
    assert feature in WORKER

HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define ESP_ERR_INVALID_ARG 2
#define ESP_ERR_INVALID_SIZE 3
#define ESP_ERR_INVALID_STATE 4
#define ESP_ERR_TIMEOUT 5
#define HTTP_TRANSPORT_OVER_SSL 1
typedef int esp_err_t;
typedef struct {char project_name[32], version[32];} esp_app_desc_t;
typedef struct {const char *url;int transport_type;void *crt_bundle_attach;
    bool disable_auto_redirect,skip_cert_common_name_check;int timeout_ms;} esp_http_client_config_t;
typedef struct client {const char *url;const unsigned char *body;size_t length,pos;
    int status; bool secure;} *esp_http_client_handle_t;
#include "device_update.h"
#include "device_update_feed.h"
static esp_app_desc_t app={"PROJECT_NAME","s0000000006-g123456789abc"};
static int clock_ok=1,tls_ca_ok=1,tls_host_ok=1,network_ok=1,status=200,
    open_count,begin_count,write_count,finish_count,abort_count,commit_count,
    cancel_now,cancel_after_read,cancel_after_final_read,fail_read,finish_error;
static int64_t now;
static char metadata[1024];
static unsigned char image[64];
static size_t image_length=sizeof(image),metadata_wire_length;
static uint8_t expected_sha[32];
static bool active;
static int commit_attempts;
static esp_err_t net_time_ready(uint32_t wait) {assert(wait<=3000);return clock_ok?ESP_OK:ESP_ERR_TIMEOUT;}
static const esp_app_desc_t *esp_app_get_description(void) {return &app;}
static int64_t esp_timer_get_time(void) {return now+=100;}
static esp_err_t esp_crt_bundle_attach(void *conf) {(void)conf;return ESP_OK;}
static esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t *config) {
    assert(config->transport_type==HTTP_TRANSPORT_OVER_SSL && config->crt_bundle_attach==esp_crt_bundle_attach);
    assert(config->disable_auto_redirect && !config->skip_cert_common_name_check && config->timeout_ms<=5000);
    struct client *c=calloc(1,sizeof(*c));assert(c);c->url=config->url;
    c->secure=tls_ca_ok && tls_host_ok && network_ok;c->status=status;
    if(strstr(config->url,".bin")) {c->body=image;c->length=image_length;}
    else {c->body=(const unsigned char*)metadata;c->length=metadata_wire_length;}
    return c;
}
static esp_err_t esp_http_client_open(esp_http_client_handle_t c,int length) {
    assert(length==0);open_count++;return c->secure?ESP_OK:ESP_FAIL;
}
static int64_t esp_http_client_fetch_headers(esp_http_client_handle_t c) {return c->length;}
static int esp_http_client_get_status_code(esp_http_client_handle_t c) {return c->status;}
static int esp_http_client_read(esp_http_client_handle_t c,char *buf,int len) {
    if(fail_read) return -1;
    if(c->pos==c->length) return 0;
    size_t n=c->length-c->pos;if(n>(size_t)len)n=len;if(n>11)n=11;
    memcpy(buf,c->body+c->pos,n);c->pos+=n;
    if (cancel_after_read && c->body==image) cancel_now=1;
    return n;
}
static bool esp_http_client_is_complete_data_received(esp_http_client_handle_t c) {
    if (cancel_after_final_read && c->body==image) cancel_now=1;
    return c->pos==c->length;
}
static esp_err_t esp_http_client_cleanup(esp_http_client_handle_t c) {free(c);return ESP_OK;}
esp_err_t device_update_begin(const device_update_request_t *request,device_update_txn_t *txn) {
    assert(request->source==DEVICE_UPDATE_FEED && request->expected_sha256 && request->length==image_length);
    assert(!active);begin_count++;active=true;txn->id=1;memcpy(expected_sha,request->expected_sha256,32);return ESP_OK;
}
esp_err_t device_update_write(device_update_txn_t *txn,const void *data,size_t length) {
    assert(txn->id==1 && active && data && length>0 && length<=2048);write_count++;return ESP_OK;
}
esp_err_t device_update_finish(device_update_txn_t *txn) {
    assert(txn->id==1 && active);finish_count++;
    if(finish_error || expected_sha[0]!=0xaa) return ESP_FAIL;
    active=false;commit_count++;return ESP_OK;
}
void device_update_abort(device_update_txn_t *txn) {assert(txn->id==1);abort_count++;active=false;}
bool device_update_reboot_pending(void) {return commit_count!=0;}
#include "feed.c"
static bool cancel(void *ctx) {(void)ctx;return cancel_now;}
static bool claim_commit(void *ctx) {(void)ctx;commit_attempts++;return !cancel_now;}
static void progress(size_t n,size_t total,void *ctx) {(void)ctx;assert(n<=total && total==64);}
static void reset(void) {
    clock_ok=tls_ca_ok=tls_host_ok=network_ok=1;status=200;
    open_count=begin_count=write_count=finish_count=abort_count=commit_count=
      cancel_now=cancel_after_read=cancel_after_final_read=fail_read=finish_error=0;
    active=false;now=0;image_length=64;
    commit_attempts=0;
    memset(image,0x5a,sizeof(image));
    snprintf(metadata,sizeof(metadata),"{\"version\":\"s0000000007-g123456789abc\",\"project\":\"%s\",\"length\":64,\"sha256\":\"aa%062d\",\"url\":\"https://feed.example/app.bin\"}",app.project_name,0);
    metadata_wire_length=strlen(metadata);
}
int main(void) {
    const char *url="https://feed.example/feed.json";
    device_update_feed_metadata_t m;bool committed;
    reset();assert(!device_update_feed_url_valid("http://feed.example/feed.json"));
    assert(!device_update_feed_url_valid("https://u@feed.example/feed.json"));
    assert(!device_update_feed_url_valid("https://feed.example/f#x"));
    clock_ok=0;assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !open_count);
    reset();tls_ca_ok=0;assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !begin_count);
    reset();tls_host_ok=0;assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !begin_count);
    reset();network_ok=0;assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !begin_count);
    reset();status=302;assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !begin_count);
    reset();memset(metadata,'x',769);metadata_wire_length=769;
    assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_ERR_INVALID_SIZE && !begin_count);
    reset();strcpy(metadata,"{broken");metadata_wire_length=strlen(metadata);
    assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !begin_count);
    reset();char *other=strstr(metadata,"https://feed.example/app.bin");
    assert(other);memcpy(other+8,"evil",4);
    assert(device_update_feed_check(url,&m,cancel,NULL)!=ESP_OK && !begin_count);
    reset();const char *other_project=strcmp(app.project_name,"s3pcm5102a-p1-wifi")==0
        ? "s3pcm5102a-p1-eth" : "s3pcm5102a-p1-wifi";
    snprintf(metadata,sizeof(metadata),"{\"version\":\"s0000000007-g123456789abc\",\"project\":\"%s\",\"length\":64,\"sha256\":\"aa%062d\",\"url\":\"https://feed.example/app.bin\"}",other_project,0);
    metadata_wire_length=strlen(metadata);
    assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK && !m.compatible);
    assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)==ESP_ERR_INVALID_STATE && !begin_count);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK && m.compatible && !begin_count);
    device_update_feed_metadata_t prior=m;
    strcpy(metadata,"{}");metadata_wire_length=2;
    assert(device_update_feed_install(url,&prior,cancel,progress,claim_commit,NULL,&committed)!=ESP_OK && !begin_count);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    image_length=63;assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)==ESP_ERR_INVALID_SIZE && !begin_count);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    finish_error=1;assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)!=ESP_OK && abort_count==1 && !committed);
    reset();char *digest=strstr(metadata,"sha256\":\"aa");
    assert(digest);digest[strlen("sha256\":\"")]='b';
    assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)!=ESP_OK && abort_count==1 && !committed);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    fail_read=1;assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)!=ESP_OK && !begin_count);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    cancel_now=1;assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)==ESP_ERR_INVALID_STATE && !begin_count);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    cancel_after_read=1;
    assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)==ESP_ERR_INVALID_STATE && abort_count==1 && !committed);
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    cancel_after_final_read=1;
    assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)==ESP_ERR_INVALID_STATE && abort_count==1 && !committed && !finish_count && commit_attempts==1);
    assert(!device_update_feed_url_valid("https://bad\"host.example/feed.json"));
    reset();assert(device_update_feed_check(url,&m,cancel,NULL)==ESP_OK);
    assert(device_update_feed_install(url,&m,cancel,progress,claim_commit,NULL,&committed)==ESP_OK && committed && commit_count==1 && commit_attempts==1);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='feed-update-') as temp:
    path = Path(temp)
    for name in ('esp_err.h','esp_app_desc.h','esp_crt_bundle.h','esp_http_client.h',
                 'esp_timer.h','net_functions.h'):
        (path/name).write_text('#pragma once\n')
    (path/'feed.c').write_text(FEED.read_text())
    for project in ('s3pcm5102a-p1-wifi','s3pcm5102a-p1-eth'):
        (path/'audit.c').write_text(HARNESS.replace('PROJECT_NAME',project))
        subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-D_POSIX_C_SOURCE=200809L',
                        '-I',str(path),'-I',str(ROOT/'components/device_update/include'),
                        '-I',str(ROOT/'managed_components/espressif__cjson/cJSON'),
                        str(path/'audit.c'),str(ROOT/'managed_components/espressif__cjson/cJSON/cJSON.c'),
                        '-o',str(path/'audit')],check=True)
        subprocess.run([str(path/'audit')],check=True)
print('Wi-Fi and Ethernet feed TLS/clock/metadata/writer production paths PASS')
