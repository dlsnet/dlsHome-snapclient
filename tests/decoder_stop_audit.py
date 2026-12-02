#!/usr/bin/env python3
"""Exercise the production decoder stop and queue functions with bounded RTOS stubs."""
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
main = (ROOT / "main/main.c").read_text()


def function(name):
    match = re.search(r"^(?:static )?(?:inline )?[\w*]+\s+" + name +
                      r"\([^;]*?\)\s*\{", main, re.M)
    assert match, name
    depth, end = 1, match.end()
    while depth:
        depth += (main[end] == "{") - (main[end] == "}")
        end += 1
    return main[match.start():end]


source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define pdTRUE 1
#define pdFALSE 0
#define pdPASS 1
#define pdMS_TO_TICKS(n) (n)
#define portMAX_DELAY 0xffffffffU
#define DECODER_STOP (1U<<0)
#define DECODER_FLAC_DONE (1U<<1)
#define DECODER_RELAY_DONE (1U<<2)
#define DECODER_OPUS_DONE (1U<<3)
#define DECODER_FORMAT_READY (1U<<4)
#define SNAPCAST_MESSAGE_CODEC_HEADER 1
#define SNAPCAST_MESSAGE_WIRE_CHUNK 2
#define FLAC 2
#define OPUS 4
#define FLAC_PENDING_TIMESTAMPS 16
#define FLAC__STREAM_DECODER_INIT_STATUS_OK 0
#define FLAC__STREAM_DECODER_END_OF_STREAM 1
#define FLAC__STREAM_DECODER_ABORTED 2
#define FLAC__STREAM_DECODER_READ_STATUS_CONTINUE 0
#define FLAC__STREAM_DECODER_READ_STATUS_END_OF_STREAM 1
#define FLAC__STREAM_DECODER_READ_STATUS_ABORT 2
#define FLAC__METADATA_TYPE_STREAMINFO 0
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGI(...) ((void)0)
typedef unsigned EventBits_t;
typedef struct { EventBits_t bits; int alive; } EventGroup;
typedef EventGroup *EventGroupHandle_t;
typedef struct decoderData_s decoderData_t;
typedef struct { decoderData_t *item; int alive; } Queue;
typedef Queue *QueueHandle_t;
typedef void *TaskHandle_t;
typedef void *SemaphoreHandle_t;
typedef unsigned TickType_t;
typedef struct { int32_t sec,usec; } tv_t;
typedef struct { int sr,ch,bits,chkInFrames,buf_ms,codec; uint32_t generation; } snapcastSetting_t;
typedef struct { int unused; } FLAC__StreamDecoder;
typedef unsigned char FLAC__byte;
typedef int FLAC__bool;
typedef int FLAC__StreamDecoderReadStatus;
typedef int FLAC__StreamDecoderInitStatus;
typedef int FLAC__StreamDecoderState;
typedef struct { int unused; } FLAC__Frame;
typedef int32_t FLAC__int32;
typedef struct { int sample_rate,channels,bits_per_sample,max_blocksize; } FLAC__StreamMetadata_StreamInfo;
typedef struct { int type; struct { FLAC__StreamMetadata_StreamInfo stream_info; } data; } FLAC__StreamMetadata;
typedef int FLAC__StreamDecoderErrorStatus;
typedef struct { size_t size; char *payload; } pcm_chunk_fragment_t;
typedef struct { tv_t timestamp; uint32_t generation,totalSize; pcm_chunk_fragment_t *fragment; } pcm_chunk_message_t;
typedef int16_t opus_int16;
struct decoderData_s {
    uint32_t type; uint8_t *inData; tv_t timestamp;
    pcm_chunk_message_t *outData; uint32_t bytes,generation;
    int32_t sample_rate; uint32_t block_frames; uint8_t channels,bits;
};
static snapcastSetting_t test_setting;
typedef struct { uint64_t byte_start; tv_t timestamp; } flac_wire_anchor_t;
typedef struct {
    flac_wire_anchor_t items[16]; size_t head,count;
    decoderData_t *input; size_t input_offset;
    uint64_t bytes_delivered,decoded_byte_position;
    int64_t frame_position,anchor_frame_position;
    tv_t anchor_time; bool have_frame_start,have_anchor,failed;
} flac_stream_state_t;
static flac_stream_state_t flac_stream;
static Queue task_queue,read_queue,write_queue;
static QueueHandle_t decoderTaskQHdl=&task_queue,decoderReadQHdl=&read_queue,
                     decoderWriteQHdl=&write_queue;
