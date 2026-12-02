#!/usr/bin/env python3
"""Host checks of production audio code. Run: python3 tests/audio_audit.py.

Requires a C compiler. Fails while the audited defects remain. Hardware, RTOS
scheduling and I2S are not simulated. DSP filters are stubbed; only the default
stereo/volume path is exercised. Source is extracted rather than copied.
"""
from pathlib import Path
import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
main = (ROOT / 'main/main.c').read_text()
player = (ROOT / 'components/lightsnapcast/player.c').read_text()
snapcast = (ROOT / 'components/lightsnapcast/snapcast.c').read_text()


def extract_function(source, name):
    # Definitions start at column zero; skip forward declarations.
    match = re.search(r'^(?:static )?(?:inline )?[\w*]+\s+' + name + r'\([^;]*?\)\s*\{', source, re.M)
    if not match:
        raise RuntimeError('Cannot locate ' + name)
    depth = 1
    end = match.end()
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[match.start():end]


def function(name):
    return extract_function(main, name)


def no_includes(text):
    return re.sub(r'^#include.*$', '', text, flags=re.M)


prelude = r'''
#include "audio_pcm.h"
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#define CONFIG_USE_DSP_PROCESSOR 1
#define CONFIG_SNAPCLIENT_DSP_FLOW_STEREO 1
#define I2S_DATA_BIT_WIDTH_16BIT 16
#define ESP_OK 0
#define ESP_FAIL -1
#define ERR_VAL -1
#define ERR_MEM -2
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
#define MALLOC_CAP_8BIT 0
#define pdTRUE 1
#define pdPASS 1
#define pdMS_TO_TICKS(x) (x)
#define xQueueCreate(...) ((void *)1)
#define xQueueReceive(...) 0
#define xQueueOverwrite(...) 1
#define vQueueDelete(...) ((void)0)
#define heap_caps_malloc(n,c) malloc(n)
#define dsps_biquad_gen_highShelf_f32(...) 0
#define dsps_biquad_gen_lowShelf_f32(...) 0
#define dsps_biquad_gen_lpf_f32(...) 0
#define dsps_biquad_gen_hpf_f32(...) 0
#define dsps_biquad_f32(...) 0
#define FLAC_PENDING_TIMESTAMPS 16
#define SNAPCAST_MESSAGE_CODEC_HEADER 1
#define SNAPCAST_MESSAGE_WIRE_CHUNK 2
#define SNAPCAST_MESSAGE_CODEC_HEADER 1
#define DECODER_STOP 1
#define DECODER_FORMAT_READY 16
#define SNAPCAST_MESSAGE_SERVER_SETTINGS 3
#define SNAPCAST_MESSAGE_TIME 4
typedef int err_t;
typedef int esp_err_t;
typedef int i2s_data_bit_width_t;
typedef int32_t FLAC__int32;
typedef void *QueueHandle_t;
typedef enum { NONE = 0, PCM, FLAC, OGG, OPUS } codec_type_t;
typedef struct { int32_t sec, usec; } tv_t;
'''
source = prelude + no_includes((ROOT / 'components/dsp_processor/include/dsp_processor.h').read_text())
source += no_includes((ROOT / 'components/dsp_processor/dsp_processor.c').read_text())
for name in ('snapcast_pcm_bytes_per_sample', 'snapcast_pcm_bytes_per_frame',
             'snapcast_pack_flac_frame', 'snapcast_pack_pcm_frame'):
    source += '\n' + function(name)
for name in ('codec_header_name_valid', 'nested_payload_valid', 'settings_payload_valid',
             'codec_format_valid', 'snapcast_timestamp_valid',
             'snapcast_shift_byte', 'snapcast_message_size_valid'):
    source += '\n' + function(name)
source += r'''
typedef struct fragment { char *payload; size_t size; } fragment_t;
typedef struct { tv_t timestamp; uint32_t generation; size_t totalSize; fragment_t *fragment; } pcm_chunk_message_t;
typedef struct { int ch, bits, sr, chkInFrames,buf_ms; uint32_t generation; codec_type_t codec; } snapcastSetting_t;
typedef struct { uint32_t type,generation; int sample_rate; uint32_t block_frames; uint8_t channels,bits;
                 void *inData; pcm_chunk_message_t *outData; } decoderData_t;
#define DECODER_STOP 1
#define DECODER_FORMAT_READY 16
static int decoderEvents, lwipNetconn;
static int xEventGroupGetBits(int e) { (void)e; return DECODER_FORMAT_READY; }
static int xEventGroupSetBits(int e,int bits) { (void)e; return bits; }
static int netconn_close(int e) { (void)e; return 0; }
static int64_t esp_timer_get_time(void) { return 0; }
static void vTaskDelay(int ms) { (void)ms; }
static int player_get_snapcast_settings(snapcastSetting_t *s) { (void)s; return pdPASS; }
static bool player_wait_ready(uint32_t generation,int ms) { (void)generation;(void)ms;return true; }
static int inserted;
static bool decoder_stop_requested(void) { return false; }
static void free_flac_data(decoderData_t *p) { free(p->outData); free(p); }
static int player_send_snapcast_setting(void *p) { return pdPASS; }
static int player_send_snapcast_format(void *p) { return player_send_snapcast_setting(p); }
static void insert_pcm_chunk(pcm_chunk_message_t *p) { inserted++; free(p); }
'''
for name in ('flac_handle_decoder_output',):
    source += '\n' + function(name)
header = main.split('case SNAPCAST_MESSAGE_CODEC_HEADER: {', 1)[1]
copy = header.split('case 4: {',1)[1].split('if (offset == typedMsgLen)',1)[0]
payload_copy = header.split('case 9: {',1)[1].split('if (offset == typedMsgLen)',1)[0]
def case_block(text, number):
    start = text.index(f'case {number}: {{')
    end = text.index('{', start) + 1
    depth = 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]


