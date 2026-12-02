#!/usr/bin/env python3
"""Exercise the production OTA writer against a fake ESP-IDF boundary."""
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
UPDATE = ROOT / "components/device_update/update.c"
HEALTH = ROOT / "components/device_update/health.c"
MAIN = (ROOT / "main/main.c").read_text()
PLAYER = (ROOT / "components/lightsnapcast/player.c").read_text()

assert "device_update_health_start()" in MAIN
assert MAIN.index("device_update_health_start()") < MAIN.index("device_store_init()")
assert "device_update_health_confirm()" in MAIN
assert "player_wait_local_started(" in MAIN
assert "device_update_health_rollback(" in MAIN
assert "xTaskCreatePinnedToCore(player_task" in PLAYER
assert "SYNC_TASK_CORE_ID) != pdPASS) return -1;" in PLAYER
assert "player_wait_local_started" in PLAYER
assert "HTTP_TASK_CORE_ID) != pdPASS ||" in MAIN
assert MAIN.index("player_wait_local_started(2000)") < MAIN.index("snapcast_wait_local_started(5000)") < MAIN.index("device_update_health_confirm()")
assert "wdt_hal_config_stage" in HEALTH.read_text()
assert "wdt_hal_enable" in HEALTH.read_text()
assert "esp_restart()" in HEALTH.read_text()

HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdatomic.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define ESP_ERR_INVALID_ARG 2
#define ESP_ERR_INVALID_SIZE 3
#define ESP_ERR_INVALID_STATE 4
#define ESP_ERR_NOT_FOUND 5
#define ESP_ERR_NO_MEM 6
#define ESP_ERR_OTA_VALIDATE_FAILED 7
#define ESP_PARTITION_TYPE_APP 0
#define ESP_PARTITION_TYPE_DATA 1
#define ESP_PARTITION_SUBTYPE_APP_OTA_0 16
#define ESP_PARTITION_SUBTYPE_APP_OTA_1 17
#define ESP_OTA_IMG_PENDING_VERIFY 1
#define ESP_OTA_IMG_VALID 2
#define ESP_IMAGE_VERIFY 1
#define ESP_IMAGE_HEADER_MAGIC 0xE9
#define CONFIG_SECURE_SIGNED_ON_UPDATE 1
#define CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE 1
#define PSA_SUCCESS 0
#define PSA_ALG_SHA_256 1
#define PSA_HASH_OPERATION_INIT {0}
typedef int esp_err_t;
typedef int esp_ota_handle_t;
typedef int esp_ota_img_states_t;
typedef struct { uint8_t type, subtype; uint32_t address, size; } esp_partition_t;
typedef struct { char project_name[32], version[32]; } esp_app_desc_t;
typedef struct { uint8_t magic; uint8_t padding[23]; } esp_image_header_t;
typedef struct { uint32_t offset, size; } esp_partition_pos_t;
typedef struct { uint32_t image_len; } esp_image_metadata_t;
typedef struct { uint8_t xor, length; } psa_hash_operation_t;
#include "device_update_identity.h"
static esp_partition_t slots[2] = {
    {ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_APP_OTA_0, 0x10000, 1728*1024},
    {ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_APP_OTA_1, 0x1c0000, 1728*1024}};