static EventGroup events;
static EventGroupHandle_t decoderEvents;
static EventBits_t decoderWorkerBit;
static TaskHandle_t t_flac_decoder_task,dec_task_handle;
static SemaphoreHandle_t decoderWriteSemaphore,decoderReadSemaphore;
static FLAC__StreamDecoder *flacDecoder;
static void *opusDecoder;
static struct { void *audio_hal; } board={.audio_hal=(void*)1},*board_handle=&board;
static const char *TAG="stop-audit";
static int64_t clock_us;
static uint32_t forward_max_ms, forward_slow_or_failed;
static uint64_t forward_wait_ms;
static void telemetry_decoder_forward_wait(uint32_t ms, bool sent) {
    forward_wait_ms += ms;
    if (!sent || ms >= 100) forward_slow_or_failed++;
    if (ms > forward_max_ms) forward_max_ms = ms;
}
static int free_count,insert_count,setting_count,muted_count,restart_count,finish_count;
static int simulate_read_progress,stop_on_empty_read,stop_on_empty_task,stop_on_task_receive;
static int stop_on_decode,stop_on_setting,fail_setting;
static int fail_audio_alloc,fail_pcm_alloc,fail_metadata_alloc,metadata_failure_case,metadata_oom_count;
static jmp_buf task_exit,restart_exit;
static FLAC__StreamDecoderReadStatus read_callback(
    const FLAC__StreamDecoder *,FLAC__byte[],size_t *,void *);
