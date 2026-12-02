#!/usr/bin/env python3
"""Compile the production status sampler against player/network snapshots."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
main = (root / 'main/main.c').read_text()
sampler = ('static atomic_bool rgb_player_available;' +
           main.split('static atomic_bool rgb_player_available;', 1)[1]
               .split('// Sample the network state on the existing socket loop', 1)[0])
code = r'''
#include <assert.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include "rgb_status.h"
#define NONE 0
#define PCM 1
#define MANAGEMENT_AUDIO_OK 0
typedef struct {
    bool connected, local_enabled, ready;
    int codec;
    uint64_t queued_frames, transmitted_frames;
} player_status_snapshot_t;
static bool ip, updating, pending;
static int fault;
static player_status_snapshot_t player;
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
static bool eth_has_ip(void) { return ip; }
#else
static bool wifi_is_connected(void) { return ip; }
#endif
static bool management_update_active(void) { return updating; }
static bool device_update_health_pending(void) { return pending; }
static int management_get_audio_fault(void) { return fault; }
static void player_get_status_snapshot(player_status_snapshot_t *out) { *out = player; }
''' + sampler + r'''
int main(void) {
    atomic_store(&rgb_player_available, true);
    ip = true;
    player.connected = player.local_enabled = true;
    rgb_status_input_t s = {.brightness=12};
    rgb_status_sample(&s);
    assert(s.has_ip && s.connected && !s.buffering && !s.frames_advanced);
    assert(rgb_status_reduce(&s).state == RGB_IDLE); /* powered, no stream */
    player.codec = PCM; player.ready = true; player.queued_frames = 100;
    s=(rgb_status_input_t){.brightness=12}; rgb_status_sample(&s);
    assert(s.buffering && rgb_status_reduce(&s).state == RGB_BUFFERING);
    player.transmitted_frames = 256;
    s=(rgb_status_input_t){.brightness=12}; rgb_status_sample(&s);
    assert(s.frames_advanced && !s.buffering && rgb_status_reduce(&s).state == RGB_PLAYING);
    s=(rgb_status_input_t){.brightness=12}; rgb_status_sample(&s);
    assert(!s.frames_advanced && s.buffering);
    pending = true;
    s=(rgb_status_input_t){.brightness=12}; rgb_status_sample(&s);
    assert(rgb_status_reduce(&s).state == RGB_UPDATE);
    fault = 1;
    s=(rgb_status_input_t){.brightness=12}; rgb_status_sample(&s);
    assert(rgb_status_reduce(&s).state == RGB_UPDATE);
    pending = false; fault = 0; ip = false;
    s=(rgb_status_input_t){.brightness=12}; rgb_status_sample(&s);
    assert(rgb_status_reduce(&s).state == RGB_NO_IP);
    return 0;
}
'''
with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / 'check.c'
    binary = Path(temp) / 'check'
    path.write_text(code)
    for ethernet in (0, 1):
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                        f'-DCONFIG_SNAPCLIENT_USE_SPI_ETHERNET={ethernet}',
                        '-I', str(root / 'components/led_manager/include'),
                        str(path), str(root / 'components/led_manager/rgb_status.c'),
                        '-o', str(binary)], check=True)
        subprocess.run([str(binary)], check=True)
print('RGB production sampling: Wi-Fi and Ethernet pass')