static esp_partition_t alien = {ESP_PARTITION_TYPE_DATA, 1, 0x1c0000, 1728*1024};
static esp_partition_t *running = &slots[0], *boot = &slots[0], *next = &slots[1];
static esp_app_desc_t running_desc, candidate_desc;
static uint8_t staged[1728*1024];
static size_t staged_len, verified_len;
static int begin_calls, write_calls, end_calls, abort_calls, invalid_abort_calls, select_calls, tampered, write_error, select_error;
static bool inject_zero_abort;
static int flash_size = 16*1024*1024;
static uint8_t stream_digest[32];
static int psa_crypto_init(void) { return PSA_SUCCESS; }
static int psa_hash_setup(psa_hash_operation_t *c, int alg) { assert(alg==PSA_ALG_SHA_256); c->xor=0; c->length=0; return 0; }
static int psa_hash_update(psa_hash_operation_t *c, const uint8_t *p, size_t n) {
    for(size_t i=0;i<n;i++) c->xor ^= p[i]; c->length += n; return 0;
}
static int psa_hash_finish(psa_hash_operation_t *c, uint8_t out[32], size_t size, size_t *outlen) {
    assert(size>=32); memset(out, c->xor, 32); out[0] = c->length; *outlen=32; return 0;
}
static int psa_hash_abort(psa_hash_operation_t *c) { (void)c; return 0; }
static const esp_partition_t *esp_ota_get_running_partition(void) { return running; }
static const esp_partition_t *esp_ota_get_boot_partition(void) { return boot; }
static const esp_partition_t *esp_ota_get_next_update_partition(const esp_partition_t *p) { (void)p; return next; }
static esp_err_t esp_flash_get_size(void *chip, uint32_t *size) { (void)chip; *size = flash_size; return ESP_OK; }
static esp_err_t esp_ota_get_partition_description(const esp_partition_t *p, esp_app_desc_t *out) {
    if(p==running) *out=running_desc;
    else memcpy(out,staged+sizeof(esp_image_header_t),sizeof(*out));
    return ESP_OK;
}
static esp_err_t esp_partition_get_sha256(const esp_partition_t *p, uint8_t out[32]) {
    memset(out, p == running ? 1 : 2, 32); return ESP_OK;
}
static esp_err_t esp_ota_begin(const esp_partition_t *p, size_t n, esp_ota_handle_t *h) {
    assert(p==next && n>0 && n<=sizeof(staged)); begin_calls++; staged_len=0; *h=42; return ESP_OK;
}
static esp_err_t esp_ota_write(esp_ota_handle_t h, const void *data, size_t n) {
    assert(h==42); write_calls++; if(write_error) return ESP_FAIL;
    memcpy(staged+staged_len,data,n); staged_len+=n; return ESP_OK;
}
static esp_err_t esp_ota_end(esp_ota_handle_t h) { assert(h==42); end_calls++; return tampered || staged[0]!=ESP_IMAGE_HEADER_MAGIC ? ESP_ERR_OTA_VALIDATE_FAILED : ESP_OK; }
static esp_err_t esp_ota_abort(esp_ota_handle_t h) {
    if (h != 42) invalid_abort_calls++;
    else abort_calls++;
    return ESP_OK;
}
static esp_err_t esp_image_verify(int mode,const esp_partition_pos_t *p,esp_image_metadata_t *m) {
    assert(mode==ESP_IMAGE_VERIFY && p->offset==next->address);
    if(tampered) return ESP_ERR_OTA_VALIDATE_FAILED;
    m->image_len=verified_len; return ESP_OK;
}
static esp_err_t esp_ota_set_boot_partition(const esp_partition_t *p) { assert(p==next); select_calls++; boot=next; return select_error ? ESP_FAIL : ESP_OK; }
#include "identity.c"
static bool audit_flag_test_and_set(atomic_flag *flag);
#undef atomic_flag_test_and_set
#define atomic_flag_test_and_set(flag) audit_flag_test_and_set(flag)
#include "update.c"
#undef atomic_flag_test_and_set
static bool audit_flag_test_and_set(atomic_flag *flag) {
    if (inject_zero_abort) {
        inject_zero_abort = false;
        device_update_txn_t zero = {0};
        device_update_abort(&zero);
    }
    return atomic_flag_test_and_set_explicit(flag, memory_order_seq_cst);
}
static void image(uint8_t *out, size_t n) {
    memset(out, 0x5a, n); out[0]=ESP_IMAGE_HEADER_MAGIC;
    memcpy(out+sizeof(esp_image_header_t), &candidate_desc, sizeof(candidate_desc));
    verified_len=n;
}
static bool approve_downgrade(const uint8_t sha[32], void *ctx) {
    return ctx && memcmp(sha,ctx,32)==0;
}
static void reset_fake(void) {
    running=&slots[0];boot=&slots[0];next=&slots[1];
    begin_calls=write_calls=end_calls=abort_calls=invalid_abort_calls=select_calls=tampered=write_error=select_error=0;
    inject_zero_abort=false;
    flash_size=16*1024*1024;
    memset(&running_desc,0,sizeof(running_desc)); memset(&candidate_desc,0,sizeof(candidate_desc));
    strcpy(running_desc.project_name,"s3pcm5102a-p1-wifi");
    strcpy(candidate_desc.project_name,"s3pcm5102a-p1-wifi");
    strcpy(running_desc.version,"s0000000002-g123456789abc");
    strcpy(candidate_desc.version,"s0000000003-g123456789abc");
}
int main(void) {
    uint8_t bytes[512], wrong[32]={9};
    device_update_txn_t a={0}, b={0};
    device_update_request_t req={.length=sizeof(bytes),.source=DEVICE_UPDATE_UPLOAD};
    reset_fake(); image(bytes,sizeof(bytes));
    req.length=0; assert(device_update_begin(&req,&a)!=ESP_OK && !begin_calls);
    req.length=1728*1024+1; assert(device_update_begin(&req,&a)!=ESP_OK && !begin_calls);
    req.length=sizeof(bytes);req.source=DEVICE_UPDATE_FEED;
    assert(device_update_begin(&req,&a)!=ESP_OK && !begin_calls);
    req.source=DEVICE_UPDATE_UPLOAD;
    inject_zero_abort=true; // abort with id 0 exactly between state publication and operation lock
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(invalid_abort_calls==0 && a.id!=0);
    assert(atomic_load(&state)==ACTIVE);
    device_update_txn_t zero = {0};
    assert(device_update_write(&zero,bytes,1)==ESP_ERR_INVALID_STATE);
    assert(device_update_finish(&zero)==ESP_ERR_INVALID_STATE);
    device_update_abort(&zero);
    assert(atomic_load(&state)==ACTIVE && abort_calls==0);
    assert(device_update_begin(&req,&b)==ESP_ERR_INVALID_STATE);
    assert(device_update_write(&a,bytes,100)==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    assert(device_update_begin(&req,&b)==ESP_OK);
    assert(device_update_write(&b,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_write(&b,bytes,1)!=ESP_OK);
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    verified_len=sizeof(bytes)-1;
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    verified_len=sizeof(bytes);
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    tampered=1;assert(device_update_finish(&a)!=ESP_OK && boot==running);
    tampered=0;next=&alien;
    assert(device_update_begin(&req,&a)!=ESP_OK);
    next=&slots[1];
    slots[1].address=0x200000;
    assert(device_update_begin(&req,&a)!=ESP_OK);
    slots[1].address=0x1c0000;
    strcpy(candidate_desc.project_name,"s3pcm5102a-p1-eth");image(bytes,sizeof(bytes));
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    strcpy(candidate_desc.project_name,running_desc.project_name);
    strcpy(candidate_desc.project_name,"s3pcm5102a-p2-wifi");image(bytes,sizeof(bytes));
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    strcpy(candidate_desc.project_name,running_desc.project_name);
    strcpy(candidate_desc.version,"legacy");image(bytes,sizeof(bytes));
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    strcpy(candidate_desc.version,"s0000000002-g123456789abc");image(bytes,sizeof(bytes));
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    strcpy(candidate_desc.version,"s0000000001-g123456789abc");image(bytes,sizeof(bytes));
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    strcpy(candidate_desc.version,"s0000000003-g123456789abc");image(bytes,sizeof(bytes));
    psa_hash_operation_t identity_digest=PSA_HASH_OPERATION_INIT;
    psa_hash_setup(&identity_digest,PSA_ALG_SHA_256);
    psa_hash_update(&identity_digest,bytes,sizeof(bytes));size_t identity_hash_len;
    psa_hash_finish(&identity_digest,stream_digest,sizeof(stream_digest),&identity_hash_len);
    req.source=DEVICE_UPDATE_FEED;req.expected_sha256=stream_digest;
    req.expected_project="s3pcm5102a-p1-eth";
    req.expected_version="s0000000003-g123456789abc";
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)==ESP_ERR_OTA_VALIDATE_FAILED && boot==running);
    req.expected_project="s3pcm5102a-p1-wifi";
    req.expected_version="s0000000004-g123456789abc";
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)==ESP_ERR_OTA_VALIDATE_FAILED && boot==running);
    req.expected_project=req.expected_version=NULL;
    strcpy(candidate_desc.version,"s0000000001-g123456789abc");image(bytes,sizeof(bytes));
    psa_hash_operation_t digest=PSA_HASH_OPERATION_INIT;psa_hash_setup(&digest,PSA_ALG_SHA_256);
    psa_hash_update(&digest,bytes,sizeof(bytes));size_t digest_len;
    psa_hash_finish(&digest,stream_digest,sizeof(stream_digest),&digest_len);
    req.source=DEVICE_UPDATE_FEED;req.expected_sha256=wrong;
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    req.expected_sha256=stream_digest;
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,100)==ESP_OK);
    device_update_abort(&a); // interrupted write before boot selection
    assert(boot==running && !device_update_reboot_pending());
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,100)==ESP_OK);
    atomic_store(&state,IDLE); // power loss clears RAM while old boot selection persists
    assert(boot==running && !device_update_reboot_pending());
    req.source=DEVICE_UPDATE_UPLOAD;req.expected_sha256=NULL;
    req.downgrade_authorize=approve_downgrade;req.downgrade_context=wrong;
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==running);
    req.downgrade_context=stream_digest;
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)==ESP_OK && boot==next);
    assert(device_update_reboot_pending());
    assert(device_update_begin(&req,&b)==ESP_ERR_INVALID_STATE);
    device_update_abort(&a);assert(boot==next); // failed response cannot undo commit
    atomic_store(&state,IDLE);boot=running; // simulate a fresh boot for the next fault
    select_error=1;
    assert(device_update_begin(&req,&a)==ESP_OK);
    assert(device_update_write(&a,bytes,sizeof(bytes))==ESP_OK);
    assert(device_update_finish(&a)!=ESP_OK && boot==next);
    assert(device_update_reboot_pending());
    assert(device_update_begin(&req,&b)==ESP_ERR_INVALID_STATE);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="device-update-") as temp:
    path = Path(temp)
    for name in ("esp_err.h", "esp_ota_ops.h", "esp_partition.h", "esp_flash.h",
                 "esp_image_format.h", "esp_app_desc.h", "sdkconfig.h", "psa/crypto.h"):
        header = path / name
        header.parent.mkdir(parents=True, exist_ok=True)
        header.write_text("#pragma once\n")
    (path / "update.c").write_text(UPDATE.read_text())
    (path / "identity.c").write_text((ROOT / "components/device_update/identity.c").read_text())
    (path / "audit.c").write_text(HARNESS)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(path),
                    "-I", str(ROOT / "components/device_update/include"),
                    str(path / "audit.c"), "-o", str(path / "audit")], check=True)
    subprocess.run([str(path / "audit")], check=True)