static void write_callback(void) {}
void metadata_callback(const FLAC__StreamDecoder *,const FLAC__StreamMetadata *,void *);
static void error_callback(void) {}
static void tell_callback(void) {}
static int64_t esp_timer_get_time(void) { return clock_us; }
static EventBits_t xEventGroupGetBits(EventGroupHandle_t e) { assert(e && e->alive);return e->bits; }
static EventBits_t xEventGroupSetBits(EventGroupHandle_t e,EventBits_t bits) { assert(e && e->alive);return e->bits|=bits; }
static EventBits_t xEventGroupClearBits(EventGroupHandle_t e,EventBits_t bits) { assert(e && e->alive);return e->bits&=~bits; }
static EventBits_t xEventGroupWaitBits(EventGroupHandle_t e,EventBits_t bits,int clear,int all,unsigned wait) {
    assert(e && e->alive && wait==2000 && !clear && all);
    return e->bits & bits;
}
static void vEventGroupDelete(EventGroupHandle_t e) { assert(e && e->alive);e->alive=0; }
static int xQueueSend(QueueHandle_t q,decoderData_t **data,unsigned wait) {
    assert(q && q->alive && wait<=20);
    clock_us+=(int64_t)wait*1000;
    if (q->item) return 0;
    q->item=*data;return pdTRUE;
}
static int xQueueReceive(QueueHandle_t q,decoderData_t **data,unsigned wait) {
    assert(q && q->alive && wait<=20);
    clock_us+=(int64_t)wait*1000;
    if (q->item) {
        *data=q->item;q->item=NULL;
        if (q==decoderTaskQHdl && stop_on_task_receive) events.bits|=DECODER_STOP;
        return pdTRUE;
    }
    if (q==decoderReadQHdl && stop_on_empty_read) events.bits|=DECODER_STOP;
    if (q==decoderTaskQHdl && stop_on_empty_task) events.bits|=DECODER_STOP;
    return 0;
}
static void vQueueDelete(QueueHandle_t q) { assert(q && q->alive && !q->item);q->alive=0; }
static void vSemaphoreDelete(SemaphoreHandle_t s) { (void)s; }
static void free_pcm_chunk(pcm_chunk_message_t *p) {
    if (!p) return;
    if (p->fragment) { free(p->fragment->payload);free(p->fragment); }
    free(p);
}
static void free_flac_data(decoderData_t *d) {
    if (!d) return;
    free_count++;free(d->inData);free_pcm_chunk(d->outData);free(d);
}
static int player_send_snapcast_setting(snapcastSetting_t *s) {
    assert(s);setting_count++;
    test_setting=*s;
    if (stop_on_setting) events.bits|=DECODER_STOP;
    return fail_setting ? 0 : pdPASS;
}
static int player_send_snapcast_format(snapcastSetting_t *s) {
    return player_send_snapcast_setting(s);
}
static void player_get_snapcast_settings(snapcastSetting_t *s) { *s=test_setting; }
static bool player_wait_ready(uint32_t generation,uint32_t timeout) {
    assert(timeout==2000);return generation==test_setting.generation;
}
static bool player_mute_output(void) { muted_count++;return true; }
static void insert_pcm_chunk(pcm_chunk_message_t *p) {
    assert(p);insert_count++;free_pcm_chunk(p);
    if (simulate_read_progress && read_queue.item) {
        free_flac_data(read_queue.item);read_queue.item=NULL;
    }
}
static int allocate_pcm_chunk_memory(pcm_chunk_message_t **p,size_t bytes) {
    if (fail_pcm_alloc) { *p=NULL;return -1; }
    *p=calloc(1,sizeof(**p));assert(*p);
    (*p)->fragment=calloc(1,sizeof(pcm_chunk_fragment_t));assert((*p)->fragment);
    (*p)->fragment->payload=calloc(1,bytes);assert((*p)->fragment->payload);
    (*p)->fragment->size=bytes;(*p)->totalSize=bytes;
    return 0;
}
typedef struct { pcm_chunk_fragment_t *fragment; size_t offset; } pcm_fragment_writer_t;
static bool pcm_fragment_writer_write(pcm_fragment_writer_t *w,const uint8_t *data,size_t n) {
    if (w->offset+n>w->fragment->size) return false;
    memcpy(w->fragment->payload+w->offset,data,n);w->offset+=n;return true;
}
static size_t audio_pcm_i2s_sample_bytes(int bits) { assert(bits==16);return 2; }
static bool audio_pcm_pack_frame(uint8_t *out,size_t cap,int16_t left,int16_t right,int bits) {
    assert(bits==16);if (cap<4) return false;
    memcpy(out,&left,2);memcpy(out+2,&right,2);return true;
}
static int opus_packet_get_nb_samples(const uint8_t *in,uint32_t len,int rate) {
    assert(in && len && rate);return 2;
}
static int opus_decode(void *decoder,const uint8_t *in,uint32_t len,opus_int16 *out,int cap,int fec) {
    assert(decoder && in && len && cap>=2 && !fec);
    out[0]=1;out[1]=2;out[2]=3;out[3]=4;
    if (stop_on_decode) events.bits|=DECODER_STOP;
    return 2;
}
static int audio_hal_set_mute(void *hal,bool mute) { assert(hal && mute);muted_count++;return 0; }
static void esp_restart(void) { restart_count++;longjmp(restart_exit,1); }
static void opus_decoder_destroy(void *d) { free(d); }
static void vTaskDelay(unsigned ticks) { clock_us+=(int64_t)ticks*1000; }
static void vTaskDelete(TaskHandle_t t) { assert(t==NULL);longjmp(task_exit,1); }
static FLAC__StreamDecoder *FLAC__stream_decoder_new(void) { return calloc(1,sizeof(FLAC__StreamDecoder)); }
static int FLAC__stream_decoder_init_stream(FLAC__StreamDecoder *d,...) { assert(d);return 0; }
static int FLAC__stream_decoder_process_until_end_of_stream(FLAC__StreamDecoder *d) {
    if (metadata_failure_case) {
        FLAC__StreamMetadata metadata={.type=FLAC__METADATA_TYPE_STREAMINFO,
            .data.stream_info={.sample_rate=metadata_failure_case==2?0:96000,
                               .channels=2,.bits_per_sample=16,.max_blocksize=1152}};
        metadata_callback(d,&metadata,&test_setting);
        return 0;
    }
    FLAC__byte byte;size_t length=1;
    assert(read_callback(d,&byte,&length,&test_setting)==FLAC__STREAM_DECODER_READ_STATUS_CONTINUE);
    assert(length==1 && flac_stream.input && flac_stream.input_offset==1);
    events.bits|=DECODER_STOP;
    assert(read_callback(d,&byte,&length,&test_setting)==FLAC__STREAM_DECODER_READ_STATUS_ABORT);
    return 0;
}
static int FLAC__stream_decoder_get_state(FLAC__StreamDecoder *d) { (void)d;return FLAC__STREAM_DECODER_ABORTED; }
static void FLAC__stream_decoder_finish(FLAC__StreamDecoder *d) { assert(d);finish_count++; }
static void FLAC__stream_decoder_delete(FLAC__StreamDecoder *d) { free(d); }
static const char *FLAC__StreamDecoderInitStatusString[]={"ok"};
static void *opus_test_malloc(size_t bytes) {
    if (fail_audio_alloc && bytes==8) return NULL;
    return malloc(bytes);
}
static void *metadata_test_malloc(size_t bytes) {
    if (fail_metadata_alloc && bytes==sizeof(decoderData_t)) {
        metadata_oom_count++;return NULL;
    }
    return malloc(bytes);
}
'''
for name in ("decoder_stop_requested", "decoder_send", "drain_decoder_queue",
             "cleanup_decoder_resources", "flac_wire_anchor_push", "read_callback",
             "flac_decoder_task", "flac_handle_decoder_output",
             "flac_drain_decoder_output", "flac_relay_send", "flac_task",
             "opus_decoder_task"):
    if name == "opus_decoder_task":
        source += "\n#define malloc opus_test_malloc\n" + function(name) + "\n#undef malloc\n"
    else:
        source += "\n" + function(name) + "\n"
source += "\n#define malloc metadata_test_malloc\n" + function("metadata_callback") + "\n#undef malloc\n"
source += r'''
static decoderData_t *new_data(int bytes) {
    decoderData_t *d=calloc(1,sizeof(*d));assert(d);
    d->inData=calloc(1,bytes);assert(d->inData);d->bytes=bytes;
    d->generation=1;return d;
}
static decoderData_t *new_pcm(int bytes) {
    decoderData_t *d=calloc(1,sizeof(*d));assert(d);
    assert(allocate_pcm_chunk_memory(&d->outData,bytes)==0);
    d->bytes=bytes;d->generation=d->outData->generation=1;return d;
}
static decoderData_t *new_metadata(void) {
    decoderData_t *d=calloc(1,sizeof(*d));assert(d);
    d->type=SNAPCAST_MESSAGE_CODEC_HEADER;d->generation=1;
    d->sample_rate=96000;d->channels=2;d->bits=16;d->block_frames=2;
    return d;
}
static snapcastSetting_t *new_setting_snapshot(const snapcastSetting_t *setting) {
    snapcastSetting_t *copy=malloc(sizeof(*copy));assert(copy);*copy=*setting;
    return copy;
}
static void reset(void) {
    task_queue=(Queue){.alive=1};read_queue=(Queue){.alive=1};
    write_queue=(Queue){.alive=1};events=(EventGroup){.alive=1};
    decoderTaskQHdl=&task_queue;decoderReadQHdl=&read_queue;
    decoderWriteQHdl=&write_queue;decoderEvents=&events;
    t_flac_decoder_task=dec_task_handle=NULL;decoderWorkerBit=0;
    flacDecoder=NULL;opusDecoder=NULL;clock_us=0;
    free_count=insert_count=setting_count=muted_count=0;
    restart_count=finish_count=0;
    simulate_read_progress=stop_on_empty_read=stop_on_empty_task=stop_on_task_receive=0;
    stop_on_decode=stop_on_setting=fail_setting=0;
    fail_audio_alloc=fail_pcm_alloc=fail_metadata_alloc=metadata_failure_case=metadata_oom_count=0;
}
int main(void) {
    snapcastSetting_t setting={.sr=96000,.ch=2,.bits=16,.generation=1,.buf_ms=1000};
    test_setting=setting;
    reset();
    task_queue.item=new_data(1);
    decoderData_t *pending=new_data(1);
    assert(!decoder_send(&task_queue,&pending));
    assert(clock_us>=2000000 && clock_us<=2020000);
    assert(forward_max_ms>=2000 && forward_max_ms<=2020);
    free_flac_data(pending);
    free_flac_data(task_queue.item);task_queue.item=NULL;
    task_queue.item=new_data(1);pending=new_data(1);
    assert(!decoder_send(&task_queue,&pending));
    assert(forward_wait_ms>=4000 && forward_wait_ms<=4040);
    assert(forward_slow_or_failed==2);
    free_flac_data(pending);
    free_flac_data(task_queue.item);task_queue.item=NULL;

    reset();
    read_queue.item=new_data(1);write_queue.item=new_pcm(4);
    events.bits=DECODER_FORMAT_READY;
    pending=new_data(1);simulate_read_progress=1;
    /* A full relay input queue clears only after the production output drain. */
    assert(flac_relay_send(&pending,&setting));
    assert(insert_count==1 && setting_count==0 && read_queue.item==pending && !write_queue.item);
    free_flac_data(read_queue.item);read_queue.item=NULL;

    reset();
    pending=new_pcm(8);events.bits=DECODER_STOP;
    flac_handle_decoder_output(pending,&setting);
    assert(free_count==1 && !insert_count && !setting_count);

    snapcastSetting_t metadata_setting=setting;
    metadata_setting.sr=metadata_setting.ch=metadata_setting.bits=0;
    metadata_setting.chkInFrames=0;
    reset();
    pending=new_metadata();fail_setting=1;
    flac_handle_decoder_output(pending,&metadata_setting);
    assert(free_count==1 && !insert_count && setting_count==1 &&
           !(events.bits&DECODER_FORMAT_READY));

    metadata_setting.sr=metadata_setting.ch=metadata_setting.bits=0;
    metadata_setting.chkInFrames=0;
    reset();
    pending=new_metadata();stop_on_setting=1;
    flac_handle_decoder_output(pending,&metadata_setting);
    assert(free_count==1 && !insert_count && setting_count==1 &&
           !(events.bits&DECODER_FORMAT_READY));

    metadata_setting.sr=metadata_setting.ch=metadata_setting.bits=0;
    metadata_setting.chkInFrames=0;
    reset();
    pending=new_metadata();
    flac_handle_decoder_output(pending,&metadata_setting);
    assert(free_count==1 && !insert_count && setting_count==1 &&
           (events.bits&DECODER_FORMAT_READY) && metadata_setting.chkInFrames==2);

    reset();
    pending=new_pcm(8);events.bits=DECODER_FORMAT_READY;
    flac_handle_decoder_output(pending,&metadata_setting);
    assert(!free_count && insert_count==1 && !setting_count);

    reset();
    opusDecoder=(void*)1;task_queue.item=new_data(2);stop_on_task_receive=1;
    if (setjmp(task_exit)==0) opus_decoder_task(new_setting_snapshot(&setting));
    assert(!task_queue.item && free_count==1 && !insert_count && (events.bits&DECODER_OPUS_DONE));

    reset();
    opusDecoder=(void*)1;task_queue.item=new_data(2);stop_on_decode=1;
    if (setjmp(task_exit)==0) opus_decoder_task(new_setting_snapshot(&setting));
    assert(!task_queue.item && !insert_count && !setting_count && (events.bits&DECODER_OPUS_DONE));

    reset();
    opusDecoder=(void*)1;task_queue.item=new_data(2);stop_on_setting=1;
    if (setjmp(task_exit)==0) opus_decoder_task(new_setting_snapshot(&setting));
    assert(!task_queue.item && !insert_count && setting_count==1 && (events.bits&DECODER_OPUS_DONE));

    reset();
    opusDecoder=(void*)1;task_queue.item=new_data(2);stop_on_empty_task=1;
    if (setjmp(task_exit)==0) opus_decoder_task(new_setting_snapshot(&setting));
    assert(!task_queue.item && insert_count==1 && setting_count==1 && (events.bits&DECODER_OPUS_DONE));

    reset();
    opusDecoder=(void*)1;task_queue.item=new_data(2);fail_audio_alloc=1;
    if (setjmp(task_exit)==0) opus_decoder_task(new_setting_snapshot(&setting));
    assert(!task_queue.item && !insert_count && muted_count==1);
    assert((events.bits&(DECODER_STOP|DECODER_OPUS_DONE))==
           (DECODER_STOP|DECODER_OPUS_DONE) && clock_us==30000);

    reset();
    opusDecoder=(void*)1;task_queue.item=new_data(2);fail_pcm_alloc=1;
    if (setjmp(task_exit)==0) opus_decoder_task(new_setting_snapshot(&setting));
    assert(!task_queue.item && !insert_count && muted_count==1);
    assert((events.bits&(DECODER_STOP|DECODER_OPUS_DONE))==
           (DECODER_STOP|DECODER_OPUS_DONE));

    reset();
    task_queue.item=new_data(1);read_queue.item=new_data(1);
    dec_task_handle=(void*)1;decoderWorkerBit=DECODER_RELAY_DONE;
    snapcastSetting_t *snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_exit)==0) flac_task(snapshot);
    assert((events.bits&(DECODER_STOP|DECODER_RELAY_DONE))==
           (DECODER_STOP|DECODER_RELAY_DONE));
    assert(clock_us>=2000000 && clock_us<=2040000);
    free_flac_data(read_queue.item);read_queue.item=NULL;

    reset();
    stop_on_empty_read=1;
    FLAC__byte byte;size_t length=1;
    assert(read_callback(NULL,&byte,&length,&test_setting)==FLAC__STREAM_DECODER_READ_STATUS_ABORT);
    assert(clock_us==20000);

    reset();
    read_queue.item=new_data(4);
    t_flac_decoder_task=(void*)1;
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_exit)==0) flac_decoder_task(snapshot);
    assert(free_count==1 && finish_count==1 && !flacDecoder && !flac_stream.input);
    assert(events.bits&DECODER_FLAC_DONE);
    dec_task_handle=(void*)1;decoderWorkerBit=DECODER_RELAY_DONE;
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_exit)==0) flac_task(snapshot);
    assert(events.bits&DECODER_RELAY_DONE);
    cleanup_decoder_resources();
    assert(!decoderEvents && !task_queue.alive && !read_queue.alive && !write_queue.alive);
    assert(!restart_count && !muted_count);

    reset();
    fail_metadata_alloc=metadata_failure_case=1;
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_exit)==0) flac_decoder_task(snapshot);
    assert(metadata_oom_count==1 && flac_stream.failed);
    assert((events.bits&(DECODER_STOP|DECODER_FLAC_DONE))==
           (DECODER_STOP|DECODER_FLAC_DONE));
    assert(!(events.bits&DECODER_FORMAT_READY) && !write_queue.item);
    assert(!flacDecoder && clock_us<2000000);

    reset();
    metadata_failure_case=3;
    write_queue.item=new_pcm(4);
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_exit)==0) flac_decoder_task(snapshot);
    assert(flac_stream.failed && (events.bits&DECODER_STOP));
    assert((events.bits&DECODER_FLAC_DONE) && !(events.bits&DECODER_FORMAT_READY));
    assert(clock_us>=2000000 && clock_us<=2020000);
    free_flac_data(write_queue.item);write_queue.item=NULL;

    reset();
    metadata_failure_case=2;
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_exit)==0) flac_decoder_task(snapshot);
    assert(!metadata_oom_count && flac_stream.failed);
    assert((events.bits&(DECODER_STOP|DECODER_FLAC_DONE))==
           (DECODER_STOP|DECODER_FLAC_DONE));
    assert(!(events.bits&DECODER_FORMAT_READY) && !write_queue.item);
    assert(!flacDecoder && clock_us<2000000);

    reset();
    dec_task_handle=(void*)1;decoderWorkerBit=DECODER_OPUS_DONE;
    events.bits=DECODER_OPUS_DONE;
    opusDecoder=malloc(1);assert(opusDecoder);
    cleanup_decoder_resources();
    assert(!opusDecoder && !decoderEvents && !restart_count);

    reset();
    t_flac_decoder_task=(void*)1;dec_task_handle=(void*)1;
    decoderWorkerBit=DECODER_RELAY_DONE;
    flacDecoder=FLAC__stream_decoder_new();
    read_queue.item=new_data(4);
    if (setjmp(restart_exit)==0) cleanup_decoder_resources();
    assert(restart_count==1 && muted_count==1);
    assert(flacDecoder && read_queue.alive && read_queue.item && decoderEvents);
    assert(free_count==0 && finish_count==0);
    free_flac_data(read_queue.item);read_queue.item=NULL;
    FLAC__stream_decoder_delete(flacDecoder);flacDecoder=NULL;
    puts("decoder queues: full read/write, FLAC output, Opus stop, 2s timeout, held input and ACK passed");
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="decoder-stop-audit-") as temporary:
    cfile = Path(temporary) / "stop.c"
    binary = Path(temporary) / "stop"
    cfile.write_text(source)
    subprocess.run(["cc", "-std=c11", "-O0", "-fsanitize=address,undefined",
                    str(cfile), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True, timeout=15)