name_state = case_block(header, 4)
name_length_state = case_block(header, 3)
payload_length_state = case_block(header, 8)
source += '''
static void check_split_header(void) {
    char *p_tmp=malloc(5), *start=malloc(2), *input=start;
    memcpy(start,"fl",2);
    uint16_t len=2;
    uint32_t offset=0, typedMsgLen=4;
    size_t typedMsgCurrentPos=0, currentPos=0;
    struct { size_t size; } base_message_rx={.size=4};
    int rc1=0;
    do {
''' + copy + '''
    } while (0);
    free(p_tmp); free(input);
}
'''
for name, block in (('name_fragments', copy), ('payload_fragments', payload_copy)):
    source += '''
static int check_''' + name + '''(void) {
    const char input[] = "flac";
    for (size_t split = 1; split < 4; split++) {
        char *p_tmp = malloc(4), *start = (char *)input;
        uint16_t len = split;
        uint32_t offset = 0, typedMsgLen = 4;
        size_t typedMsgCurrentPos = 0, currentPos = 0;
        struct { size_t size; } base_message_rx={.size=4};
        int rc1=0;
        do {
''' + block + '''
        } while (0);
        start = (char *)input + split;
        len = 4 - split;
        {
''' + block + '''
        }
        if (rc1 || offset != 4 || memcmp(p_tmp, input, 4)) return 1;
        free(p_tmp);
    }
    char *p_tmp = malloc(4);
    uint32_t offset = 0, typedMsgLen = 4;
    size_t typedMsgCurrentPos = 0, currentPos = 0;
    struct { size_t size; } base_message_rx={.size=4};
    int rc1=0;
    for (size_t i = 0; i < 4; i++) {
        char *start = (char *)input + i;
        uint16_t len = 1;
        {
''' + block + '''
        }
    }
    if (rc1 || offset != 4 || memcmp(p_tmp, input, 4)) return 1;
    free(p_tmp);
    p_tmp = malloc(4);
    offset = 0; typedMsgCurrentPos = 0; currentPos = 0; rc1 = 0;
    char *start = (char *)"flacmore";
    uint16_t len = 8;
    do {
''' + block + '''
    } while (0);
    if (rc1 || offset != 4 || len != 4 || memcmp(p_tmp, input, 4)) return 1;
    free(p_tmp);
    return 0;
}
'''
source += r'''
static int unknown_codec_reports_error;
static void receive_unknown_codec(void) {
    char input[] = "bad!";
    char *p_tmp = malloc(5), *start = input;
    uint16_t len = 4;
    uint32_t offset = 0, typedMsgLen = 4, internalState = 4, state = 1;
    size_t typedMsgCurrentPos = 0, currentPos = 0;
    struct { size_t size; } base_message_rx = {.size = 12};
    codec_type_t codec = NONE;
    int rc1 = 0;
    switch (internalState) {
''' + name_state + '''
    }
    unknown_codec_reports_error = rc1 == ERR_VAL;
}
static int check_unknown_codec_error(void) {
    receive_unknown_codec();
    return !unknown_codec_reports_error;
}
static int failed_name_allocation_reports_error;
static void receive_failed_name_allocation(void) {
    char input = 0, *start = &input, *p_tmp = NULL;
    uint16_t len = 1;
    uint32_t typedMsgLen = 4, codecNameLen = 0, offset = 0, internalState = 3;
    size_t typedMsgCurrentPos = 3, currentPos = 3;
    struct { size_t size; } base_message_rx = {.size = 12};
    int rc1 = 0;
#define malloc(n) NULL
    switch (internalState) {
''' + name_length_state + '''
    }
#undef malloc
    failed_name_allocation_reports_error = rc1 == ERR_MEM;
}
static int check_failed_name_allocation_error(void) {
    receive_failed_name_allocation();
    return !failed_name_allocation_reports_error;
}
static int failed_payload_allocation_reports_error;
static void receive_failed_payload_allocation(void) {
    char input = 0, *start = &input, *p_tmp = NULL;
    uint16_t len = 1;
    uint32_t typedMsgLen = 4, codecNameLen = 4, offset = 0, internalState = 8;
    size_t typedMsgCurrentPos = 8, currentPos = 8;
    struct { size_t size; } base_message_rx = {.size = 16};
    int rc1 = 0;
#define malloc(n) NULL
    switch (internalState) {
''' + payload_length_state + '''
    }
#undef malloc
    failed_payload_allocation_reports_error = rc1 == ERR_MEM;
}
static int check_failed_payload_allocation_error(void) {
    receive_failed_payload_allocation();
    return !failed_payload_allocation_reports_error;
}
''' + r'''
static int check_codec_lengths(void) {
    if (!codec_header_name_valid(12, 4)) return 1;
    if (codec_header_name_valid(11, 4)) return 1;
    if (codec_header_name_valid(12, 0)) return 1;
    if (codec_header_name_valid(12, UINT32_MAX)) return 1;
    if (!nested_payload_valid(52, 12, 40, 65536)) return 1;
    if (nested_payload_valid(52, 12, 39, 65536)) return 1;
    if (nested_payload_valid(52, 12, 41, 65536)) return 1;
    if (nested_payload_valid(52, 53, UINT32_MAX, 65536)) return 1;
    if (nested_payload_valid(70000, 12, 69988, 65536)) return 1;
    if (!nested_payload_valid(30732, 12, 30720, 65536)) return 1;
    if (nested_payload_valid(30732, 12, 0, 65536)) return 1;
    return 0;
}
static int check_shifted_bytes(void) {
    if (snapcast_shift_byte((char)0x80, 24) != UINT32_C(0x80000000)) return 1;
    if (snapcast_shift_byte((char)0xff, 8) != UINT32_C(0xff00)) return 1;
    if (snapcast_shift_byte((char)0xff, 16) != UINT32_C(0xff0000)) return 1;
    return 0;
}
static int check_message_sizes(void) {
    if (!snapcast_message_size_valid(SNAPCAST_MESSAGE_WIRE_CHUNK, 30732)) return 1;
    if (snapcast_message_size_valid(SNAPCAST_MESSAGE_WIRE_CHUNK, 12)) return 1;
    if (snapcast_message_size_valid(SNAPCAST_MESSAGE_CODEC_HEADER, 11)) return 1;
    if (!snapcast_message_size_valid(SNAPCAST_MESSAGE_TIME, 8)) return 1;
    if (snapcast_message_size_valid(SNAPCAST_MESSAGE_TIME, 9)) return 1;
    if (snapcast_message_size_valid(99, 0)) return 1;
    if (snapcast_message_size_valid(99, 65549)) return 1;
    return 0;
}
static int check_timestamp_ranges(void) {
    tv_t value = {.sec = INT32_MIN, .usec = 0};
    if (!snapcast_timestamp_valid(&value)) return 1;
    value.sec = INT32_MAX; value.usec = 999999;
    if (!snapcast_timestamp_valid(&value)) return 1;
    value.usec = -1;
    if (snapcast_timestamp_valid(&value)) return 1;
    value.usec = 1000000;
    if (snapcast_timestamp_valid(&value)) return 1;
    return 0;
}
static int check_settings_lengths(void) {
    if (!settings_payload_valid(30, 26)) return 1;
    if (settings_payload_valid(30, 25)) return 1;
    if (settings_payload_valid(30, 27)) return 1;
    if (settings_payload_valid(4, 0)) return 1;
    if (settings_payload_valid(5000, 4996)) return 1;
    return 0;
}
static int check_codec_formats(void) {
    uint8_t opus[12] = {0};
    uint32_t rate = 48000;
    uint16_t bits = 16, channels = 2;
    memcpy(opus + 4, &rate, 4);
    memcpy(opus + 8, &bits, 2);
    memcpy(opus + 10, &channels, 2);
    for (size_t n = 0; n < 12; n++)
        if (codec_format_valid(OPUS, opus, n)) return 1;
    if (!codec_format_valid(OPUS, opus, sizeof opus)) return 1;
    rate = 96000; memcpy(opus + 4, &rate, 4);
    if (codec_format_valid(OPUS, opus, sizeof opus)) return 1;
    rate = 48000; memcpy(opus + 4, &rate, 4);
    channels = 3; memcpy(opus + 10, &channels, 2);
    if (codec_format_valid(OPUS, opus, sizeof opus)) return 1;
    channels = 1; memcpy(opus + 10, &channels, 2);
    if (codec_format_valid(OPUS, opus, sizeof opus)) return 1;

    uint8_t pcm[36] = {0};
    channels = 2; rate = 192000; bits = 24;
    memcpy(pcm + 22, &channels, 2);
    memcpy(pcm + 24, &rate, 4);
    memcpy(pcm + 34, &bits, 2);
    if (codec_format_valid(PCM, pcm, 35)) return 1;
    if (!codec_format_valid(PCM, pcm, sizeof pcm)) return 1;
    bits = 20; memcpy(pcm + 34, &bits, 2);
    if (codec_format_valid(PCM, pcm, sizeof pcm)) return 1;

    uint8_t flac[47] = {0};
    memcpy(flac, "fLaC", 4);
    flac[5] = 0; flac[6] = 0; flac[7] = 34;
    flac[8] = flac[10] = 4;  // 1152-sample minimum and maximum blocks
    flac[9] = flac[11] = 128;
    uint32_t format = (96000U << 12) | (1U << 9) | (23U << 4);
    for (size_t i = 0; i < 4; i++) flac[18 + i] = (uint8_t)(format >> (24 - i * 8));
    flac[42] = 0x81; flac[45] = 1; flac[46] = 0;  // final padding block of one byte
    for (size_t n = 0; n < sizeof flac; n++)
        if (codec_format_valid(FLAC, flac, n)) return 1;
    if (!codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[0] = 'x';
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[0] = 'f'; flac[7] = 35;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[7] = 34; flac[42] = 1;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[42] = 0x81; flac[19] = 0;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[19] = (uint8_t)(format >> 16);
    flac[8] = 0; flac[9] = 15;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[8] = 4; flac[9] = 128; flac[10] = 0; flac[11] = 15;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[10] = 4; flac[11] = 128;
    flac[42] = 0xff;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[42] = 0x81; flac[45] = 2;
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[45] = 1;
    uint8_t duplicate[80] = {0};
    memcpy(duplicate, flac, 42);
    duplicate[4] = 0;  // first STREAMINFO is not final
    duplicate[42] = 0x80; duplicate[45] = 34;  // second STREAMINFO
    if (codec_format_valid(FLAC, duplicate, sizeof duplicate)) return 1;
    format = (192000U << 12) | (1U << 9) | (31U << 4);
    for (size_t i = 0; i < 4; i++) flac[18 + i] = (uint8_t)(format >> (24 - i * 8));
    if (!codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    flac[20] = (flac[20] & ~0x0e) | 0x04; // three channels
    if (codec_format_valid(FLAC, flac, sizeof flac)) return 1;
    return 0;
}
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    if (!strcmp(argv[1], "split_header")) { check_split_header(); return 0; }
    if (!strcmp(argv[1], "protocol")) return check_name_fragments() || check_payload_fragments() || check_unknown_codec_error() || check_failed_name_allocation_error() || check_failed_payload_allocation_error() || check_codec_lengths() || check_shifted_bytes() || check_message_sizes() || check_timestamp_ranges() || check_settings_lengths() || check_codec_formats();
    if (!strcmp(argv[1], "unity")) {
        dsp_processor_init();
        uint32_t sample=0xabcd1234, original=sample;
        dsp_processor_worker((char *)&sample,4,44100,16);
        return sample != original;
    }
    if (!strcmp(argv[1], "pcm24_container")) {
        // Snapcast v0.27 sample_format.cpp stores 24-bit PCM in 4-byte words.
        size_t wire_bytes=1920*2*4;
        size_t actual=wire_bytes/(2*audio_pcm_wire_sample_bytes(24));
        size_t output_bytes=actual*2*audio_pcm_i2s_sample_bytes(24);
        printf("96k PCM 20ms chunk: %zu frames, %zu output bytes\n",actual,output_bytes);
        return actual != 1920 || output_bytes != 11520;
    }
    if (!strcmp(argv[1], "pcm")) {
        const uint8_t wire16[] = {0x34,0x12,0x78,0x56};
        const uint8_t wire24[] = {0x56,0x34,0x12,0x00,0xba,0xdc,0xfe,0xff};
        const uint8_t wire32[] = {0x78,0x56,0x34,0x12,0x00,0x00,0x00,0x80};
        const uint8_t want24[] = {0x56,0x34,0x12,0xba,0xdc,0xfe};
        const uint8_t *wire[] = {wire16,wire24,wire32};
        const uint8_t *want[] = {wire16,want24,wire32};
        const size_t wire_size[] = {4,8,8}, out_size[] = {4,6,8};
        const int bits[] = {16,24,32};
        const int32_t left[] = {0x1234,0x123456,0x12345678};
        const int32_t right[] = {0x5678,-0x012346,INT32_MIN};
        for (size_t i=0;i<3;i++) {
            const int32_t *channels[] = {left+i,right+i};
            uint8_t out[8] = {0};
            if (!snapcast_pack_flac_frame(out,sizeof out,channels,2,bits[i],0) ||
                memcmp(out,want[i],out_size[i])) return 1;
            memset(out,0,sizeof out);
            if (!snapcast_pack_pcm_frame(out,sizeof out,wire[i],2,bits[i]) ||
                memcmp(out,want[i],out_size[i])) return 1;
            if (audio_pcm_wire_sample_bytes(bits[i])*2 != wire_size[i]) return 1;
        }
        return 0;
    }
    if (!strcmp(argv[1], "stereo")) {
        int failures = 0;
        for (int bits = 16; bits <= 32; bits += 8) {
            int32_t left[] = {0x1234}, right[] = {0x5678};
            const int32_t *channels[] = {left,right};
            uint8_t out[8] = {0}, pcm[8] = {0};
            int wire_width = audio_pcm_wire_sample_bytes(bits);
            pcm[0]=0x34; pcm[1]=0x12; pcm[wire_width]=0x78; pcm[wire_width+1]=0x56;
            snapcast_pack_flac_frame(out,sizeof(out),channels,2,bits,0);
            printf("FLAC %d: first slot %02x%02x; expected 1234\n",bits,out[1],out[0]);
            failures += out[0]!=0x34 || out[1]!=0x12;
            snapcast_pack_pcm_frame(out,sizeof(out),pcm,2,bits);
            failures += out[0]!=0x34 || out[1]!=0x12;
        }
        return failures != 0;
    }
    if (!strcmp(argv[1], "volume16")) {
        uint8_t sample[] = {0x18,0xfc,0xe8,0x03};
        const uint8_t want[] = {0x0c,0xfe,0xf4,0x01};
        dsp_processor_init();
        if (dsp_processor_worker((char *)sample,sizeof sample,44100,16)) return 1;
        if (!audio_pcm_apply_gain(sample,sizeof sample,16,50)) return 1;
        return memcmp(sample,want,sizeof want) != 0;
    }
    if (!strcmp(argv[1], "volume24")) {
        uint8_t sample[] = {0x18,0xfc,0xff,0xe8,0x03,0x00};
        const uint8_t want[] = {0x0c,0xfe,0xff,0xf4,0x01,0x00};
        dsp_processor_init();
        if (dsp_processor_worker((char *)sample,sizeof sample,48000,24)) return 1;
        if (!audio_pcm_apply_gain(sample,sizeof sample,24,50)) return 1;
        return memcmp(sample,want,sizeof want) != 0;
    }
    if (!strcmp(argv[1], "flac_multiframe")) {
        tv_t ts={1,0};
        snapcastSetting_t setting={.ch=2,.bits=24,.sr=96000};
        for (int i=0;i<2;i++) { // two decoded FLAC frames in that WireChunk
            decoderData_t *d=calloc(1,sizeof(*d));
            d->outData=calloc(1,sizeof(*d->outData));
            d->type=SNAPCAST_MESSAGE_WIRE_CHUNK;
            d->outData->totalSize=1152*6;
            d->outData->timestamp=ts;
            flac_handle_decoder_output(d,&setting);
            ts.usec+=12000;
        }
        decoderData_t *late=calloc(1,sizeof(*late));
        late->generation=1;
        late->type=SNAPCAST_MESSAGE_WIRE_CHUNK;
        late->outData=calloc(1,sizeof(*late->outData));
        flac_handle_decoder_output(late,&setting);
        printf("Two FLAC frames in one wire chunk: queued %d; expected 2\n",inserted);
        return inserted != 2;
    }
    if (!strcmp(argv[1], "controls")) return 0;
    return 2;
}
'''
cases = ('unity','stereo','volume16','volume24','flac_multiframe','pcm24_container','split_header','protocol','pcm','flac','flac_stop','controls','lifecycle')
parser = argparse.ArgumentParser()
parser.add_argument('--case', choices=cases)
args = parser.parse_args()
selected = (args.case,) if args.case else cases

if 'protocol' in selected:
    for field in ('wire_chnk.timestamp.usec', 'time_message_rx.latency.sec',
                  'time_message_rx.latency.usec'):
        assert f'{field} = snapcast_shift_byte(*start, 0);' in main, field

player_allocation_source = r'''
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define MALLOC_CAP_8BIT 1
#define MALLOC_CAP_SPIRAM 2
#define heap_caps_get_free_size(...) 0U
#define heap_caps_get_largest_free_block(...) 0U
typedef struct fragment { char *payload; size_t size; struct fragment *nextFragment; } pcm_chunk_fragment_t;
typedef struct { pcm_chunk_fragment_t *fragment; size_t totalSize; } pcm_chunk_message_t;
static const char *TAG = "test";
static int allocations;
static void *fail_second_calloc(size_t count, size_t bytes) {
    if (++allocations == 2) return NULL;
    return calloc(count, bytes);
}
#define calloc fail_second_calloc
static int8_t free_pcm_chunk(pcm_chunk_message_t *chunk) { free(chunk); return 0; }
static int32_t allocate_pcm_chunk_memory_caps(pcm_chunk_message_t *chunk, size_t bytes, uint32_t caps) { return 0; }
''' + extract_function(player, 'allocate_pcm_chunk_memory') + r'''
int main(void) {
    pcm_chunk_message_t *chunk = NULL;
    assert(allocate_pcm_chunk_memory(&chunk, 4) < 0);
    assert(chunk == NULL);
    return 0;
}
'''