HEALTH_HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define ESP_ERR_NOT_FOUND 5
#define RTC_NOINIT_ATTR
#define WDT_RWDT 1
#define WDT_STAGE0 0
#define WDT_STAGE_ACTION_RESET_SYSTEM 3
#define RWDT_HAL_CONTEXT_DEFAULT() {0}
#define ESP_OTA_IMG_PENDING_VERIFY 2
#define ESP_OTA_IMG_VALID 3
#define ESP_PARTITION_SUBTYPE_APP_OTA_0 16
#define ESP_PARTITION_SUBTYPE_APP_OTA_1 17
typedef int esp_err_t;
typedef int esp_ota_img_states_t;
typedef struct { int enabled; } wdt_hal_context_t;
typedef struct { int subtype; } esp_partition_t;
static esp_partition_t running = {ESP_PARTITION_SUBTYPE_APP_OTA_0};
static int state, state_error, reset_calls, mark_valid_calls, mark_invalid_calls;
static int arm_calls, disable_calls, watchdog_live;
static const esp_partition_t *esp_ota_get_running_partition(void) { return &running; }
static const esp_partition_t *esp_ota_get_boot_partition(void) { return &running; }
static esp_err_t esp_ota_get_state_partition(const esp_partition_t *p, esp_ota_img_states_t *out) {
    assert(p==&running); if(state_error) return state_error; *out=state; return ESP_OK;
}
static void esp_restart(void) { reset_calls++; }
static esp_err_t esp_ota_mark_app_valid_cancel_rollback(void) { mark_valid_calls++; return ESP_OK; }
static esp_err_t esp_ota_mark_app_invalid_rollback_and_reboot(void) { mark_invalid_calls++; return ESP_OK; }
static uint32_t rtc_clk_slow_freq_get_hz(void) { return 150000; }
static void wdt_hal_init(wdt_hal_context_t *w,int inst,uint32_t prescaler,bool intr) {
    assert(inst==WDT_RWDT && !prescaler && !intr);w->enabled=0;
}
static void wdt_hal_write_protect_disable(wdt_hal_context_t *w) { (void)w; }
static void wdt_hal_write_protect_enable(wdt_hal_context_t *w) { (void)w; }
static void wdt_hal_disable(wdt_hal_context_t *w) { w->enabled=0;disable_calls++;watchdog_live=0; }
static void wdt_hal_config_stage(wdt_hal_context_t *w,int stage,uint32_t ticks,int action) {
    (void)w;assert(stage==WDT_STAGE0 && action==WDT_STAGE_ACTION_RESET_SYSTEM);
    assert(ticks==150000*60);
}
static void wdt_hal_enable(wdt_hal_context_t *w) { w->enabled=1;arm_calls++;watchdog_live=1; }
#include "health.c"
int main(void) {
    state_error=ESP_ERR_NOT_FOUND;
    assert(device_update_health_start()==ESP_OK && !device_update_health_pending());
    running.subtype=ESP_PARTITION_SUBTYPE_APP_OTA_1;
    assert(device_update_health_start()==ESP_ERR_NOT_FOUND && reset_calls==1 && watchdog_live);
    running.subtype=ESP_PARTITION_SUBTYPE_APP_OTA_0;
    state_error=ESP_FAIL;
    assert(device_update_health_start()==ESP_FAIL && reset_calls==2 && watchdog_live);
    state_error=0;state=ESP_OTA_IMG_PENDING_VERIFY;
    assert(device_update_health_start()==ESP_OK && watchdog_live && arm_calls==4);
    assert(device_update_health_pending());
    assert(device_update_health_last_result()==DEVICE_UPDATE_RESULT_PENDING);
    // A hung candidate is reset by hardware, still pending. Next boot selects old app.
    assert(watchdog_live);
    reset_calls++;pending=false;state=0;
    assert(device_update_health_start()==ESP_OK);
    assert(device_update_health_last_result()==DEVICE_UPDATE_RESULT_TIMEOUT);
    state=ESP_OTA_IMG_PENDING_VERIFY;
    assert(device_update_health_start()==ESP_OK);
    device_update_health_rollback(DEVICE_UPDATE_RESULT_PLAYER_FAILED);
    assert(mark_invalid_calls==1 && reset_calls>=2);
    pending=false;state=0;
    assert(device_update_health_start()==ESP_OK);
    assert(device_update_health_last_result()==DEVICE_UPDATE_RESULT_PLAYER_FAILED);
    state=ESP_OTA_IMG_PENDING_VERIFY;
    assert(device_update_health_start()==ESP_OK);
    // No IP or Snapserver state is consulted by the local confirmation.
    assert(device_update_health_confirm()==ESP_OK);
    assert(mark_valid_calls==1 && !watchdog_live && !device_update_health_pending());
    assert(device_update_health_last_result()==DEVICE_UPDATE_RESULT_CONFIRMED);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="device-health-") as temp:
    path = Path(temp)
    for name in ("esp_err.h", "esp_attr.h", "esp_ota_ops.h", "esp_system.h",
                 "hal/wdt_hal.h", "soc/rtc.h"):
        header = path / name
        header.parent.mkdir(parents=True, exist_ok=True)
        header.write_text("#pragma once\n")
    (path / "health.c").write_text(HEALTH.read_text())
    (path / "audit.c").write_text(HEALTH_HARNESS)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(path),
                    "-I", str(ROOT / "components/device_update/include"),
                    str(path / "audit.c"), "-o", str(path / "audit")], check=True)
    subprocess.run([str(path / "audit")], check=True)

