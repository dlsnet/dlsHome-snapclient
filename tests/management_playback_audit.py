#!/usr/bin/env python3
"""Compile playback HTTP handlers with authentication and player boundaries."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'components/ui_http_server/management_playback.c').read_text()
source = '\n'.join(line for line in source.splitlines() if not line.startswith('#include "'))
code = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_STATE -2
#define ESP_ERR_INVALID_ARG -3
typedef int esp_err_t;
typedef struct { int content_len, pos; const char *body; char response[400]; const char *status; } httpd_req_t;
typedef struct {
    bool connected, ready, local_enabled, server_muted, effective_muted;
    uint8_t local_trim; uint32_t server_volume, effective_volume, effective_gain_bps;
    int codec, sample_rate, channels, bits;
    uint64_t queued_frames, transmitted_frames;
} player_status_snapshot_t;
static bool authenticated, csrf_ok, player_available = true, save_fail;
static int writes;
static bool saved_enabled;
static uint8_t saved_trim;
static bool management_auth_session_snapshot(httpd_req_t *req, void *generation) {
    (void)req; (void)generation; return authenticated;
}
static bool management_auth_check(httpd_req_t *req) { (void)req; return authenticated && csrf_ok; }
static int management_get_audio_fault(void) { return 0; }
static void player_get_status_snapshot(player_status_snapshot_t *status) {
    *status = (player_status_snapshot_t){.connected=true,.ready=true,.local_enabled=true,
        .local_trim=100,.server_volume=80,.effective_volume=80,.effective_gain_bps=8000,.sample_rate=48000,
        .channels=2,.bits=16,.queued_frames=500,.transmitted_frames=123456};
}
static int player_set_local_controls(bool enabled, uint8_t trim) {
    if (!player_available) return ESP_ERR_INVALID_STATE;
    if (save_fail) return ESP_FAIL;
    saved_enabled=enabled; saved_trim=trim; writes++; return ESP_OK;
}
static int httpd_resp_set_status(httpd_req_t *req,const char *value) { req->status=value; return ESP_OK; }
static int httpd_resp_set_hdr(httpd_req_t *req,const char *key,const char *value) {
    (void)req;(void)key;(void)value; return ESP_OK;
}
static int httpd_resp_set_type(httpd_req_t *req,const char *value) { (void)req;(void)value; return ESP_OK; }
static int httpd_resp_sendstr(httpd_req_t *req,const char *value) {
    strcpy(req->response,value); return ESP_OK;
}
static int httpd_resp_send(httpd_req_t *req,const char *value,int length) {
    assert(length < (int)sizeof(req->response));
    memcpy(req->response,value,length); req->response[length]=0; return ESP_OK;
}
static int httpd_req_recv(httpd_req_t *req,char *dest,int wanted) {
    int left=req->content_len-req->pos;
    if (left<=0) return 0;
    int size=left<wanted?left:wanted;
    memcpy(dest,req->body+req->pos,size); req->pos+=size; return size;
}
''' + source + r'''
int main(void) {
    httpd_req_t req={0};
    assert(management_playback_get(&req)==ESP_OK && !strcmp(req.status,"401 Unauthorized"));
    req=(httpd_req_t){.body="0,100",.content_len=5};
    assert(management_playback_put(&req)==ESP_FAIL && !strcmp(req.status,"401 Unauthorized"));
    authenticated=true;
    assert(management_playback_get(&req)==ESP_OK);
    assert(strstr(req.response,"\"transmittedFrames\":123456"));
    assert(strstr(req.response,"\"serverVolume\":80"));
    assert(strstr(req.response,"\"effectiveGainBps\":8000"));
    req=(httpd_req_t){.body="0,100",.content_len=5};
    assert(management_playback_put(&req)==ESP_FAIL && writes==0);
    csrf_ok=true;
    req=(httpd_req_t){.body="0,101",.content_len=5};
    assert(management_playback_put(&req)==ESP_OK && writes==0);
    req=(httpd_req_t){.body="0,100",.content_len=5};
    assert(management_playback_put(&req)==ESP_OK && writes==1 && !saved_enabled && saved_trim==100);
    save_fail=true;
    req=(httpd_req_t){.body="1,50",.content_len=4};
    assert(management_playback_put(&req)==ESP_OK && writes==1);
    save_fail=false; player_available=false;
    req=(httpd_req_t){.body="1,50",.content_len=4};
    assert(management_playback_put(&req)==ESP_OK && writes==1);
    return 0;
}
'''
with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / 'check.c'
    binary = Path(temp) / 'check'
    path.write_text(code)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(path), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('management playback: pass')