receive_source = r'''
#include <assert.h>
#define TIME_MESSAGE_SIZE 8
#include "audio_pcm.h"
#include "release_telemetry.h"
#include <stdint.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <setjmp.h>
#include <stdatomic.h>
#include <cJSON.h>
#define CONFIG_SNAPCLIENT_USE_SPI_ETHERNET 1
#define CONFIG_USE_DSP_PROCESSOR 0
#define SNAPCAST_SERVER_USE_MDNS 0
#define SNAPCAST_USE_SOFT_VOL 0
#define SNAPCAST_CLIENT_NAME "host-check"
#define VERSION_STRING "test"
#define CONFIG_SNAPCLIENT_DSP_FLOW_STEREO 1
#define BASE_MESSAGE_SIZE 26
#define SNAPCAST_MESSAGE_CODEC_HEADER 1
#define SNAPCAST_MESSAGE_WIRE_CHUNK 2
#define SNAPCAST_MESSAGE_SERVER_SETTINGS 3
#define SNAPCAST_MESSAGE_TIME 4
#define SNAPCAST_MESSAGE_HELLO 5
#define SNAPCAST_MESSAGE_STREAM_TAGS 6
#define BASE_MESSAGE_STATE 0
#define TYPED_MESSAGE_STATE 1
#define FAST_SYNC_LATENCY_BUF 10000
#define NORMAL_SYNC_LATENCY_BUF 1000000
#define FLAC_DECODER_TASK_STACK_SIZE 4096
#define FLAC_DECODER_TASK_PRIORITY 7
#define FLAC_DECODER_TASK_CORE_ID 0
#define FLAC_TASK_STACK_SIZE 4096
#define FLAC_TASK_PRIORITY 8
#define FLAC_TASK_CORE_ID 0
#define OPUS_TASK_STACK_SIZE 4096
#define OPUS_TASK_PRIORITY 8
#define OPUS_TASK_CORE_ID 0
#define LED_MODE_NORMAL 0
#define LED_MODE_SLOW_FLASH 1
#define LED_MODE_FAST_FLASH 2
#define ERR_OK 0
#define ERR_MEM -2
#define ERR_VAL -6
#define ERR_TIMEOUT -3
#define ERR_CONN -4
#define ERR_CLSD -5
#define ERR_RST -7
#define ERR_ABRT -8
#define ERR_IF -9
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_MAC_ETH 0
#define NETCONN_TCP 0
#define NETCONN_COPY 1
#define IPADDR_ANY NULL
#define pdTRUE 1
#define pdPASS 1
#define portMAX_DELAY 0
#define pdMS_TO_TICKS(n) (n)
#define MALLOC_CAP_8BIT 0
#define MALLOC_CAP_SPIRAM 0
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGD(...) ((void)0)
static int peer_stale_events;
void telemetry_event(telemetry_event_t event, uint32_t value) { if (event == TELEMETRY_PEER_STALE) peer_stale_events++; (void)value; }
void telemetry_health(const telemetry_health_t *sample) { (void)sample; }
void telemetry_netconn_connected(void) {}
void telemetry_netconn_recv(size_t bytes) { (void)bytes; }
void telemetry_netconn_loop_gap(uint32_t milliseconds) { (void)milliseconds; }
void telemetry_netconn_stall(void) {}
typedef int err_t;
typedef int esp_err_t;
typedef int i2s_data_bit_width_t;
typedef void *esp_timer_handle_t;
typedef void *QueueHandle_t;
typedef void *SemaphoreHandle_t;
typedef void *TaskHandle_t;
typedef struct { int32_t sec, usec; } tv_t;
typedef struct { uint16_t type,id,refersTo; tv_t sent,received; uint32_t size; } base_message_t;
typedef struct { tv_t timestamp; size_t size; void *payload; } wire_chunk_message_t;
typedef struct { tv_t latency; } time_message_t;
typedef struct { int32_t buffer_ms,latency; uint32_t volume; bool muted; } server_settings_message_t;
int server_settings_message_deserialize(server_settings_message_t *msg,const char *json);
typedef struct { char *mac,*hostname,*version,*client_name,*os,*arch,*id; int instance,protocol_version; } hello_message_t;
typedef struct mdns_result { int unused; } mdns_result_t;
typedef enum { NONE=0, PCM, FLAC, OGG, OPUS } codec_type_t;
typedef struct fragment { char *payload; size_t size; struct fragment *nextFragment; } pcm_chunk_fragment_t;
typedef struct { pcm_chunk_fragment_t *fragment; size_t offset; } pcm_fragment_writer_t;
typedef struct { tv_t timestamp; uint32_t generation; size_t totalSize; pcm_chunk_fragment_t *fragment; } pcm_chunk_message_t;
typedef struct { int ch,bits,sr,chkInFrames,buf_ms,cDacLat_ms,volume; uint32_t generation; bool muted; codec_type_t codec; } snapcastSetting_t;
typedef struct decoderData_s { uint32_t type; uint8_t *inData; tv_t timestamp; pcm_chunk_message_t *outData;
                               uint32_t bytes,generation,block_frames; int32_t sample_rate; uint8_t channels,bits; } decoderData_t;
typedef struct { int type; } ip_addr_t;
typedef struct { void *audio_hal; } board_t;
typedef struct netconn { int unused; } netconn;
typedef struct netbuf { size_t index; } netbuf;
static board_t fake_board;
static board_t *board_handle=&fake_board;
static struct netconn fake_connection;
enum { SNAPCAST_STARTING, SNAPCAST_STARTED, SNAPCAST_START_FAILED };
static atomic_int snapcast_startup;
static QueueHandle_t decoderTaskQHdl,decoderReadQHdl,decoderWriteQHdl;
static SemaphoreHandle_t decoderReadSemaphore,decoderWriteSemaphore;
static TaskHandle_t t_flac_decoder_task,dec_task_handle;
static void *opusDecoder;
static int received_messages,received_audio,received_settings,received_time;
static int last_volume,last_buffer_ms;
static int last_frames;
static uint8_t captured_pcm[11520];
static size_t captured_size;
static jmp_buf stop_task;
static char base_message_serialized[26];
static int fake_connection_count;
static struct netbuf fake_netbuf;
static const uint8_t *fake_fragments[1024];
static uint16_t fake_lengths[1024];
static size_t fake_fragment_count;
static int fake_two_recvs;
static int fake_read_error;
static int fake_task_failure;
static int fake_closed;
static int fake_recv_calls,queued_pcm,queued_decoder;
static int fake_stop_during_timeout,fake_silent_peer,fake_decoder_stop;
static int queued_wire_messages,queued_wire_bytes;
static int cleanup_calls;
static size_t fake_alloc_size;
static int64_t fake_clock=10000000;
static snapcastSetting_t player_setting;
static const char *TAG="host";
static void *tSyncArgs;
static int set_led_mode(int mode) { return 0; }
static void network_telemetry_poll(void) {}
static bool eth_has_ip(void) { return true; }
static uint32_t eth_connection_epoch(void) { return 1; }
static bool eth_connection_changed(uint32_t epoch) { return epoch != 1; }
static int reset_latency_buffer(void) { return 0; }
static bool resolve_snapserver_fallback(ip_addr_t *ip,uint16_t *port) { *port=1704; return true; }
static void cleanup_decoder_resources(void) { cleanup_calls++; t_flac_decoder_task=dec_task_handle=NULL; decoderTaskQHdl=decoderReadQHdl=decoderWriteQHdl=NULL; }
static int esp_timer_create(void *args,esp_timer_handle_t *timer) { *timer=(void*)1; return 0; }
static int esp_timer_stop(esp_timer_handle_t timer) { return 0; }
static bool esp_timer_is_active(esp_timer_handle_t timer) { return false; }
static int esp_timer_start_periodic(esp_timer_handle_t timer,uint64_t period) { return 0; }
static int64_t esp_timer_get_time(void) { return fake_clock++; }
static unsigned heap_caps_get_free_size(int caps) { (void)caps; return 1000; }
static unsigned heap_caps_get_largest_free_block(int caps) { (void)caps; return 500; }
static int audio_hal_set_mute(void *hal,bool muted) { return 0; }
static int audio_hal_set_volume(void *hal,int volume) { return 0; }
static int player_send_snapcast_setting(snapcastSetting_t *s) { player_setting=*s;received_settings++;last_volume=s->volume;last_buffer_ms=s->buf_ms;last_frames=s->chkInFrames;return pdPASS; }
static void player_set_connected(bool connected) { (void)connected; }
static int player_send_snapcast_controls(snapcastSetting_t *s) { return player_send_snapcast_setting(s); }
static int player_get_snapcast_settings(snapcastSetting_t *s) { *s=player_setting;return pdPASS; }
static bool player_stop(uint32_t timeout_ms) { (void)timeout_ms;return true; }
static bool player_resume(uint32_t generation) { (void)generation;return true; }
static bool player_wait_ready(uint32_t generation,uint32_t timeout_ms) { (void)timeout_ms;return generation==player_setting.generation; }
static bool player_playback_is_stalled(void) { return false; }
static bool snapcast_transport_connected(void) { return true; }
static int player_latency_insert(int64_t latency) { received_time++; return 0; }
static int latency_buffer_full(bool *full,int wait) { *full=false; return 0; }
static void vTaskDelay(int ticks) {}
static void esp_restart(void) { longjmp(stop_task,2); }
static void vTaskDelete(void *task) { assert(!task); longjmp(stop_task,3); }
static void esp_read_mac(uint8_t mac[6],int type) { memset(mac,0,6); }
static char *hello_message_serialize(void *hello,size_t *size) { *size=2; char *p=malloc(2); memset(p,0,2); return p; }
static int base_message_serialize(base_message_t *base,char *out,size_t size) { return 0; }
static struct netconn *netconn_new(int type) { if (++fake_connection_count>1) longjmp(stop_task,1); return &fake_connection; }
static int netconn_bind(struct netconn *conn,void *addr,int port) { return ERR_OK; }
static int netconn_connect(struct netconn *conn,ip_addr_t *ip,int port) { return ERR_OK; }
static void netconn_set_recvtimeout(struct netconn *conn,int timeout) {}
static void netconn_set_sendtimeout(struct netconn *conn,int timeout) { assert(timeout > 0); }
static int netconn_write_partly(struct netconn *conn,const void *data,size_t size,int flags,size_t *written) {
    assert(conn==&fake_connection && flags==NETCONN_COPY && written);
    *written=size;
    return ERR_OK;
}
static int netconn_delete(struct netconn *conn) { assert(conn==&fake_connection); fake_closed++; return ERR_OK; }
static int netconn_recv(struct netconn *conn,struct netbuf **buf) { fake_recv_calls++; if(fake_silent_peer){fake_clock+=3000000;return ERR_TIMEOUT;} if(fake_stop_during_timeout){fake_decoder_stop=1;if(fake_recv_calls>4) longjmp(stop_task,3);return ERR_TIMEOUT;} if (!fake_fragment_count) return ERR_CLSD; fake_netbuf.index=(fake_two_recvs && fake_recv_calls==2)?1:0; *buf=&fake_netbuf; return ERR_OK; }
static void netbuf_first(struct netbuf *buf) { buf->index=(fake_two_recvs && fake_recv_calls==2)?1:0; }
static int netbuf_data(struct netbuf *buf,void **data,uint16_t *len) { if(fake_read_error && buf->index==1) return ERR_VAL; *data=(void*)fake_fragments[buf->index]; *len=fake_lengths[buf->index]; return ERR_OK; }
static size_t netbuf_len(struct netbuf *buf) { return fake_lengths[buf->index]; }
static int netbuf_next(struct netbuf *buf) { return ++buf->index<(fake_two_recvs && fake_recv_calls==1?1:fake_fragment_count)?0:-1; }
static void netbuf_delete(struct netbuf *buf) { if (!fake_two_recvs || fake_recv_calls!=1) fake_fragment_count=0; }
static int xQueueSend(QueueHandle_t queue,decoderData_t **slot,int wait) { if(*slot){ queued_decoder++; if((*slot)->type==SNAPCAST_MESSAGE_WIRE_CHUNK){queued_wire_messages++;queued_wire_bytes+=(*slot)->bytes;} free((*slot)->inData); free(*slot);} return pdTRUE; }
static bool decoder_send(QueueHandle_t queue,decoderData_t **slot) { return xQueueSend(queue,slot,0)==pdTRUE; }
static void *xEventGroupCreate(void) { return (void*)1; }
static void *decoderEvents;
#define DECODER_STOP 1
static bool decoder_stop_requested(void) { return fake_decoder_stop != 0; }
static unsigned xEventGroupSetBits(void *events,unsigned bits) { (void)events;return bits; }
static unsigned decoderWorkerBit;
#define DECODER_OPUS_DONE 8
#define DECODER_RELAY_DONE 4
static QueueHandle_t xQueueCreate(int length,size_t size) { return (void*)1; }
static SemaphoreHandle_t xSemaphoreCreateMutex(void) { return (void*)1; }
static int xSemaphoreTake(SemaphoreHandle_t sem,int wait) { return pdTRUE; }
static int xSemaphoreGive(SemaphoreHandle_t sem) { return pdTRUE; }
static void vSemaphoreDelete(SemaphoreHandle_t sem) {}
static int xTaskCreatePinnedToCore(void *fn,const char *name,int stack,void *arg,int priority,TaskHandle_t *handle,int core) { if(fake_task_failure) return 0; free(arg);*handle=(void*)1; return pdPASS; }
static void *opus_decoder_create(int rate,int channels,int *error) { *error=0; return (void*)1; }
static void opus_decoder_task(void *arg) {}
static void flac_decoder_task(void *arg) {}
static void flac_task(void *arg) {}
static void free_pcm_chunk(pcm_chunk_message_t *chunk) { if(!chunk)return; if(chunk->fragment){free(chunk->fragment->payload);free(chunk->fragment);}free(chunk); }
static void free_flac_data(decoderData_t *data) { if(!data)return;free(data->inData);free_pcm_chunk(data->outData);free(data); }
static int allocate_pcm_chunk_memory(pcm_chunk_message_t **chunk,size_t bytes) { *chunk=calloc(1,sizeof(**chunk));(*chunk)->fragment=calloc(1,sizeof(*(*chunk)->fragment));(*chunk)->fragment->payload=calloc(1,bytes);(*chunk)->fragment->size=bytes;return 0; }
static int insert_pcm_chunk(pcm_chunk_message_t *chunk) { queued_pcm++;captured_size=chunk->fragment->size;if(captured_size<=sizeof captured_pcm)memcpy(captured_pcm,chunk->fragment->payload,captured_size);free_pcm_chunk(chunk);return 0; }
static void dsp_processor_set_volome(double vol) {}
static void dsp_processor_worker(char *data,size_t size,int rate,int bits) {}
static void *host_malloc(size_t size) { return size==fake_alloc_size ? NULL : malloc(size); }
'''
health_struct_start = main.index('typedef struct {', main.index('// Health Monitor Structure'))
health_struct_end = main.index('} health_monitor_t;', health_struct_start) + len('} health_monitor_t;')
health_start = main.index('// Health Monitor Functions')
health_end = main.index('static err_t send_packet', health_start)
receive_source += ('\n#define HEALTH_CHECK_INTERVAL 30000\n' + main[health_struct_start:health_struct_end] +
                   '\nstatic health_monitor_t health_monitor;\nstatic atomic_ullong flac_timestamp_warnings;\n'
                   'static const char *HEALTH_TAG = "HealthMonitor";\n'
                   '#define health_monitor_data_received health_monitor_data_received_real\n' +
                   main[health_start:health_end] +
                   '\n#undef health_monitor_data_received\n'
                   'static void health_monitor_data_received(bool audio) { '
                   'received_messages++; if (audio) received_audio++; '
                   'health_monitor_data_received_real(audio); }\n')