TASK_CREATE = PLAYER.split("int init_player(void) {", 1)[1]
TASK_CREATE = TASK_CREATE.split("  if (playerTaskHandle == NULL) {", 1)[1]
TASK_CREATE = "  if (playerTaskHandle == NULL) {" + TASK_CREATE.split('  ESP_LOGI(TAG, "init player done");', 1)[0]
WAIT_LOCAL = "bool player_wait_local_started(uint32_t timeout_ms) {" + PLAYER.split(
    "bool player_wait_local_started(uint32_t timeout_ms) {", 1)[1].split("\n/**", 1)[0]
WAIT_COORDINATOR = "static bool snapcast_wait_local_started(uint32_t timeout_ms) {" + MAIN.split(
    "static bool snapcast_wait_local_started(uint32_t timeout_ms) {", 1)[1].split("\nvoid app_main", 1)[0]
COORDINATOR_FAILURE = "static void snapcast_local_failure(void) {" + MAIN.split(
    "static void snapcast_local_failure(void) {", 1)[1].split("\nstatic void http_get_task", 1)[0]
task_harness = r'''
#include <assert.h>
#include <setjmp.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#define ESP_LOGI(...) ((void)0)
#define SYNC_TASK_PRIORITY 3
#define SYNC_TASK_CORE_ID 1
#define pdPASS 1
#define pdMS_TO_TICKS(ms) (ms)
typedef void *TaskHandle_t;
typedef uint32_t TickType_t;
static TaskHandle_t playerTaskHandle;
static atomic_bool player_local_started;
enum { SNAPCAST_STARTING, SNAPCAST_STARTED, SNAPCAST_START_FAILED };
static atomic_int snapcast_startup;
static int fail_creation;
static TickType_t ticks;
static jmp_buf terminated;
static void vTaskDelete(TaskHandle_t task) { assert(!task); longjmp(terminated, 1); }
static void esp_restart(void) { longjmp(terminated, 2); }
static TickType_t xTaskGetTickCount(void) { return ticks; }
static void vTaskDelay(TickType_t delay) { ticks+=delay; }
static void player_task(void *arg) { (void)arg; }
static int xTaskCreatePinnedToCore(void (*fn)(void *), const char *name,
    int stack, void *arg, int priority, TaskHandle_t *handle, int core) {
    (void)fn;(void)name;(void)stack;(void)arg;(void)priority;(void)core;
    if(fail_creation) return 0;
    *handle=(void*)1;return pdPASS;
}
static int create_player(void) {
''' + TASK_CREATE + r'''
    return 0;
}
''' + WAIT_LOCAL + WAIT_COORDINATOR + COORDINATOR_FAILURE + r'''
int main(void) {
    fail_creation=1;
    assert(create_player()==-1 && playerTaskHandle==0);
    fail_creation=0;
    assert(create_player()==0 && playerTaskHandle!=0);
    assert(!player_wait_local_started(20));
    atomic_store(&player_local_started,true);
    assert(player_wait_local_started(20)); // independent of IP and Snapserver state
    TickType_t start = ticks;
    assert(!snapcast_wait_local_started(20) && ticks - start == 20);
    int outcome = setjmp(terminated);
    if (outcome == 0) snapcast_local_failure();
    assert(outcome == 1 && atomic_load(&snapcast_startup) == SNAPCAST_START_FAILED);
    start = ticks;
    assert(!snapcast_wait_local_started(20) && ticks == start);
    atomic_store(&snapcast_startup, SNAPCAST_STARTED);
    assert(snapcast_wait_local_started(20));
    outcome = setjmp(terminated);
    if (outcome == 0) snapcast_local_failure();
    assert(outcome == 2);  // coordinator failure after startup requests a restart
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="player-create-") as temp:
    path = Path(temp)
    (path / "audit.c").write_text(task_harness)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    str(path / "audit.c"), "-o", str(path / "audit")], check=True)
    subprocess.run([str(path / "audit")], check=True)
print("production OTA writer, rollback health, and local player startup faults PASS")
