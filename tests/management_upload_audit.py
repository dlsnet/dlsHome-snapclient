#!/usr/bin/env python3
"""Exercise the production asynchronous OTA upload path with fake IDF boundaries."""
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SERVER = (ROOT / "components/ui_http_server/ui_http_server.c").read_text()
UPDATE = (ROOT / "components/ui_http_server/management_update.c").read_text()
AUTH = (ROOT / "components/ui_http_server/management_auth.c").read_text()
PAGE = (ROOT / "components/ui_http_server/html/index.html").read_text()
STORE = (ROOT / "components/device_management/store.c").read_text()
FEED_STORE = STORE[STORE.index("esp_err_t device_store_feed_load"):STORE.index("esp_err_t device_store_playback_load")]

assert 'uri = "/api/update/upload"' in SERVER
assert 'uri = "/api/update/confirm"' in SERVER
assert 'uri = "/api/status"' in SERVER
assert 'config.httpd.lru_purge_enable = true;' in SERVER
assert 'httpd_resp_set_hdr(req, "Connection", "close")' in UPDATE
assert "httpd_req_async_handler_begin" in UPDATE
assert "httpd_req_async_handler_complete" in UPDATE
assert "device_update_begin" in UPDATE and "device_update_abort" in UPDATE
assert "management_auth_session_current" in AUTH
assert 'type="file"' in PAGE and 'aria-live="polite"' in PAGE