for helper in ('snapcast_pcm_bytes_per_sample','snapcast_pcm_bytes_per_frame',
               'pcm_fragment_writer_write',
               'snapcast_pack_pcm_frame','snapcast_shift_byte','snapcast_timestamp_valid',
               'codec_header_name_valid','nested_payload_valid','settings_payload_valid',
               'codec_format_valid','snapcast_message_size_valid','send_packet','send_time_sync',
               'receive_timeout_ms','snapcast_local_failure'):
    receive_source += '\n' + function(helper)
receive_source += '\n#define malloc host_malloc\n' + function('http_get_task') + '\n#undef malloc\n'
receive_source += '\n' + extract_function(snapcast, 'server_settings_message_deserialize')
receive_source += r'''
static void put32(uint8_t *out,uint32_t n) { for(int i=0;i<4;i++)out[i]=(uint8_t)(n>>(i*8)); }
static size_t append_message(uint8_t *out,uint16_t type,const uint8_t *payload,size_t length) {
    memset(out,0,26+length);
    out[0]=type&255; out[1]=type>>8;
    out[6]=1; // sent seconds
    put32(out+22,(uint32_t)length);
    memcpy(out+26,payload,length);
    return 26+length;
}
static size_t pcm_codec(uint8_t *out) {
    uint8_t payload[47]={0};
    put32(payload,3); memcpy(payload+4,"pcm",3);
    put32(payload+7,36);
    payload[11+22]=2; put32(payload+11+24,44100); payload[11+34]=16;
    return append_message(out,1,payload,sizeof payload);
}
static size_t flac_codec(uint8_t *out) {
    uint8_t payload[54]={0};
    put32(payload,4); memcpy(payload+4,"flac",4);
    put32(payload+8,42);
    uint8_t *flac=payload+12;
    memcpy(flac,"fLaC",4); flac[4]=0x80; flac[7]=34;
    flac[8]=flac[10]=4; flac[9]=flac[11]=128;
    uint32_t format=(44100U<<12)|(1U<<9)|(15U<<4);
    for(int i=0;i<4;i++)flac[18+i]=(uint8_t)(format>>(24-i*8));
    return append_message(out,1,payload,sizeof payload);
}
static size_t wire_chunk(uint8_t *out) {
    uint8_t payload[16]={0};
    payload[0]=2; put32(payload+8,4);
    payload[12]=1; payload[14]=2;
    return append_message(out,2,payload,sizeof payload);
}
static size_t settings_message(uint8_t *out) {
    const char json[]="{\"bufferMs\":1000,\"latency\":0,\"volume\":50,\"muted\":false}";
    uint8_t payload[4+sizeof(json)-1];
    put32(payload,sizeof(json)-1); memcpy(payload+4,json,sizeof(json)-1);
    return append_message(out,3,payload,sizeof payload);
}
static size_t time_message(uint8_t *out) {
    uint8_t payload[8]={1};
    return append_message(out,4,payload,sizeof payload);
}
static size_t unknown_message(uint8_t *out) {
    const uint8_t payload[]={0xaa};
    return append_message(out,99,payload,sizeof payload);
}
typedef struct { int messages,audio,settings,time,closes,reads,pcm,decoder,cleanup,volume,buffer_ms,wire_messages,wire_bytes; } observation_t;
static observation_t run_stream(const uint8_t *data,size_t size,size_t split,int bytewise,int read_error,int task_failure) {
    received_messages=received_audio=received_settings=received_time=0;
    last_volume=last_buffer_ms=0;
    last_frames=0;captured_size=0;
    fake_closed=fake_recv_calls=queued_pcm=queued_decoder=cleanup_calls=0;
    fake_clock=10000000;peer_stale_events=0;memset(&health_monitor,0,sizeof health_monitor);
    fake_decoder_stop=0;
    queued_wire_messages=queued_wire_bytes=0;
    fake_connection_count=0; fake_read_error=read_error; fake_task_failure=task_failure;
    decoderTaskQHdl=decoderReadQHdl=decoderWriteQHdl=NULL;
    t_flac_decoder_task=dec_task_handle=NULL;
    if(bytewise) {
        fake_fragment_count=size;
        for(size_t i=0;i<size;i++){fake_fragments[i]=data+i;fake_lengths[i]=1;}
    } else if(read_error && split+1<size) {
        fake_fragment_count=3;
        fake_fragments[0]=data;fake_lengths[0]=split;
        fake_fragments[1]=data+split;fake_lengths[1]=1;
        fake_fragments[2]=data+split+1;fake_lengths[2]=size-split-1;
    } else if(split<size) {
        fake_fragment_count=2;
        fake_fragments[0]=data;fake_lengths[0]=split;
        fake_fragments[1]=data+split;fake_lengths[1]=size-split;
    } else {
        fake_fragment_count=1;
        fake_fragments[0]=data;fake_lengths[0]=size;
    }
    if(setjmp(stop_task)==0) http_get_task(NULL);
    return (observation_t){received_messages,received_audio,received_settings,
        received_time,fake_closed,fake_recv_calls,queued_pcm,queued_decoder,
        cleanup_calls,last_volume,last_buffer_ms,queued_wire_messages,queued_wire_bytes};
}
static observation_t run_stream_two_recvs(const uint8_t *data,size_t size,size_t split) {
    fake_two_recvs=1;
    observation_t result=run_stream(data,size,split,0,0,0);
    fake_two_recvs=0;
    return result;
}
#define CHECK(x) do { if(!(x)){fprintf(stderr,"check failed at line %d: %s\n",__LINE__,#x);return 1;} }while(0)
#ifndef PCM_CHECK
int main(void) {
    uint8_t pcm[128],flac[128],mixed[512];
    size_t pcm_size=pcm_codec(pcm),flac_size=flac_codec(flac);
    for(size_t split=1;split<pcm_size;split++) {
        observation_t o=run_stream(pcm,pcm_size,split,0,0,0);
        CHECK(o.messages==1 && o.closes>0 && o.reads==2);
    }
    for(size_t split=1;split<flac_size;split++) {
        observation_t o=run_stream(flac,flac_size,split,0,0,0);
        CHECK(o.messages==1 && o.decoder==1 && o.closes>0);
    }
    uint32_t hi_format=(192000U<<12)|(1U<<9)|(31U<<4);
    for(int i=0;i<4;i++)flac[26+12+18+i]=(uint8_t)(hi_format>>(24-i*8));
    observation_t hi=run_stream(flac,flac_size,flac_size,0,0,0);
    CHECK(hi.messages==1 && hi.decoder==1);
    flac_codec(flac);
    size_t n=0;
    n+=pcm_codec(mixed+n); n+=settings_message(mixed+n);
    n+=wire_chunk(mixed+n); n+=unknown_message(mixed+n);
    n+=time_message(mixed+n);
    observation_t coalesced=run_stream(mixed,n,n,0,0,0);
    observation_t bytewise=run_stream(mixed,n,n,1,0,0);
    CHECK(coalesced.messages==5 && bytewise.messages==5);
    CHECK(coalesced.pcm==1 && bytewise.pcm==1);
    CHECK(coalesced.time==1 && bytewise.time==1);
    CHECK(coalesced.settings==3 && bytewise.settings==3);
    CHECK(coalesced.volume==50 && bytewise.volume==50);
    CHECK(coalesced.buffer_ms==1000 && bytewise.buffer_ms==1000);
    n=0;
    n+=flac_codec(mixed+n); n+=wire_chunk(mixed+n);
    n+=settings_message(mixed+n); n+=unknown_message(mixed+n);
    n+=time_message(mixed+n);
    coalesced=run_stream(mixed,n,n,0,0,0);
    bytewise=run_stream(mixed,n,n,1,0,0);
    CHECK(coalesced.messages==5 && bytewise.messages==5);
    CHECK(coalesced.decoder>=2 && bytewise.decoder>=2);
    CHECK(coalesced.wire_messages==1 && bytewise.wire_messages==1);
    CHECK(coalesced.wire_bytes==4 && bytewise.wire_bytes==4);
    CHECK(coalesced.time==1 && bytewise.time==1);
    CHECK(coalesced.volume==50 && bytewise.volume==50);

    observation_t o=run_stream(pcm,35,35,0,0,0); // disconnect inside codec header
    CHECK(o.messages==0 && o.closes>0 && o.cleanup>=2);
    put32(pcm+26,1000);
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    pcm_codec(pcm);
    put32(pcm+26,0);
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    pcm_codec(pcm);
    put32(pcm+33,35);
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    put32(pcm+33,37);
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    pcm_codec(pcm);
    put32(pcm+22,70000);
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    pcm_codec(pcm);
    uint8_t wire[64]; size_t wire_size=wire_chunk(wire);
    put32(wire+26+8,3);
    o=run_stream(wire,wire_size,wire_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    wire_chunk(wire); put32(wire+26+8,5);
    o=run_stream(wire,wire_size,wire_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    wire_chunk(wire); put32(wire+26+8,0);
    o=run_stream(wire,wire_size,wire_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    wire_chunk(wire); put32(wire+26+4,1000000);
    o=run_stream(wire,wire_size,wire_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    uint8_t settings[128]; size_t settings_size=settings_message(settings);
    put32(settings+26,settings_size-26-5);
    o=run_stream(settings,settings_size,settings_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    settings_message(settings); put32(settings+26,0);
    o=run_stream(settings,settings_size,settings_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    uint8_t time[64]; size_t time_size=time_message(time);
    put32(time+22,9);
    o=run_stream(time,time_size,time_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    time_message(time); put32(time+26+4,1000000);
    o=run_stream(time,time_size,time_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    uint8_t unknown[64]; size_t unknown_size=unknown_message(unknown);
    put32(unknown+22,65549);
    o=run_stream(unknown,unknown_size,unknown_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    unknown_message(unknown); put32(unknown+10,1000000);
    o=run_stream(unknown,unknown_size,unknown_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1);
    unknown_message(unknown); put32(unknown+6,0x80000000);
    o=run_stream(unknown,unknown_size,unknown_size,0,0,0);
    CHECK(o.messages==1 && o.reads==2);
    for(uint32_t payload_size=0;payload_size<12;payload_size++) {
        uint8_t opus_payload[23]={0},opus_message[64];
        put32(opus_payload,4);memcpy(opus_payload+4,"opus",4);
        put32(opus_payload+8,payload_size);
        size_t opus_size=append_message(opus_message,1,opus_payload,12+payload_size);
        o=run_stream(opus_message,opus_size,opus_size,0,0,0);
        CHECK(o.messages==0 && o.reads==1);
    }
    uint8_t opus_payload[24]={0},opus_message[64];
    put32(opus_payload,4);memcpy(opus_payload+4,"opus",4);
    put32(opus_payload+8,12);put32(opus_payload+16,48000);
    opus_payload[20]=16;opus_payload[22]=2;
    size_t opus_size=append_message(opus_message,1,opus_payload,sizeof opus_payload);
    o=run_stream(opus_message,opus_size,opus_size,0,0,0);
    CHECK(o.messages==1 && o.reads==2);
    for(size_t split=1;split<opus_size;split++) {
        o=run_stream(opus_message,opus_size,split,0,0,0);
        CHECK(o.messages==1 && o.reads==2);
    }
    o=run_stream(opus_message,opus_size,opus_size,1,0,0);
    CHECK(o.messages==1 && o.reads==2);
    for(size_t split=1;split<opus_size;split++) {
        o=run_stream_two_recvs(opus_message,opus_size,split);
        CHECK(o.messages==1 && o.reads==3);
    }
    memcpy(mixed,opus_message,opus_size);
    size_t opus_coalesced=opus_size+settings_message(mixed+opus_size);
    o=run_stream(mixed,opus_coalesced,opus_coalesced,0,0,0);
    CHECK(o.messages==2 && o.reads==2);
    o=run_stream_two_recvs(mixed,opus_coalesced,opus_size-5);
    CHECK(o.messages==2 && o.reads==3);
    o=run_stream(opus_message,opus_size,opus_size,0,0,1);
    CHECK(o.messages==0 && o.reads==1 && o.cleanup>=2);

    n=pcm_codec(mixed);
    n+=wire_chunk(mixed+n);
    o=run_stream(mixed,n-2,n-2,0,0,0); // disconnect inside WireChunk data
    CHECK(o.messages==1 && o.pcm==0 && o.cleanup>=2);

    uint8_t failed_read[55]; size_t first=unknown_message(failed_read);
    failed_read[first]=0;
    unknown_message(failed_read+first+1);
    o=run_stream(failed_read,sizeof failed_read,first,0,1,0);
    CHECK(o.messages==1 && o.reads==1 && o.cleanup>=2);

    o=run_stream(flac,flac_size,flac_size,0,0,1);
    CHECK(o.messages==0 && o.reads==1 && o.cleanup>=2);

    fake_alloc_size=4; // PCM codec name allocation
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1 && o.cleanup>=2);
    fake_alloc_size=36; // PCM codec payload allocation
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    CHECK(o.messages==0 && o.reads==1 && o.cleanup>=2);
    fake_alloc_size=0;
    fake_stop_during_timeout=1;
    o=run_stream(opus_message,opus_size,opus_size,0,0,0);
    fake_stop_during_timeout=0;
    CHECK(o.reads==1 && o.closes>0 && o.cleanup>=2);
    fake_silent_peer=1;
    o=run_stream(pcm,pcm_size,pcm_size,0,0,0);
    fake_silent_peer=0;
    CHECK(peer_stale_events==1 && o.closes>0 && o.cleanup>=2 && fake_connection_count==2);
    CHECK(fake_clock>=130000000 && fake_clock<=163000000);
    return 0;
}
#endif
'''

receive_source += r'''
#ifdef PCM_CHECK
int main(void) {
    uint8_t codec[128],payload[15372],stream[15650];
    size_t codec_size=pcm_codec(codec);
    put32(codec+26+11+24,96000);
    codec[26+11+34]=24;
    memcpy(stream,codec,codec_size);
    memset(payload,0,sizeof payload);
    payload[0]=2;
    put32(payload+8,15360);
    const uint8_t frame[]={0x56,0x34,0x12,0x00,0xba,0xdc,0xfe,0xff};
    const uint8_t expected[]={0x56,0x34,0x12,0xba,0xdc,0xfe};
    for(size_t i=0;i<15360;i+=8)memcpy(payload+12+i,frame,8);
    size_t wire_size=append_message(stream+codec_size,2,payload,sizeof payload);
    observation_t o=run_stream(stream,codec_size+wire_size,codec_size+wire_size,0,0,0);
    CHECK(o.messages==2 && o.pcm==0); /* initial zero settings gate PCM */
    size_t wire_start=codec_size+settings_message(stream+codec_size);
    wire_size=append_message(stream+wire_start,2,payload,sizeof payload);
    o=run_stream(stream,wire_start+wire_size,codec_size+26+12+5,0,0,0);
    CHECK(o.messages==3 && o.pcm==1 && last_frames==1920);
    CHECK(captured_size==11520);
    for(size_t i=0;i<captured_size;i+=6)CHECK(memcmp(captured_pcm+i,expected,6)==0);
    o=run_stream_two_recvs(stream,wire_start+wire_size,codec_size+26+12+5);
    CHECK(o.messages==3 && o.pcm==1 && last_frames==1920);
    CHECK(captured_size==11520);
    for(size_t i=0;i<captured_size;i+=6)CHECK(memcmp(captured_pcm+i,expected,6)==0);
    put32(payload+8,15359);
    wire_size=append_message(stream+wire_start,2,payload,sizeof payload-1);
    o=run_stream(stream,wire_start+wire_size,wire_start+wire_size,0,0,0);
    CHECK(o.pcm==0 && o.closes>0);
    const uint8_t wire16[]={0x34,0x12,0x78,0x56};
    const uint8_t wire32[]={0x78,0x56,0x34,0x12,0,0,0,0x80};
    const uint8_t *small_wire[]={wire16,wire32};
    const size_t small_size[]={4,8};
    const int small_bits[]={16,32};
    for(size_t i=0;i<2;i++) {
        codec_size=pcm_codec(codec);
        codec[26+11+34]=small_bits[i];
        memcpy(stream,codec,codec_size);
        wire_start=codec_size+settings_message(stream+codec_size);
        memset(payload,0,12+small_size[i]);
        payload[0]=2;put32(payload+8,small_size[i]);
        memcpy(payload+12,small_wire[i],small_size[i]);
        wire_size=append_message(stream+wire_start,2,payload,12+small_size[i]);
        o=run_stream(stream,wire_start+wire_size,wire_start+wire_size,0,0,0);
        CHECK(o.messages==3 && o.pcm==1 && last_frames==1);
        CHECK(captured_size==small_size[i] &&
              memcmp(captured_pcm,small_wire[i],small_size[i])==0);
    }
    return 0;
}
#endif
'''

opus_source = r'''
#include "audio_pcm.h"
#include "opus.h"
#include <assert.h>
#include <setjmp.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CONFIG_USE_DSP_PROCESSOR 0
#define ESP_LOGE(...) ((void)0)
#define pdTRUE 1
#define pdPASS 1
#define portMAX_DELAY 0
#define pdMS_TO_TICKS(n) (n)
#define DECODER_STOP 1
#define OPUS 4
typedef void *QueueHandle_t;
typedef struct { int32_t sec,usec; } tv_t;
typedef struct fragment { uint8_t *payload; size_t size; struct fragment *nextFragment; } pcm_chunk_fragment_t;
typedef struct { pcm_chunk_fragment_t *fragment; size_t offset; } pcm_fragment_writer_t;
typedef struct { tv_t timestamp; uint32_t generation; size_t totalSize; pcm_chunk_fragment_t *fragment; } pcm_chunk_message_t;
typedef struct { uint8_t *inData; uint32_t bytes,generation; tv_t timestamp; } decoderData_t;
typedef struct { int ch,bits,sr,chkInFrames,buf_ms,codec; uint32_t generation; } snapcastSetting_t;
static snapcastSetting_t player_setting={.generation=1,.buf_ms=1000};
static void *lwipNetconn;
static int64_t esp_timer_get_time(void) { return 0; }
static int netconn_close(void *conn) { (void)conn;return 0; }
static int audio_set_mute(bool muted) { (void)muted;return 0; }
static bool player_mute_output(void) { return true; }
static int player_get_snapcast_settings(snapcastSetting_t *s) { *s=player_setting;return pdPASS; }
static bool player_wait_ready(uint32_t generation,int ms) { (void)ms;return generation==player_setting.generation; }
static QueueHandle_t decoderTaskQHdl;
static OpusDecoder *opusDecoder;
static void *decoderEvents;
#define DECODER_OPUS_DONE 8
static int xEventGroupSetBits(void *events,int bits) { (void)events;return bits; }
static bool decoder_stop_requested(void) { return false; }
static void free_flac_data(decoderData_t *d) { if(d){free(d->inData);free(d);} }
static jmp_buf task_done;
static decoderData_t *queued_input;
static uint8_t captured[7680];
static size_t captured_size;
static int queued_frames,queued_chunks;
static int xQueueReceive(QueueHandle_t q,decoderData_t **out,int wait) {
    if (!queued_input) longjmp(task_done,1);
    *out=queued_input;queued_input=NULL;return pdTRUE;
}
static void vTaskDelete(void *task) { (void)task;longjmp(task_done,1); }
static void vTaskDelay(int ticks) {}
static int allocate_pcm_chunk_memory(pcm_chunk_message_t **out,size_t bytes) {
    *out=calloc(1,sizeof(**out));
    if (!*out) return -1;
    (*out)->fragment=calloc(1,sizeof(*(*out)->fragment));
    if (!(*out)->fragment) { free(*out);*out=NULL;return -1; }
    (*out)->fragment->payload=malloc(bytes);
    if (!(*out)->fragment->payload) { free((*out)->fragment);free(*out);*out=NULL;return -1; }
    (*out)->fragment->size=bytes;(*out)->totalSize=bytes;return 0;
}
static void free_pcm_chunk(pcm_chunk_message_t *chunk) {
    if (!chunk) return;
    free(chunk->fragment->payload);free(chunk->fragment);free(chunk);
}
static int player_send_snapcast_setting(snapcastSetting_t *s) {
    queued_frames=s->chkInFrames;player_setting=*s;return pdPASS;
}
static int player_send_snapcast_format(snapcastSetting_t *s) {
    return player_send_snapcast_setting(s);
}
static int insert_pcm_chunk(pcm_chunk_message_t *chunk) {
    queued_chunks++;captured_size=chunk->fragment->size;
    if (captured_size<=sizeof captured) memcpy(captured,chunk->fragment->payload,captured_size);
    free(chunk->fragment->payload);free(chunk->fragment);free(chunk);return 0;
}
'''
opus_source += function('pcm_fragment_writer_write')
opus_source += '\n' + function('opus_decoder_task')
opus_source += r'''
int main(void) {
    int error;
    OpusEncoder *encoder=opus_encoder_create(48000,2,OPUS_APPLICATION_AUDIO,&error);
    assert(encoder && error==OPUS_OK);
    assert(opus_encoder_ctl(encoder,OPUS_SET_BITRATE(256000))==OPUS_OK);
    opus_int16 input[1920];
    for(int i=0;i<960;i++){input[2*i]=10000;input[2*i+1]=-10000;}
    unsigned char first[1500],second[1500],packet[3000];
    int a=opus_encode(encoder,input,960,first,sizeof first);
    int b=opus_encode(encoder,input,960,second,sizeof second);
    assert(a>0 && b>0);
    OpusRepacketizer *rp=opus_repacketizer_create();
    assert(rp && opus_repacketizer_cat(rp,first,a)==OPUS_OK);
    assert(opus_repacketizer_cat(rp,second,b)==OPUS_OK);
    int packet_size=opus_repacketizer_out(rp,packet,sizeof packet);
    assert(packet_size>0 && opus_packet_get_nb_samples(packet,packet_size,48000)==1920);
    opusDecoder=opus_decoder_create(48000,2,&error);
    assert(opusDecoder && error==OPUS_OK);
    OpusDecoder *reference=opus_decoder_create(48000,2,&error);
    assert(reference && error==OPUS_OK);
    opus_int16 expected_samples[3840];
    assert(opus_decode(reference,packet,packet_size,expected_samples,1920,0)==1920);
    int distinct=0;
    for(int i=0;i<1920;i++)distinct|=expected_samples[2*i]!=expected_samples[2*i+1];
    assert(distinct);
    queued_input=calloc(1,sizeof(*queued_input));
    assert(queued_input);
    queued_input->inData=malloc(packet_size);
    assert(queued_input->inData);
    memcpy(queued_input->inData,packet,packet_size);
    queued_input->bytes=packet_size;
    queued_input->generation=1;
    snapcastSetting_t setting={.ch=2,.bits=16,.sr=48000,.generation=1};
    snapcastSetting_t *snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_done)==0) opus_decoder_task(snapshot);
    assert(queued_chunks==1 && queued_frames==1920 && captured_size==7680);
    for(int i=0;i<1920;i++) {
        uint8_t frame[4];
        assert(audio_pcm_pack_frame(frame,sizeof frame,expected_samples[2*i],
                                    expected_samples[2*i+1],16));
        assert(memcmp(captured+4*i,frame,4)==0);
    }
    queued_chunks=0;captured_size=0;
    queued_input=calloc(1,sizeof(*queued_input));
    assert(queued_input);
    queued_input->inData=malloc(1);
    assert(queued_input->inData);
    queued_input->inData[0]=0xff;
    queued_input->bytes=0;
    queued_input->generation=1;
    assert(opus_packet_get_nb_samples(queued_input->inData,0,48000)<0);
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_done)==0) opus_decoder_task(snapshot);
    assert(queued_chunks==0 && captured_size==0);
    queued_input=calloc(1,sizeof(*queued_input));
    assert(queued_input);
    queued_input->inData=malloc(65536);
    assert(queued_input->inData);
    memset(queued_input->inData,0xff,65536);
    queued_input->bytes=65536;
    queued_input->generation=1;
    snapshot=malloc(sizeof(setting));assert(snapshot);*snapshot=setting;
    if (setjmp(task_done)==0) opus_decoder_task(snapshot);
    assert(queued_chunks==0 && captured_size==0);
    opus_decoder_destroy(reference);opus_decoder_destroy(opusDecoder);
    opus_repacketizer_destroy(rp);opus_encoder_destroy(encoder);
    return 0;
}
'''