HARNESS = r'''
#include <assert.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define ESP_ERR_INVALID_STATE 2
#define ESP_ERR_INVALID_SIZE 3
#define ESP_ERR_TIMEOUT 4
#define ESP_ERR_NO_MEM 5
#define ESP_ERR_OTA_VALIDATE_FAILED 6
#define ESP_ERR_NOT_FOUND 7
#define ESP_ERR_NVS_NOT_FOUND 8
#define ESP_ERR_INVALID_ARG 9
#define NVS_READONLY 0
#define NVS_READWRITE 1
#define HTTPD_SOCK_ERR_INVALID -2
#define HTTPD_SOCK_ERR_TIMEOUT -3
#define pdTRUE 1
#define pdPASS 1
#define portMAX_DELAY 0xffffffffU
#define pdMS_TO_TICKS(n) (n)
#define DEVICE_UPDATE_UPLOAD 1
typedef int esp_err_t;
typedef int nvs_handle_t;
typedef void *httpd_handle_t;
typedef void *QueueHandle_t;
typedef void *TaskHandle_t;
typedef struct request {
    size_t content_len;
    int wire_len, read_pos, fail_at, fail_code, status_code;
    int original_remaining, async_remaining, pending_plaintext, pending_buffer_len;
    bool socket_readable;
    int sockfd;
    void *handle;
    const char *type;
    uint8_t *wire;
    char response[400];
    bool probe_stall, fail_response, async_owned, connection_close;
} httpd_req_t;
typedef struct { char project_name[32], version[32]; } esp_app_desc_t;
typedef struct { unsigned id; } device_update_txn_t;
typedef bool (*auth_callback_t)(const uint8_t[32], void *);
typedef struct {
    size_t length; int source; const uint8_t *expected_sha256;
    const char *expected_project, *expected_version;
    auth_callback_t downgrade_authorize; void *downgrade_context;
} device_update_request_t;
typedef struct {
    char project[32], version[32], image_url[256];
    size_t length; uint8_t sha256[32]; bool compatible;
} device_update_feed_metadata_t;
typedef bool (*device_update_feed_cancel_t)(void *);
typedef void (*device_update_feed_progress_t)(size_t,size_t,void *);
typedef bool (*device_update_feed_commit_t)(void *);
static int feed_checks, feed_installs, feed_failures;
static bool cancel_during_delay;
static int delay_cancel_status;
static bool cancel_at_final_read, cancel_during_finish;
static int interleave_cancel_status;
static bool inject_cancel_after_check, armed_cancel_on_guard;
static int check_cancel_status;
esp_err_t management_update_feed_cancel(httpd_req_t *req);
static bool device_update_feed_url_valid(const char *url) { return url && *url; }
static esp_err_t device_update_feed_check(const char *url,device_update_feed_metadata_t *out,
    device_update_feed_cancel_t cancel,void *ctx) {
    assert(!strcmp(url,"https://feed.example/feed.json"));feed_checks++;
    if (cancel(ctx)) return ESP_ERR_INVALID_STATE;
    if (feed_failures) return ESP_FAIL;
    strcpy(out->project,"s3pcm5102a-p1-wifi");
    strcpy(out->version,"s0000000006-g123456789abc");
    strcpy(out->image_url,"https://feed.example/app.bin");
    out->length=64;out->compatible=true;
    armed_cancel_on_guard=inject_cancel_after_check;
    return ESP_OK;
}
static esp_err_t device_update_feed_install(const char *url,const device_update_feed_metadata_t *out,
    device_update_feed_cancel_t cancel,device_update_feed_progress_t progress,
    device_update_feed_commit_t commit,void *ctx,bool *committed) {
    assert(!strcmp(url,"https://feed.example/feed.json") && out->compatible);
    feed_installs++;*committed=false;
    if (cancel(ctx)) return ESP_ERR_INVALID_STATE;
    if (feed_failures) return ESP_FAIL;
    if (cancel_at_final_read) {
        httpd_req_t request={.content_len=0};
        assert(management_update_feed_cancel(&request)==ESP_OK);
        interleave_cancel_status=request.status_code;
    }
    if (!commit(ctx)) return ESP_ERR_INVALID_STATE;
    if (cancel_during_finish) {
        httpd_req_t request={.content_len=0};
        assert(management_update_feed_cancel(&request)==ESP_OK);
        interleave_cancel_status=request.status_code;
    }
    progress(64,64,ctx);*committed=true;return ESP_OK;
}
static char stored_feed_url[256];
static bool feed_url_present;
static int nvs_open(const char *name,int mode,nvs_handle_t *handle) {
    assert(!strcmp(name,"mgmt_feed") && (mode==NVS_READONLY || mode==NVS_READWRITE));
    *handle=1;
    return mode==NVS_READONLY && !feed_url_present ? ESP_ERR_NVS_NOT_FOUND : ESP_OK;
}
static int nvs_get_str(nvs_handle_t handle,const char *key,char *out,size_t *length) {
    assert(handle==1 && !strcmp(key,"url_v1"));
    if (!feed_url_present) return ESP_ERR_NVS_NOT_FOUND;
    size_t needed=strlen(stored_feed_url)+1;
    if (*length<needed) return ESP_ERR_INVALID_SIZE;
    memcpy(out,stored_feed_url,needed);*length=needed;return ESP_OK;
}
static int nvs_set_str(nvs_handle_t handle,const char *key,const char *value) {
    assert(handle==1 && !strcmp(key,"url_v1"));
    strcpy(stored_feed_url,value);feed_url_present=true;return ESP_OK;
}
static int nvs_erase_key(nvs_handle_t handle,const char *key) {
    assert(handle==1 && !strcmp(key,"url_v1"));
    if (!feed_url_present) return ESP_ERR_NVS_NOT_FOUND;
    feed_url_present=false;stored_feed_url[0]=0;return ESP_OK;
}
static int nvs_commit(nvs_handle_t handle) { assert(handle==1);return ESP_OK; }
static void nvs_close(nvs_handle_t handle) { assert(handle==1); }
__FEED_STORE__
static esp_app_desc_t app = {.project_name="s3pcm5102a-p1-wifi",.version="s0000000005-g123456789abc"};
static int64_t clock_us = 1000000;
static bool session_ok, csrf_ok, writer_busy, writer_active, selected, pending, downgrade, trailing;
static bool competitor_commits_on_begin;
static int begin_calls, write_calls, abort_calls, finish_calls, complete_calls, restart_calls;
static int purge_blocks, reuse_hazards, close_calls, handler_closes;
static int sequence, close_sequence, complete_sequence, parsed_late_requests;
static int parsed_next_frames, guard_return_owned, notifications;
static int ctrl_occupied, ctrl_peak;
static int queue_work_failures;
static bool async_begin_failure, close_failure, worker_queue_failure;
static bool recv_override_failure, pending_override_failure;
static bool recv_overridden[32], pending_overridden[32];
static int next_fd;
static bool close_queued[32];
static void (*queued_work)(void *);
static void *queued_work_arg;
static unsigned staged;
static uint8_t actual_hash[32];
static auth_callback_t saved_cb;
static void *saved_ctx;
static httpd_req_t *probe_request;
static httpd_req_t *queued;
static void drain_work(void);
esp_err_t management_update_status(httpd_req_t *req);
esp_err_t management_update_upload(httpd_req_t *req);
esp_err_t management_update_feed_cancel(httpd_req_t *req);
static int64_t esp_timer_get_time(void) { return clock_us; }
static const esp_app_desc_t *esp_app_get_description(void) { return &app; }
static int device_update_health_last_result(void) { return 0; }
static bool management_auth_session_snapshot(httpd_req_t *r, uint32_t *g) {
    (void)r; if (g) *g=7; return session_ok;
}
static bool management_auth_check(httpd_req_t *r) { (void)r; return session_ok && csrf_ok; }
static bool management_auth_session_current(uint32_t g) {
    if (armed_cancel_on_guard) {
        armed_cancel_on_guard=false;
        httpd_req_t request={.content_len=0};
        assert(management_update_feed_cancel(&request)==ESP_OK);
        check_cancel_status=request.status_code;
    }
    return session_ok && g==7;
}
static bool device_update_reboot_pending(void) { return pending; }
static esp_err_t device_update_begin(const device_update_request_t *r,device_update_txn_t *t) {
    begin_calls++; assert(r->length>0 && r->length<=1728*1024 && r->source==DEVICE_UPDATE_UPLOAD);
    if (writer_busy || writer_active || pending) {
        if (competitor_commits_on_begin) selected=pending=true;
        return ESP_ERR_INVALID_STATE;
    }
    writer_active=true; t->id=1; staged=0;
    saved_cb=r->downgrade_authorize;saved_ctx=r->downgrade_context;return ESP_OK;
}
static esp_err_t device_update_write(device_update_txn_t *t,const void *p,size_t n) {
    assert(t->id==1 && writer_active && p && n<=2048); staged+=n; write_calls++; return ESP_OK;
}
static esp_err_t device_update_finish(device_update_txn_t *t) {
    assert(t->id==1 && writer_active); finish_calls++;
    if (trailing || (downgrade && !saved_cb(actual_hash,saved_ctx))) return ESP_ERR_OTA_VALIDATE_FAILED;
    writer_active=false; selected=pending=true; return ESP_OK;
}
static void device_update_abort(device_update_txn_t *t) {
    if (t->id && writer_active) { writer_active=false; abort_calls++; }
}
static size_t httpd_req_get_hdr_value_len(httpd_req_t *r,const char *name) {
    return !strcmp(name,"Content-Type") && r->type ? strlen(r->type) : 0;
}
static esp_err_t httpd_req_get_hdr_value_str(httpd_req_t *r,const char *name,char *out,size_t size) {
    (void)name; if (!r->type || strlen(r->type)>=size) return ESP_FAIL;
    strcpy(out,r->type); return ESP_OK;
}
static esp_err_t httpd_resp_set_status(httpd_req_t *r,const char *text) { r->status_code=atoi(text); return ESP_OK; }
static esp_err_t httpd_resp_set_hdr(httpd_req_t *r,const char *name,const char *value) {
    if (!strcmp(name,"Connection") && !strcmp(value,"close")) r->connection_close=true;
    return ESP_OK;
}
static esp_err_t httpd_resp_set_type(httpd_req_t *r,const char *value) { (void)r;(void)value;return ESP_OK; }
static esp_err_t httpd_resp_send(httpd_req_t *r,const char *body,size_t n) {
    assert(n<sizeof(r->response)); memcpy(r->response,body,n);r->response[n]=0;
    return r->fail_response ? ESP_FAIL : ESP_OK;
}
static esp_err_t httpd_resp_sendstr(httpd_req_t *r,const char *body) {
    return httpd_resp_send(r,body,strlen(body));
}
static esp_err_t httpd_req_async_handler_begin(httpd_req_t *r,httpd_req_t **out) {
    if (async_begin_failure) return ESP_ERR_NO_MEM;
    r->original_remaining=0;r->async_owned=true;*out=r;return ESP_OK;
}
static esp_err_t httpd_req_async_handler_complete(httpd_req_t *r) {
    assert(r->sockfd>0 && r->sockfd<32);
    /* IDF v6.1 reserves a control mailbox slot with portMAX_DELAY. */
    assert(ctrl_occupied<6);
    ctrl_occupied++;if (ctrl_occupied>ctrl_peak) ctrl_peak=ctrl_occupied;
    complete_sequence=++sequence;
    if (r->async_remaining>0 && !recv_overridden[r->sockfd])
        reuse_hazards++;
    r->async_owned=false;complete_calls++;return ESP_OK;
}
int httpd_req_to_sockfd(httpd_req_t *r) { return r->sockfd; }
esp_err_t httpd_sess_set_recv_override(void *server,int fd,
    int (*fn)(httpd_handle_t,int,char *,size_t,int)) {
    (void)server;(void)fn;
    if (recv_override_failure) return ESP_FAIL;
    recv_overridden[fd]=true;return ESP_OK;
}
esp_err_t httpd_sess_set_pending_override(void *server,int fd,
    int (*fn)(httpd_handle_t,int)) {
    (void)server;(void)fn;
    if (pending_override_failure) return ESP_FAIL;
    pending_overridden[fd]=true;return ESP_OK;
}
esp_err_t httpd_sess_trigger_close(void *server,int fd) {
    (void)server;assert(fd>0 && fd<32);close_calls++;
    if (close_failure) return ESP_FAIL;
    assert(ctrl_occupied<6);
    ctrl_occupied++;if (ctrl_occupied>ctrl_peak) ctrl_peak=ctrl_occupied;
    close_queued[fd]=true;close_sequence=++sequence;return ESP_OK;
}
esp_err_t httpd_queue_work(void *server,void (*work)(void *),void *arg) {
    (void)server;assert(!queued_work);
    if (queue_work_failures>0) { queue_work_failures--;return ESP_FAIL; }
    assert(ctrl_occupied<6);
    ctrl_occupied++;if (ctrl_occupied>ctrl_peak) ctrl_peak=ctrl_occupied;
    queued_work=work;queued_work_arg=arg;return ESP_OK;
}
static QueueHandle_t xQueueCreate(unsigned count,unsigned size) {
    assert(count==1 && size==sizeof(httpd_req_t *));return (void*)1;
}
static int xQueueSend(QueueHandle_t q,const void *p,unsigned wait) {
    assert(q && !wait && !queued);
    if (worker_queue_failure) return 0;
    queued=*(httpd_req_t * const *)p;return pdTRUE;
}
static int xQueueReceive(QueueHandle_t q,void *p,unsigned wait) {
    (void)q;(void)p;(void)wait;return 0;
}
static void vQueueDelete(QueueHandle_t q) { (void)q; }
static int xTaskCreatePinnedToCore(void (*fn)(void *),const char *name,unsigned stack,
    void *arg,unsigned priority,TaskHandle_t *task,int core) {
    (void)fn;(void)name;(void)arg;(void)priority;assert(stack>=4096 && core==1);*task=(void*)1;return pdPASS;
}
static void vTaskDelay(unsigned ms) {
    assert(ms==500 || ms==10);
    if (ms==500 && cancel_during_delay) {
        httpd_req_t request={.content_len=0};
        assert(management_update_feed_cancel(&request)==ESP_OK);
        delay_cancel_status=request.status_code;
        cancel_during_delay=false;
    }
}
static void esp_restart(void) { restart_calls++; }
static void xTaskNotifyGive(TaskHandle_t task) { assert(task);notifications++; }
static unsigned ulTaskNotifyTake(int clear,unsigned wait) {
    assert(clear==pdTRUE && wait==5000);
    drain_work();
    unsigned value=notifications;notifications=0;return value;
}
static int httpd_req_recv(httpd_req_t *r,char *out,size_t max) {
    if (recv_overridden[r->sockfd]) {
        (void)out;
        if (!r->pending_buffer_len) return HTTPD_SOCK_ERR_INVALID;
        int take=r->pending_buffer_len<(int)max ? r->pending_buffer_len:(int)max;
        r->pending_buffer_len-=take;
        if (take<(int)max) return HTTPD_SOCK_ERR_INVALID;
        r->async_remaining-=take;
        return take;
    }
    if (r->probe_stall) {
        r->probe_stall=false;
        assert(management_update_status(probe_request)==ESP_OK && probe_request->status_code==0);
        httpd_req_t second={.content_len=10,.original_remaining=10,.async_remaining=10,
            .type="application/octet-stream",.sockfd=20};
        assert(management_update_upload(&second)==ESP_FAIL && second.status_code==409);
        assert(second.original_remaining==10 && !close_queued[second.sockfd]);
        return HTTPD_SOCK_ERR_TIMEOUT;
    }
    if (r->fail_at>=0 && r->read_pos>=r->fail_at) return r->fail_code;
    int left=r->wire_len-r->read_pos;
    if (!left) return 0;
    int take=left<(int)max ? left:(int)max;
    if (take>7) take=7;
    memcpy(out,r->wire+r->read_pos,take);r->read_pos+=take;
    r->async_remaining-=take;clock_us+=100;
    return take;
}
#include "management_update.c"
static uint8_t bytes[16]={1,2,3,4,5,6,7,8,9,10,11};
static httpd_req_t request(int declared,int actual) {
    int fd=++next_fd;
    assert(fd<20);
    return (httpd_req_t){.content_len=declared,.wire_len=actual,.wire=bytes,
        .original_remaining=declared,.async_remaining=declared,
        .fail_at=-1,.type="application/octet-stream",.handle=(void*)1,.sockfd=fd};
}
static void model_idf_result(httpd_req_t *r, esp_err_t handler_result) {
    /* IDF v6.1 httpd_req_new() skips httpd_req_delete() when the URI
     * handler fails. A successful handler enters synchronous body purge. */
    if (handler_result != ESP_OK) { handler_closes++; return; }
    if (r->original_remaining && r->wire_len-r->read_pos<r->original_remaining)
        purge_blocks++;
}
static void drain_work(void) {
    if (queued_work) {
        void (*work)(void *)=queued_work;void *arg=queued_work_arg;
        queued_work=NULL;queued_work_arg=NULL;work(arg);
        if (((httpd_req_t *)arg)->async_owned) guard_return_owned++;
        assert(ctrl_occupied>=1);
        ctrl_occupied--; /* httpd_process_ctrl_msg releases callback slot */
    }
}
static void model_idf_same_iteration(httpd_req_t *r) {
    /* A next frame may parse if parser-pending bytes remain after the
     * declared image body. No unread image byte may become a request. */
    bool parser_runs = !r->async_owned &&
        (r->pending_buffer_len ||
         (!pending_overridden[r->sockfd] && r->pending_plaintext) ||
         (r->socket_readable && !recv_overridden[r->sockfd]));
    if (parser_runs && r->async_remaining>0)
        parsed_late_requests++;
    if (parser_runs && r->async_remaining<=0) parsed_next_frames++;
}
static void reset_case(void) {
    selected=pending=writer_busy=writer_active=downgrade=trailing=competitor_commits_on_begin=false;
    memset(close_queued,0,sizeof(close_queued));
    memset(recv_overridden,0,sizeof(recv_overridden));
    memset(pending_overridden,0,sizeof(pending_overridden));
    next_fd=0;queued_work=NULL;queued_work_arg=NULL;
    purge_blocks=reuse_hazards=close_calls=handler_closes=0;
    sequence=close_sequence=complete_sequence=parsed_late_requests=0;
    parsed_next_frames=guard_return_owned=notifications=0;
    ctrl_occupied=ctrl_peak=0;
    queue_work_failures=0;async_begin_failure=close_failure=worker_queue_failure=false;
    recv_override_failure=pending_override_failure=false;
    begin_calls=write_calls=abort_calls=finish_calls=complete_calls=restart_calls=0;
    queued=NULL;confirmation.valid=false;job.request=NULL;
    feed_checks=feed_installs=feed_failures=0;
    cancel_during_delay=false;delay_cancel_status=0;
    cancel_at_final_read=cancel_during_finish=false;interleave_cancel_status=0;
    inject_cancel_after_check=armed_cancel_on_guard=false;check_cancel_status=0;
    atomic_store(&feed_checked,false);atomic_store(&feed_state,FEED_IDLE);
    atomic_store(&busy,false);atomic_store(&phase,UPDATE_IDLE);
    session_ok=csrf_ok=true;clock_us=1000000;
}
static void run_worker_only(void) { assert(queued);queued=NULL;process_job(); }
static void run_queued(void) { run_worker_only();drain_work(); }
int main(void) {
    assert(management_update_start()==ESP_OK);
    session_ok=csrf_ok=true;
    httpd_req_t save=request(30,30);
    save.type="text/plain";save.wire=(uint8_t*)"https://feed.example/feed.json";
    assert(management_update_feed_put(&save)==ESP_OK && save.status_code==200);
    httpd_req_t clear=request(0,0);
    clear.type="text/plain";
    assert(management_update_feed_put(&clear)==ESP_OK && clear.status_code==200);
    httpd_req_t loaded=request(0,0);
    assert(management_update_feed_get(&loaded)==ESP_OK && !strcmp(loaded.response,"{\"url\":\"\"}"));
    httpd_req_t absent=request(0,0);
    assert(management_update_feed_check(&absent)==ESP_FAIL && absent.status_code==400 && !feed_checks);
    assert(device_store_feed_save("https://feed.example/feed.json")==ESP_OK);
    reset_case();httpd_req_t feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK && feed_req.status_code==202);
    httpd_req_t feed_status=request(0,0);
    assert(management_update_status(&feed_status)==ESP_OK);
    httpd_req_t colliding_upload=request(10,10);
    assert(management_update_upload(&colliding_upload)==ESP_FAIL && colliding_upload.status_code==409);
    assert(!begin_calls);process_feed_job();
    assert(feed_checks==1 && atomic_load(&feed_checked) && !atomic_load(&busy));
    reset_case();feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);
    inject_cancel_after_check=true;process_feed_job();
    assert(check_cancel_status==202 && !atomic_load(&feed_checked));
    reset_case();feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);process_feed_job();
    httpd_req_t check_late_cancel=request(0,0);
    assert(management_update_feed_cancel(&check_late_cancel)==ESP_OK && check_late_cancel.status_code==409);
    reset_case();job.kind=JOB_FEED_CHECK;
    atomic_store(&busy,true);atomic_store(&feed_state,FEED_CHECK_COMPLETE);
    check_late_cancel=request(0,0);
    assert(management_update_feed_cancel(&check_late_cancel)==ESP_OK && check_late_cancel.status_code==409);
    reset_case();feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);process_feed_job();
    feed_req=request(0,0);
    assert(management_update_feed_install(&feed_req)==ESP_OK && feed_req.status_code==202);
    cancel_during_delay=true;
    process_feed_job();
    assert(feed_installs==1 && restart_calls==1 && delay_cancel_status==409);
    reset_case();feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);process_feed_job();
    feed_req=request(0,0);
    assert(management_update_feed_install(&feed_req)==ESP_OK);
    cancel_at_final_read=true;process_feed_job();
    assert(interleave_cancel_status==202 && restart_calls==0 && !atomic_load(&busy));
    reset_case();feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);process_feed_job();
    feed_req=request(0,0);
    assert(management_update_feed_install(&feed_req)==ESP_OK);
    cancel_during_finish=true;process_feed_job();
    assert(interleave_cancel_status==409 && restart_calls==1);
    reset_case();feed_failures=1;feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);process_feed_job();
    assert(!atomic_load(&busy) && !atomic_load(&feed_checked));
    httpd_req_t recovery=request(10,10);
    assert(management_update_upload(&recovery)==ESP_OK);run_queued();
    assert(begin_calls==1);
    reset_case();feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_OK);
    httpd_req_t cancel_req=request(0,0);
    assert(management_update_feed_cancel(&cancel_req)==ESP_OK && cancel_req.status_code==202);
    process_feed_job();
    assert(!atomic_load(&busy) && !atomic_load(&feed_checked));
    recovery=request(10,10);
    assert(management_update_upload(&recovery)==ESP_OK);run_queued();
    assert(begin_calls==1);
    reset_case();recovery=request(10,10);
    assert(management_update_upload(&recovery)==ESP_OK);
    feed_req=request(0,0);
    assert(management_update_feed_check(&feed_req)==ESP_FAIL && feed_req.status_code==409);
    run_queued();
    reset_case();httpd_req_t r=request(10,0);session_ok=false;
    esp_err_t result=management_update_upload(&r);
    assert(result==ESP_FAIL && r.status_code==401 && !begin_calls);
    model_idf_result(&r,result);
    assert(!purge_blocks && handler_closes==1 && close_calls==0 && complete_calls==0);
    reset_case();r=request(10,0);async_begin_failure=true;
    result=management_update_upload(&r);
    assert(result==ESP_FAIL && r.status_code==503 && !begin_calls);
    model_idf_result(&r,result);
    assert(!purge_blocks && handler_closes==1 && complete_calls==0);
    reset_case();r=request(10,10);csrf_ok=false;
    assert(management_update_upload(&r)==ESP_FAIL && r.status_code==403 && !begin_calls);
    reset_case();r=request(0,0);
    assert(management_update_upload(&r)==ESP_FAIL && r.status_code==400);
    reset_case();r=request(1728*1024+1,0);
    assert(management_update_upload(&r)==ESP_FAIL && r.status_code==413);
    reset_case();r=request(10,10);r.type="text/plain";
    assert(management_update_upload(&r)==ESP_FAIL && r.status_code==400);
    reset_case();httpd_req_t bad_confirm=request(100,0);bad_confirm.type="text/plain";
    result=management_update_confirm(&bad_confirm);
    assert(result==ESP_FAIL && bad_confirm.status_code==400);
    model_idf_result(&bad_confirm,result);
    assert(!purge_blocks && handler_closes==1 && close_calls==0 && complete_calls==0);
    reset_case();bad_confirm=request(64,7);bad_confirm.type="text/plain";
    bad_confirm.fail_at=7;bad_confirm.fail_code=HTTPD_SOCK_ERR_TIMEOUT;
    result=management_update_confirm(&bad_confirm);
    assert(result==ESP_FAIL && bad_confirm.status_code==408);
    model_idf_result(&bad_confirm,result);
    assert(!purge_blocks && handler_closes==1 && close_calls==0 && complete_calls==0);
    reset_case();r=request(10,10);writer_busy=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==409 && !selected && complete_calls==1 && !reuse_hazards && !close_calls && r.connection_close);
    reset_case();r=request(10,0);writer_busy=true;competitor_commits_on_begin=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==409 && selected && pending && !restart_calls && !reuse_hazards);
    reset_case();r=request(10,5);r.pending_plaintext=30;r.socket_readable=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    model_idf_same_iteration(&r);
    assert(r.status_code==400 && abort_calls==1 && !selected && complete_calls==1 && !reuse_hazards && !close_calls);
    assert(guard_return_owned==1 && recv_overridden[r.sockfd] && pending_overridden[r.sockfd]);
    assert(complete_sequence>0 && !close_sequence && !parsed_late_requests && ctrl_peak==1);
    reset_case();r=request(10,0);writer_busy=true;r.pending_buffer_len=30;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    model_idf_same_iteration(&r);
    assert(!parsed_late_requests && parsed_next_frames==1 && r.async_remaining==0);
    assert(r.pending_buffer_len==20 && !close_queued[r.sockfd]);
    /* A next framed upload can enter after A completes. At most 128 parser
     * bytes can be pending, far less than a signed image; the poisoned recv
     * function stops B before it can reach its declared image length. */
    httpd_req_t pipelined=request(256,0);pipelined.sockfd=r.sockfd;
    pipelined.pending_buffer_len=20;
    writer_busy=false;
    int begins_before=begin_calls;
    assert(management_update_upload(&pipelined)==ESP_OK);
    run_queued();
    assert(begin_calls==begins_before+1 && abort_calls==1 && !selected && !pending);
    assert(!close_calls && pipelined.connection_close);
    reset_case();r=request(10,0);writer_busy=true;r.pending_buffer_len=3;r.pending_plaintext=40;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    model_idf_same_iteration(&r);
    assert(!parsed_late_requests && !parsed_next_frames && r.pending_buffer_len==0);
    reset_case();r=request(10,0);writer_busy=true;recv_override_failure=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(restart_calls>=1 && complete_calls==0 && !reuse_hazards);
    reset_case();r=request(10,0);writer_busy=true;pending_override_failure=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(restart_calls>=1 && complete_calls==0 && !reuse_hazards);
    reset_case();r=request(10,5);queue_work_failures=3;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==400 && abort_calls==1 && restart_calls>=1 && complete_calls==0 && !reuse_hazards);
    /* IDF's configured LRU purge evicts an idle poisoned session when the
     * fourth connection arrives; the async upload socket is already free. */
    reset_case();int occupied=0;
    for (int i=0;i<3;i++) {
        r=request(10,0);
        assert(management_update_upload(&r)==ESP_OK);run_queued();
        assert(r.status_code==400 && recv_overridden[r.sockfd] && r.connection_close);
        occupied++;
    }
    assert(occupied==3 && !atomic_load(&busy) && !close_calls);
    if (occupied==3) occupied--; /* httpd_sess_close_lru before accept */
    httpd_req_t fresh_status=request(0,0);occupied++;
    assert(occupied==3 && management_update_status(&fresh_status)==ESP_OK);
    reset_case();r=request(10,0);worker_queue_failure=true;
    assert(management_update_upload(&r)==ESP_FAIL && r.status_code==503);
    assert(restart_calls==1 && complete_calls==0 && !queued);
    reset_case();r=request(10,10);r.fail_at=7;r.fail_code=HTTPD_SOCK_ERR_TIMEOUT;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==408 && abort_calls==1 && !selected);
    reset_case();r=request(10,10);r.fail_at=7;r.fail_code=-1;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==400 && abort_calls==1 && !selected);
    reset_case();r=request(11,11);trailing=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==422 && abort_calls==1 && !selected);
    reset_case();r=request(10,10);r.probe_stall=true;
    httpd_req_t status=request(0,0);probe_request=&status;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==408 && !selected && abort_calls==1);
    reset_case();r=request(10,10);downgrade=true;memset(actual_hash,0xaa,32);
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==422 && !selected && abort_calls==1);
    reset_case();r=request(10,10);downgrade=true;memset(actual_hash,0xaa,32);
    char wrong[65], exact[65];
    memset(wrong,'b',64);wrong[64]=0;
    memset(exact,'a',64);exact[64]=0;
    httpd_req_t c=request(64,64);c.type="text/plain";c.wire=(uint8_t*)wrong;
    assert(management_update_confirm(&c)==ESP_OK && c.status_code==0);
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==422 && !selected && abort_calls==1 && !confirmation.valid);
    r=request(10,10);
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==422 && !selected && abort_calls==2); /* one use */
    reset_case();r=request(10,10);downgrade=true;memset(actual_hash,0xaa,32);
    c=request(64,64);c.type="text/plain";c.wire=(uint8_t*)exact;
    assert(management_update_confirm(&c)==ESP_OK);
    clock_us+=61LL*1000000;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==422 && !selected && abort_calls==1); /* expired */
    reset_case();r=request(10,10);downgrade=true;memset(actual_hash,0xaa,32);
    c=request(64,64);c.type="text/plain";c.wire=(uint8_t*)exact;
    assert(management_update_confirm(&c)==ESP_OK);
    assert(management_update_upload(&r)==ESP_OK);
    session_ok=false;run_queued();
    assert(r.status_code==422 && !selected && abort_calls==1); /* session ended */
    reset_case();r=request(10,10);downgrade=true;memset(actual_hash,0xaa,32);
    c=request(64,64);c.type="text/plain";c.wire=(uint8_t*)exact;
    assert(management_update_confirm(&c)==ESP_OK);
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(r.status_code==200 && selected && pending && restart_calls==1 && complete_calls==1);
    httpd_req_t second=request(10,10);
    assert(management_update_upload(&second)==ESP_FAIL && second.status_code==409 && !queued);
    reset_case();r=request(10,10);r.fail_response=true;
    assert(management_update_upload(&r)==ESP_OK);run_queued();
    assert(selected && pending && restart_calls==1 && complete_calls==1);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="management-upload-") as directory:
    path = Path(directory)
    (path / "management_update.c").write_text(UPDATE)
    for header in ("management_update.h", "ui_http_server.h", "device_update.h",
                   "device_update_feed.h", "store.h",
                   "esp_app_desc.h", "esp_system.h", "esp_timer.h", "esp_err.h",
                   "esp_http_server.h", "freertos/FreeRTOS.h", "freertos/queue.h",
                   "freertos/task.h"):
        item = path / header
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_text("#pragma once\n")
    (path / "audit.c").write_text(HARNESS.replace("__FEED_STORE__", FEED_STORE))
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(path),
                    str(path / "audit.c"), "-o", str(path / "audit")], check=True)
    subprocess.run([str(path / "audit")], check=True)
print("Async signed upload, busy/status, abort, downgrade, and reboot paths PASS")