flac_source = r'''
#include "audio_pcm.h"
#include <assert.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define ESP_LOGE(...) ((void)0)
#define DECODER_FORMAT_READY 16
#define pdMS_TO_TICKS(ms) (ms)
#define portMAX_DELAY 0
#define pdTRUE 1
typedef void *QueueHandle_t;
typedef int i2s_data_bit_width_t;
typedef int32_t FLAC__int32;
typedef struct {} FLAC__StreamDecoder;
typedef uint64_t FLAC__uint64;
typedef struct { int32_t sec,usec; } tv_t;
typedef struct { struct { unsigned channels,bits_per_sample,blocksize; } header; } FLAC__Frame;
typedef enum { FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE,
               FLAC__STREAM_DECODER_WRITE_STATUS_ABORT } FLAC__StreamDecoderWriteStatus;
typedef struct fragment { uint8_t *payload; size_t size; struct fragment *nextFragment; } pcm_chunk_fragment_t;
typedef struct { pcm_chunk_fragment_t *fragment; size_t offset; } pcm_fragment_writer_t;
typedef struct { pcm_chunk_fragment_t *fragment; size_t totalSize; tv_t timestamp; uint32_t generation; } pcm_chunk_message_t;
typedef struct { size_t bytes; pcm_chunk_message_t *outData; uint32_t generation; } decoderData_t;
typedef struct { int ch,bits,sr; uint32_t generation; } snapcastSetting_t;
static int decoderEvents=DECODER_FORMAT_READY;
static int xEventGroupGetBits(int events) { return events; }
static int64_t esp_timer_get_time(void) { return 0; }
static void vTaskDelay(int ticks) { (void)ticks; }
static QueueHandle_t decoderWriteQHdl;
static struct { int64_t frame_position; uint64_t decoded_byte_position; bool failed; } flac_stream;
static atomic_ullong flac_timestamp_warnings;
static bool fail_decode_position;
static int FLAC__stream_decoder_get_decode_position(const FLAC__StreamDecoder *d,FLAC__uint64 *p) { *p=1;return !fail_decode_position; }
static bool flac_frame_timestamp(void *s,uint64_t b,uint32_t r,tv_t *t) { *t=(tv_t){0,0};return true; }
static uint8_t captured[8];
static size_t captured_size;
static int queued;
static void free_flac_data(decoderData_t *data) {
    if (!data) return;
    if (data->outData) {
        free(data->outData->fragment->payload);
        free(data->outData->fragment);
        free(data->outData);
    }
    free(data);
}
static int allocate_pcm_chunk_memory(pcm_chunk_message_t **out,size_t bytes) {
    *out=calloc(1,sizeof(**out));
    if (!*out) return -1;
    (*out)->fragment=calloc(1,sizeof(*(*out)->fragment));
    if (!(*out)->fragment) return -1;
    (*out)->fragment->payload=malloc(bytes);
    if (!(*out)->fragment->payload) return -1;
    (*out)->fragment->size=bytes;(*out)->totalSize=bytes;return 0;
}
static int xQueueSend(QueueHandle_t q,decoderData_t **data,int wait) {
    queued++;
    captured_size=(*data)->outData->fragment->size;
    assert(captured_size<=sizeof captured);
    memcpy(captured,(*data)->outData->fragment->payload,captured_size);
    free_flac_data(*data);
    return pdTRUE;
}
static bool decoder_stop_requested(void) { return false; }
static bool decoder_send(QueueHandle_t q,decoderData_t **data) { return xQueueSend(q,data,0)==pdTRUE; }
'''
flac_source += function('snapcast_pcm_bytes_per_sample')
flac_source += '\n' + function('snapcast_pcm_bytes_per_frame')
flac_source += '\n' + function('pcm_fragment_writer_write')
flac_source += '\n' + function('snapcast_pack_flac_frame')
flac_source += '\n' + function('write_callback')
flac_source += r'''
int main(void) {
    const int bits[]={16,24,32};
    const FLAC__int32 left[]={0x1234,0x123456,0x12345678};
    const FLAC__int32 right[]={0x5678,-0x012346,INT32_MIN};
    const uint8_t want16[]={0x34,0x12,0x78,0x56};
    const uint8_t want24[]={0x56,0x34,0x12,0xba,0xdc,0xfe};
    const uint8_t want32[]={0x78,0x56,0x34,0x12,0,0,0,0x80};
    const uint8_t *want[]={want16,want24,want32};
    const size_t sizes[]={4,6,8};
    for(size_t i=0;i<3;i++) {
        FLAC__Frame frame={.header={.channels=2,.bits_per_sample=bits[i],.blocksize=1}};
        const FLAC__int32 *channels[]={left+i,right+i};
        snapcastSetting_t setting={.ch=2,.bits=bits[i]};
        queued=0;captured_size=0;
        assert(write_callback(NULL,&frame,channels,&setting)==
               FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE);
        assert(queued==1 && captured_size==sizes[i]);
        assert(memcmp(captured,want[i],sizes[i])==0);
    }
    fail_decode_position=true;
    FLAC__Frame frame={.header={.channels=2,.bits_per_sample=16,.blocksize=1}};
    const FLAC__int32 *channels[]={left,right};
    snapcastSetting_t setting={.ch=2,.bits=16,.sr=96000};
    unsigned long long before=atomic_load(&flac_timestamp_warnings);
    assert(write_callback(NULL,&frame,channels,&setting)==FLAC__STREAM_DECODER_WRITE_STATUS_ABORT);
    assert(atomic_load(&flac_timestamp_warnings)==before+1);
    return 0;
}
'''


def run_flac_real(tmp):
    fixture = json.loads((ROOT / 'tests/fixtures/snapcast_v027_flac_96k.json').read_text())
    # Encoded with upstream libFLAC 1.5.0 flacapp -5 -M from signed stereo s32le.
    # The first two samples have 33-bit side values; both frames use mid-side (0xa).
    fixture32 = (ROOT / 'tests/fixtures/flac_32bit_mid_side.flac').read_bytes()
    assert fixture32[:4] == b'fLaC' and fixture32[4:8] == bytes.fromhex('00000022')
    frame32 = [86, 8416]
    assert all(fixture32[offset:offset + 2] == b'\xff\xf8' and
               fixture32[offset + 3] >> 4 == 0xa for offset in frame32)
    wires32 = [fixture32[:frame32[0]],
               fixture32[frame32[0]:frame32[1]], fixture32[frame32[1]:]]
    split32 = len(wires32[1]) // 2
    split_wires32 = [wires32[0], wires32[1][:split32],
                     wires32[1][split32:] + wires32[2]]
    header = bytes.fromhex(fixture['header_hex'])
    wires = [bytes.fromhex(w['payload_hex']) for w in fixture['wires']]
    frames = [frame for wire in fixture['wires'] for frame in wire['frames']]
    for frame in frames:
        samples = bytearray()
        for position in range(frame['source_start'], frame['source_start'] + frame['blocksize']):
            left = position % 30000
            samples += left.to_bytes(2, 'little', signed=True)
            samples += (-left).to_bytes(2, 'little', signed=True)
        assert hashlib.sha256(samples).hexdigest() == frame['pcm_sha256']
    arrays = [header, *wires]
    split_at = len(wires[0]) // 2
    assert 0 < split_at < len(wires[0])
    split_arrays = [header, wires[0][:split_at], wires[0][split_at:] + wires[1], *wires[2:]]
    array_source = '\n'.join(
        f'static const uint8_t payload_{i}[] = {{{",".join(str(b) for b in data)}}};'
        for i, data in enumerate(arrays)
    )
    array_source += '\n' + '\n'.join(
        f'static const uint8_t split_payload_{i}[] = {{{",".join(str(b) for b in data)}}};'
        for i, data in enumerate(split_arrays)
    )
    array_source += '\n' + '\n'.join(
        f'static const uint8_t payload32_{i}[] = {{{",".join(str(b) for b in data)}}};'
        for i, data in enumerate(wires32)
    )
    array_source += '\n' + '\n'.join(
        f'static const uint8_t split_payload32_{i}[] = {{{",".join(str(b) for b in data)}}};'
        for i, data in enumerate(split_wires32)
    )
    starts = ','.join(str(frame['source_start']) for frame in frames)
    blocks = ','.join(str(frame['blocksize']) for frame in frames)
    times = ','.join(str(wire['timestamp_us'] +
                         (frame['source_start'] - wire['source_start']) * 1000000 // fixture['sample_rate'])
                     for wire in fixture['wires'] for frame in wire['frames'])
    prefix = r'''
#include "audio_pcm.h"
#include "FLAC/stream_decoder.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CONFIG_USE_DSP_PROCESSOR 0
#define SNAPCAST_MESSAGE_WIRE_CHUNK 2
#define SNAPCAST_MESSAGE_CODEC_HEADER 1
#define DECODER_STOP 1
#define DECODER_FORMAT_READY 16
#define FLAC 2
#define FLAC_PENDING_TIMESTAMPS 16
#define pdTRUE 1
#define pdPASS 1
#define pdMS_TO_TICKS(n) (n)
#define portMAX_DELAY 0
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGI(...) ((void)0)
typedef void *QueueHandle_t;
typedef int i2s_data_bit_width_t;
typedef struct { int32_t sec,usec; } tv_t;
typedef struct fragment { uint8_t *payload; size_t size; struct fragment *nextFragment; } pcm_chunk_fragment_t;
typedef struct { tv_t timestamp; uint32_t generation; size_t totalSize; pcm_chunk_fragment_t *fragment; } pcm_chunk_message_t;
typedef struct { int ch,bits,sr,chkInFrames,buf_ms,volume; uint32_t generation; int codec; bool muted; } snapcastSetting_t;
typedef struct decoderData_s {
    uint32_t type; uint8_t *inData; tv_t timestamp;
    pcm_chunk_message_t *outData; uint32_t bytes,generation;
    int32_t sample_rate; uint32_t block_frames; uint8_t channels,bits;
} decoderData_t;
typedef struct { uint64_t byte_start; tv_t timestamp; } flac_wire_anchor_t;
typedef struct {
    flac_wire_anchor_t items[16]; size_t head,count;
    decoderData_t *input; size_t input_offset;
    uint64_t bytes_delivered,decoded_byte_position;
    int64_t frame_position,anchor_frame_position;
    tv_t anchor_time; bool have_frame_start,have_anchor,failed;
} flac_stream_state_t;
static atomic_ullong flac_timestamp_warnings;
typedef struct { pcm_chunk_fragment_t *fragment; size_t offset; } pcm_fragment_writer_t;
static flac_stream_state_t flac_stream;
static QueueHandle_t decoderReadQHdl,decoderWriteQHdl;
static decoderData_t *inputs[32],*outputs[32];
static size_t input_count,input_next,output_count,output_next,event_count;
static int input_eos_sent;
static bool stop_on_setting;
static int read_limit,expected_frames,test_bits;
static snapcastSetting_t setting;
static snapcastSetting_t coordinator_setting,control_setting;
static int decoderEvents,lwipNetconn;
static int xEventGroupGetBits(int e) { (void)e;return decoderEvents; }
static int xEventGroupSetBits(int e,int bits) { (void)e;return decoderEvents|=bits; }
static int xEventGroupClearBits(int e,int bits) { (void)e;return decoderEvents&=~bits; }
static int netconn_close(int e) { (void)e;return 0; }
static int64_t esp_timer_get_time(void) { return 0; }
static void vTaskDelay(int ms) { (void)ms; }
static int player_get_snapcast_settings(snapcastSetting_t *s) { *s=control_setting;return pdPASS; }
static bool player_wait_ready(uint32_t gen,int ms) { (void)ms;return gen==control_setting.generation; }
static void flac_handle_decoder_output(decoderData_t *,snapcastSetting_t *);
static const char *TAG="flac-audit";
static void free_pcm_chunk(pcm_chunk_message_t *p) {
    if (!p) return;
    pcm_chunk_fragment_t *f=p->fragment;
    while (f) { pcm_chunk_fragment_t *n=f->nextFragment;free(f->payload);free(f);f=n; }
    free(p);
}
static void free_flac_data(decoderData_t *p) {
    if (!p) return;free(p->inData);free_pcm_chunk(p->outData);free(p);
}
static int allocate_pcm_chunk_memory(pcm_chunk_message_t **p,size_t bytes) {
    *p=calloc(1,sizeof(**p));assert(*p);
    (*p)->fragment=calloc(1,sizeof(*(*p)->fragment));assert((*p)->fragment);
    (*p)->fragment->payload=malloc(bytes);assert((*p)->fragment->payload);
    (*p)->fragment->size=(*p)->totalSize=bytes;return 0;
}
static int xQueueReceive(QueueHandle_t q,decoderData_t **p,int wait) {
    (void)wait;
    if (q==decoderReadQHdl && input_next<input_count) { *p=inputs[input_next++];return pdTRUE; }
    if (q==decoderReadQHdl && !input_eos_sent++) { *p=NULL;return pdTRUE; }
    if (q==decoderWriteQHdl && output_next<output_count) { *p=outputs[output_next++];return pdTRUE; }
    return 0;
}
static int xQueueSend(QueueHandle_t q,decoderData_t **p,int wait) {
    (void)wait;assert(q==decoderWriteQHdl && output_count<32);
    if ((*p)->type==SNAPCAST_MESSAGE_CODEC_HEADER) {
        flac_handle_decoder_output(*p,&coordinator_setting);
        return pdTRUE;
    }
    outputs[output_count++]=*p;return pdTRUE;
}
static bool decoder_stop_requested(void) { return input_eos_sent>1; }
static bool decoder_send(QueueHandle_t q,decoderData_t **p) { return xQueueSend(q,p,0)==pdTRUE; }
static int player_send_snapcast_setting(snapcastSetting_t *s) {
    assert(s->sr==96000 && s->bits==test_bits && s->ch==2);
    control_setting=*s;
    if (stop_on_setting) input_eos_sent=2;
    return pdPASS;
}
static int player_send_snapcast_format(snapcastSetting_t *s) {
    return player_send_snapcast_setting(s);
}
static void insert_pcm_chunk(pcm_chunk_message_t *p);
'''
    real = prefix + '\n' + function('flac_wire_anchor_push') + '\n' + function('flac_frame_timestamp')
    for name in ('snapcast_pcm_bytes_per_sample', 'snapcast_pcm_bytes_per_frame',
                 'pcm_fragment_writer_write', 'snapcast_pack_flac_frame',
                 'read_callback', 'tell_callback', 'write_callback',
                 'metadata_callback', 'error_callback', 'flac_handle_decoder_output'):
        code = function(name)
        if name == 'read_callback':
            code = code.replace('if (*bytes == 0) return',
                                'if (read_limit && *bytes > (size_t)read_limit) *bytes = read_limit;\n  if (*bytes == 0) return')
        real += '\n' + code
    real += f'\nstatic const int starts[]={{{starts}}};\nstatic const int blocks[]={{{blocks}}};\nstatic const int64_t times[]={{{times}}};\n'
    real += r'''
static void insert_pcm_chunk(pcm_chunk_message_t *p) {
    assert(event_count<(size_t)expected_frames);
    size_t i=event_count++;
    if (test_bits==32) {
        assert(p->totalSize==1024*8);
        assert((int64_t)p->timestamp.sec*1000000+p->timestamp.usec==(int64_t)i*1024*1000000/96000);
        assert(coordinator_setting.chkInFrames>=1024);
        uint32_t state=0x51a7e123;
        for (size_t j=0;j<i*1024;j++) state=1664525u*state+1013904223u;
        for (size_t j=0;j<1024;j++) {
            state=1664525u*state+1013904223u;
            int32_t left,right;
            memcpy(&left,p->fragment->payload+j*8,4);
            memcpy(&right,p->fragment->payload+j*8+4,4);
            int32_t expected=(int32_t)state;
            int32_t other=expected==INT32_MAX?expected-1:expected+1;
            if (i==0 && j==0) { expected=INT32_MAX;other=INT32_MIN; }
            if (i==0 && j==1) { expected=INT32_MIN;other=INT32_MAX; }
            assert(left==expected && right==other);
        }
        free_pcm_chunk(p);
        return;
    }
    assert(p->totalSize==(size_t)blocks[i]*4);
    assert((int64_t)p->timestamp.sec*1000000+p->timestamp.usec==times[i]);
    assert(coordinator_setting.chkInFrames>=(uint32_t)blocks[i]);
    for (int j=0;j<blocks[i];j++) {
        int16_t left,right;
        memcpy(&left,p->fragment->payload+4*j,2);
        memcpy(&right,p->fragment->payload+4*j+2,2);
        assert(left==(starts[i]+j)%30000 && right==-left);
    }
    free_pcm_chunk(p);
}
'''
    real += '\n' + array_source + '\n'
    real += 'static const uint8_t *payloads[]={' + ','.join(f'payload_{i}' for i in range(len(arrays))) + '};\n'
    real += 'static const size_t lengths[]={' + ','.join(f'sizeof payload_{i}' for i in range(len(arrays))) + '};\n'
    real += 'static const uint8_t *split_payloads[]={' + ','.join(f'split_payload_{i}' for i in range(len(split_arrays))) + '};\n'
    real += 'static const size_t split_lengths[]={' + ','.join(f'sizeof split_payload_{i}' for i in range(len(split_arrays))) + '};\n'
    real += 'static const uint8_t *payloads32[]={' + ','.join(f'payload32_{i}' for i in range(len(wires32))) + '};\n'
    real += 'static const size_t lengths32[]={' + ','.join(f'sizeof payload32_{i}' for i in range(len(wires32))) + '};\n'
    real += 'static const uint8_t *split_payloads32[]={' + ','.join(f'split_payload32_{i}' for i in range(len(split_wires32))) + '};\n'
    real += 'static const size_t split_lengths32[]={' + ','.join(f'sizeof split_payload32_{i}' for i in range(len(split_wires32))) + '};\n'
    real += 'static const int64_t wire_times[]={' + ','.join('0' if i == 0 else str(fixture['wires'][i-1]['timestamp_us']) for i in range(len(arrays))) + '};\n'
    real += 'static const int64_t wire_times32[]={0,0,10666};\n'
    real += r'''
static void run(int bytewise,int truncated,int split_frame,int bits32) {
    memset(&flac_stream,0,sizeof flac_stream);
    input_count=input_next=output_count=output_next=event_count=0;
    input_eos_sent=0;
    setting=(snapcastSetting_t){0};
    setting.generation=1;
    coordinator_setting=(snapcastSetting_t){.generation=1};
    control_setting=(snapcastSetting_t){.generation=1,.buf_ms=1000,.volume=100};
    decoderEvents=0;
    read_limit=bytewise?1:0;
    test_bits=bits32?32:16;
    expected_frames=bits32?2:(truncated?7:8);
    decoderReadQHdl=(void*)1;decoderWriteQHdl=(void*)2;
    const uint8_t **source=bits32?(split_frame?split_payloads32:payloads32):(split_frame?split_payloads:payloads);
    const size_t *sizes=bits32?(split_frame?split_lengths32:lengths32):(split_frame?split_lengths:lengths);
    const int64_t *timestamps=bits32?wire_times32:wire_times;
    size_t count=bits32?sizeof(payloads32)/sizeof(payloads32[0]):sizeof(payloads)/sizeof(payloads[0]);
    for (size_t i=0;i<count;i++) {
        decoderData_t *d=calloc(1,sizeof(*d));assert(d);
        size_t length=sizes[i]-(truncated && i==5?10:0);
        d->inData=malloc(length);assert(d->inData);
        memcpy(d->inData,source[i],length);d->bytes=length;
        d->type=i?SNAPCAST_MESSAGE_WIRE_CHUNK:1;
        d->generation=1;
        d->timestamp.sec=timestamps[i]/1000000;
        d->timestamp.usec=timestamps[i]%1000000;
        inputs[input_count++]=d;
    }
    FLAC__StreamDecoder *decoder=FLAC__stream_decoder_new();assert(decoder);
    assert(FLAC__stream_decoder_init_stream(decoder,read_callback,NULL,tell_callback,
        NULL,NULL,write_callback,metadata_callback,error_callback,
        &setting)==FLAC__STREAM_DECODER_INIT_STATUS_OK);
    (void)FLAC__stream_decoder_process_until_end_of_stream(decoder);
    input_eos_sent=0;
    assert(!flac_stream.failed);
    assert(setting.sr==96000 && setting.bits==test_bits && setting.ch==2);
    assert(coordinator_setting.sr==96000 && coordinator_setting.bits==test_bits &&
           coordinator_setting.ch==2 && (decoderEvents&DECODER_FORMAT_READY));
    while (output_next<output_count) {
        decoderData_t *d=outputs[output_next++];
        flac_handle_decoder_output(d,&coordinator_setting);
    }
    if (event_count!=(size_t)expected_frames)
        fprintf(stderr,"decoded %zu of %d frames at %d-bit depth\n",event_count,expected_frames,test_bits);
    assert(event_count==(size_t)expected_frames);
    assert(flac_stream.frame_position==(int64_t)expected_frames*(bits32?1024:1152));
    if (!bits32) {
    FLAC__StreamMetadata changed={0};
    changed.type=FLAC__METADATA_TYPE_STREAMINFO;
    changed.data.stream_info.sample_rate=44100;
    changed.data.stream_info.channels=2;
    changed.data.stream_info.bits_per_sample=16;
    changed.data.stream_info.max_blocksize=1152;
    metadata_callback(decoder,&changed,&setting);
    assert((decoderEvents&DECODER_STOP) && !(decoderEvents&DECODER_FORMAT_READY));
    assert(coordinator_setting.sr==96000 && setting.sr==96000);
    }
    FLAC__stream_decoder_finish(decoder);FLAC__stream_decoder_delete(decoder);
    free_flac_data(flac_stream.input);
    for (;input_next<input_count;input_next++) free_flac_data(inputs[input_next]);
    assert(input_next==input_count);
}
int main(void) {
    run(0,0,0,0);
    run(1,0,0,0);
    run(1,1,0,0);
    run(0,0,1,0);
    run(1,0,1,0);
    run(0,0,0,1);
    run(1,0,0,1);
    run(0,0,1,1);
    run(1,0,1,1);
    unsigned long long before=atomic_load(&flac_timestamp_warnings);
    flac_stream_state_t rounded={0};
    tv_t timestamp={0};
    for (int64_t i=0;i<8042;i++) {
        int64_t wire_us=i*INT64_C(26122448)/1000;
        rounded.frame_position=i*1152;
        rounded.items[0]=(flac_wire_anchor_t){(uint64_t)i,
            {(int32_t)(wire_us/1000000),(int32_t)(wire_us%1000000)}};
        rounded.head=0;rounded.count=1;
        assert(flac_frame_timestamp(&rounded,(uint64_t)i,44100,&timestamp));
        assert((int64_t)timestamp.sec*1000000+timestamp.usec==wire_us);
    }
    assert(atomic_load(&flac_timestamp_warnings)==before);
    flac_stream_state_t missing={0};
    assert(!flac_frame_timestamp(&missing,0,96000,&timestamp));
    assert(atomic_load(&flac_timestamp_warnings)==before+1);
    flac_stream_state_t discontinuity={0};
    discontinuity.have_anchor=true;
    discontinuity.count=1;
    discontinuity.items[0].timestamp=(tv_t){0,2};
    assert(flac_frame_timestamp(&discontinuity,0,96000,&timestamp));
    assert(atomic_load(&flac_timestamp_warnings)==before+2);
    decoderEvents=0;
    input_eos_sent=0;
    test_bits=16;
    stop_on_setting=true;
    coordinator_setting=(snapcastSetting_t){.generation=1};
    control_setting=(snapcastSetting_t){.generation=1,.buf_ms=1000,.volume=100};
    decoderData_t *metadata=calloc(1,sizeof(*metadata));assert(metadata);
    metadata->type=SNAPCAST_MESSAGE_CODEC_HEADER;
    metadata->generation=1;
    metadata->sample_rate=96000;
    metadata->channels=2;
    metadata->bits=16;
    metadata->block_frames=1152;
    flac_handle_decoder_output(metadata,&coordinator_setting);
    assert(!(decoderEvents&DECODER_FORMAT_READY));
    puts("real FLAC callbacks: 16/32-bit normal, bytewise and split-frame; PCM and timestamps exact");
    return 0;
}
'''
    build = tmp / 'flac-build'
    flac = ROOT / 'components/flac/flac'
    subprocess.run(['cmake', '-S', str(flac), '-B', str(build), '-DBUILD_TESTING=OFF',
                    '-DBUILD_PROGRAMS=OFF', '-DBUILD_EXAMPLES=OFF', '-DBUILD_SHARED_LIBS=OFF',
                    '-DWITH_OGG=OFF', '-DINSTALL_MANPAGES=OFF'], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['cmake', '--build', str(build), '--target', 'FLAC', '-j', '6'],
                   check=True, stdout=subprocess.DEVNULL)
    cfile, binary = tmp / 'flac_real.c', tmp / 'flac_real'
    cfile.write_text(real)
    subprocess.run(['cc', '-std=c11', '-O0', '-fsanitize=address,undefined',
                    '-I', str(flac / 'include'), '-I', str(ROOT / 'components/lightsnapcast/include'),
                    str(cfile), str(ROOT / 'components/lightsnapcast/audio_pcm.c'),
                    str(build / 'src/libFLAC/libFLAC.a'), '-lm', '-o', str(binary)], check=True)
    result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
    print(('PASS' if result.returncode == 0 else 'FAIL') + ' flac')
    print(result.stdout, end='')
    if result.returncode:
        print(result.stderr[:3000])
    return result.returncode == 0

with tempfile.TemporaryDirectory(prefix='snap-audit-') as tmp:
    cfile, binary = Path(tmp)/'audit.c', Path(tmp)/'audit'
    cfile.write_text(source)
    subprocess.run(['cc','-std=c11','-O0','-w','-fsanitize=address,undefined,float-cast-overflow',
                    '-I',str(ROOT/'components/lightsnapcast/include'),str(cfile),
                    str(ROOT/'components/lightsnapcast/audio_pcm.c'),'-o',str(binary)],check=True)
    failures = 0
    for case in selected:
        if case == 'lifecycle':
            lifecycle_failed = False
            for script in ('player_lifecycle_audit.py', 'player_allocation_audit.py',
                           'player_handoff_audit.py', 'player_resync_count_audit.py',
                           'player_prefill_recovery_audit.py', 'player_i2s_retry_audit.py',
                           'decoder_stop_audit.py'):
                result = subprocess.run([sys.executable, '-B', str(ROOT / 'tests' / script)])
                lifecycle_failed |= bool(result.returncode)
            print(('FAIL ' if lifecycle_failed else 'PASS ') + 'lifecycle')
            failures += lifecycle_failed
            continue
        if case == 'flac_stop':
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'tests/decoder_stop_audit.py')])
            failures += bool(result.returncode)
            continue
        if case == 'flac':
            failures += not run_flac_real(Path(tmp))
            continue
        result = subprocess.run([str(binary),case],capture_output=True,text=True)
        print(('FAIL ' if result.returncode else 'PASS ') + case)
        print(result.stdout,end='')
        if result.stderr:
            print(next((line for line in result.stderr.splitlines() if 'ERROR:' in line), result.stderr[:200]))
        failures += bool(result.returncode)
    if 'controls' in selected:
        result = subprocess.run([sys.executable, str(ROOT / 'tests/player_controls_audit.py')])
        failures += bool(result.returncode)
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'tests/player_wait_control_audit.py')])
        failures += bool(result.returncode)
    if 'protocol' in selected:
        sys.stdout.flush()
        result = subprocess.run([sys.executable, str(ROOT / 'tests/settings_audit.py')])
        failures += bool(result.returncode)
        alloc_source, alloc_binary = Path(tmp)/'player_alloc.c', Path(tmp)/'player_alloc'
        alloc_source.write_text(player_allocation_source)
        subprocess.run(['cc','-std=c11','-O0','-fsanitize=address,undefined',str(alloc_source),'-o',str(alloc_binary)],check=True)
        result = subprocess.run([str(alloc_binary)],capture_output=True,text=True)
        print(('PASS' if result.returncode == 0 else 'FAIL') + ' PCM allocation cleanup')
        failures += bool(result.returncode)
        receive_c, receive_binary = Path(tmp)/'receive.c', Path(tmp)/'receive'
        receive_c.write_text(receive_source)
        cjson = ROOT / 'managed_components/espressif__cjson/cJSON'
        subprocess.run(['cc','-std=c11','-O0','-Werror',
                        '-Wno-deprecated-declarations','-fsanitize=address,undefined',
                        '-I',str(cjson),'-I',str(ROOT/'components/lightsnapcast/include'),
                        str(receive_c),str(cjson/'cJSON.c'),
                        str(ROOT/'components/lightsnapcast/audio_pcm.c'),'-lm',
                        '-o',str(receive_binary)],check=True)
        result = subprocess.run([str(receive_binary)],capture_output=True,text=True)
        print(('PASS' if result.returncode == 0 else 'FAIL') + ' full receive loop')
        if result.returncode:
            print(result.stderr[:1000])
        failures += bool(result.returncode)
    if 'pcm' in selected:
        flac_c, flac_binary = Path(tmp)/'flac_check.c', Path(tmp)/'flac_check'
        flac_c.write_text(flac_source)
        subprocess.run(['cc','-std=c11','-O0','-fsanitize=address,undefined',
                        '-I',str(ROOT/'components/lightsnapcast/include'),str(flac_c),
                        str(ROOT/'components/lightsnapcast/audio_pcm.c'),
                        '-o',str(flac_binary)],check=True)
        result = subprocess.run([str(flac_binary)],capture_output=True,text=True)
        print(('PASS' if result.returncode == 0 else 'FAIL') + ' FLAC callback producer')
        if result.returncode:
            print(result.stderr[:1000])
        failures += bool(result.returncode)
        receive_c, receive_binary = Path(tmp)/'pcm_receive.c', Path(tmp)/'pcm_receive'
        receive_c.write_text(receive_source)
        cjson = ROOT / 'managed_components/espressif__cjson/cJSON'
        subprocess.run(['cc','-std=c11','-O0','-Werror','-Wno-deprecated-declarations',
                        '-fsanitize=address,undefined','-DPCM_CHECK',
                        '-I',str(cjson),'-I',str(ROOT/'components/lightsnapcast/include'),
                        str(receive_c),str(cjson/'cJSON.c'),
                        str(ROOT/'components/lightsnapcast/audio_pcm.c'),'-lm',
                        '-o',str(receive_binary)],check=True)
        result = subprocess.run([str(receive_binary)],capture_output=True,text=True)
        print(('PASS' if result.returncode == 0 else 'FAIL') + ' PCM receive producer')
        if result.returncode:
            print(result.stderr[:1000])
        failures += bool(result.returncode)
        opus_build = Path(tmp)/'opus'
        subprocess.run(['cmake','-Wno-deprecated','-S',str(ROOT/'components/opus/opus'),'-B',str(opus_build),
                        '-DOPUS_BUILD_TESTING=OFF','-DOPUS_BUILD_PROGRAMS=OFF',
                        '-DOPUS_DISABLE_INTRINSICS=ON',
                        '-DCMAKE_POLICY_VERSION_MINIMUM=3.5'],check=True,stdout=subprocess.DEVNULL)
        subprocess.run(['cmake','--build',str(opus_build),'--target','opus','-j','4'],
                       check=True,stdout=subprocess.DEVNULL)
        opus_c, opus_binary = Path(tmp)/'opus_check.c', Path(tmp)/'opus_check'
        opus_c.write_text(opus_source)
        subprocess.run(['cc','-std=c11','-O0','-fsanitize=address,undefined','-I',
                        str(ROOT/'components/opus/opus/include'),'-I',
                        str(ROOT/'components/lightsnapcast/include'),str(opus_c),
                        str(ROOT/'components/lightsnapcast/audio_pcm.c'),
                        str(opus_build/'libopus.a'),'-lm','-o',str(opus_binary)],check=True)
        result = subprocess.run([str(opus_binary)],capture_output=True,text=True)
        print(('PASS' if result.returncode == 0 else 'FAIL') + ' Opus decode producer')
        if result.returncode:
            print(result.stderr[:1000])
        failures += bool(result.returncode)
    print(f"{failures}/{len(selected) + 3 * ('protocol' in selected) + 3 * ('pcm' in selected)} checks failed")
    raise SystemExit(bool(failures))
