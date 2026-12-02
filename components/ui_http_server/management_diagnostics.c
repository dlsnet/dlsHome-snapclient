#include "ui_http_server.h"
#include "release_telemetry.h"
#include "esp_heap_caps.h"
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
#include "esp_wifi.h"
#endif

#include <inttypes.h>
#include <stdio.h>

static esp_err_t send_part(httpd_req_t *req, const char *part, int length, size_t capacity) {
    if (length < 0 || (size_t)length >= capacity) return ESP_FAIL;
    return httpd_resp_send_chunk(req, part, length);
}

esp_err_t management_diagnostics_get(httpd_req_t *req) {
    if (!management_auth_session_snapshot(req, NULL)) {
        httpd_resp_set_status(req, "401 Unauthorized");
        httpd_resp_set_hdr(req, "Cache-Control", "no-store");
        return httpd_resp_sendstr(req, "Sign in required");
    }
    telemetry_snapshot_t snapshot;
    telemetry_snapshot(&snapshot);
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    wifi_ps_type_t ps;
    wifi_bandwidth_t bandwidth;
    wifi_ap_record_t ap;
    const char *ps_json = "null", *bandwidth_json = "null";
    char rssi_json[12] = "null", channel_json[12] = "null";
    if (esp_wifi_get_ps(&ps) == ESP_OK) {
        switch (ps) {
            case WIFI_PS_NONE: ps_json = "\"none\""; break;
            case WIFI_PS_MIN_MODEM: ps_json = "\"min-modem\""; break;
            case WIFI_PS_MAX_MODEM: ps_json = "\"max-modem\""; break;
        }
    }
    if (esp_wifi_get_bandwidth(WIFI_IF_STA, &bandwidth) == ESP_OK) {
        switch (bandwidth) {
            case WIFI_BW20: bandwidth_json = "\"20MHz\""; break;
            case WIFI_BW40: bandwidth_json = "\"40MHz\""; break;
            case WIFI_BW80: bandwidth_json = "\"80MHz\""; break;
            case WIFI_BW160: bandwidth_json = "\"160MHz\""; break;
            case WIFI_BW80_BW80: bandwidth_json = "\"80+80MHz\""; break;
        }
    }
    if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        snprintf(rssi_json, sizeof(rssi_json), "%d", ap.rssi);
        snprintf(channel_json, sizeof(channel_json), "%u", ap.primary);
    }
#endif
    const size_t internal_heap_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    const size_t internal_heap_largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    char part[2048];
    int length = snprintf(part, sizeof(part),
        "{\"bootId\":%" PRIu32 ",\"uptimeMs\":%" PRId64
        ",\"healthAgeMs\":%" PRId64 ",\"playerAgeMs\":%" PRId64
        ",\"sequence\":%" PRIu64 ",\"overflow\":%" PRIu64
        ",\"syncWriteFailures\":%" PRIu64
        ",\"recvCalls\":%" PRIu64 ",\"recvBytes\":%" PRIu64
        ",\"recvAgeMs\":%" PRId64 ",\"recvEpoch\":%" PRIu32
        ",\"stallRecvAgeMs\":%" PRId64
        ",\"stallMaxRecvGapMs\":%" PRIu32 ",\"stallMaxLoopGapMs\":%" PRIu32
        ",\"stallInternalHeapFree\":%" PRIu32 ",\"stallInternalHeapLargest\":%" PRIu32
        ",\"decoderForwardWaitMs\":%" PRIu64
        ",\"decoderForwardSlowOrFailed\":%" PRIu32
        ",\"decoderForwardMaxMs\":%" PRIu32
        ",\"health\":{\"codec\":%d,\"rate\":%ld,\"bits\":%d,\"channels\":%d,"
        "\"rxBytes\":%" PRIu64 ",\"chunks\":%" PRIu64
        ",\"flacTimestampWarnings\":%" PRIu64
        ",\"lastMessageMs\":%" PRId64 ",\"lastTcpMs\":%" PRId64
        ",\"lastAudioMs\":%" PRId64 ",\"reconnects\":%" PRIu32
        ",\"heap\":%" PRIu32 ",\"largest\":%" PRIu32
        "},\"player\":{\"codec\":%d,\"rate\":%ld,\"bits\":%d,\"channels\":%d,"
        "\"generation\":%" PRIu32 ",\"bufferMs\":%" PRIu32
        ",\"decodedFrames\":%" PRIu64 ",\"writtenFrames\":%" PRIu64
        ",\"transmittedFrames\":%" PRIu64 ",\"queueDrops\":%" PRIu64
        ",\"resyncDroppedFrames\":%" PRIu64 ",\"resyncs\":%" PRIu64
        ",\"queueMs\":%" PRId64 ",\"queueHighMs\":%" PRId64
        ",\"timeErrorUs\":%" PRId64 ",\"correction\":%d,"
        "\"resyncReason\":%u,\"queuePauses\":%u,\"dmaZeroScheduled\":%u,"
        "\"dmaUnderruns\":%u,\"taskCount\":%u,\"heap\":%" PRIu32
        ",\"largest\":%" PRIu32 "},\"internalHeapFree\":%zu,\"internalHeapLargest\":%zu"
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
        ",\"wifi\":{\"powerSave\":%s,\"staBandwidthSetting\":%s,\"rssiDbm\":%s,\"apChannel\":%s}"
#endif
        ",\"events\":[",
        snapshot.boot_id, snapshot.uptime_ms,
        snapshot.health_ms ? snapshot.uptime_ms - snapshot.health_ms : -1,
        snapshot.player_ms ? snapshot.uptime_ms - snapshot.player_ms : -1,
        snapshot.sequence, snapshot.overflow, snapshot.sync_write_failures,
        snapshot.recv_calls, snapshot.recv_bytes, snapshot.recv_age_ms,
        snapshot.recv_epoch, snapshot.stall_recv_age_ms,
        snapshot.stall_max_recv_gap_ms, snapshot.stall_max_loop_gap_ms,
        snapshot.stall_internal_heap_free, snapshot.stall_internal_heap_largest,
        snapshot.decoder_forward_wait_ms,
        snapshot.decoder_forward_slow_or_failed,
        snapshot.decoder_forward_max_ms,
        snapshot.health.codec, snapshot.health.rate, snapshot.health.bits,
        snapshot.health.channels, snapshot.health.rx_bytes, snapshot.health.chunks,
        snapshot.health.flac_timestamp_warnings, snapshot.health.last_msg_ms,
        snapshot.health.last_tcp_ms, snapshot.health.last_audio_ms,
        snapshot.health.reconnects, snapshot.health.heap, snapshot.health.largest,
        snapshot.player.codec, snapshot.player.rate, snapshot.player.bits,
        snapshot.player.channels, snapshot.player.generation, snapshot.player.buffer_ms,
        snapshot.player.decoded_frames, snapshot.player.written_frames,
        snapshot.player.transmitted_frames, snapshot.player.queue_drops,
        snapshot.player.resync_dropped_frames, snapshot.player.resyncs,
        snapshot.player.queue_ms, snapshot.player.queue_high_ms,
        snapshot.player.time_error_us, snapshot.player.correction,
        snapshot.player.resync_reason, snapshot.player.queue_pauses,
        snapshot.player.dma_zero_scheduled, snapshot.player.dma_underruns,
        snapshot.player.task_count, snapshot.player.heap, snapshot.player.largest,
        internal_heap_free, internal_heap_largest
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
        , ps_json, bandwidth_json, rssi_json, channel_json
#endif
        );
    if (length < 0 || (size_t)length >= sizeof(part)) return ESP_FAIL;
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_type(req, "application/json");
    if (send_part(req, part, length, sizeof(part)) != ESP_OK) return ESP_FAIL;
    for (unsigned i = 0; i < snapshot.count; i++) {
        const telemetry_event_record_t *event = &snapshot.events[i];
        length = snprintf(part, sizeof(part),
            "%s{\"sequence\":%" PRIu64 ",\"uptimeMs\":%" PRId64
            ",\"name\":\"%s\",\"value\":%" PRIu32 "}",
            i ? "," : "", event->sequence, event->uptime_ms,
            telemetry_event_name(event->event), event->value);
        if (send_part(req, part, length, sizeof(part)) != ESP_OK) return ESP_FAIL;
    }
    return httpd_resp_send_chunk(req, "]}", 2) == ESP_OK
        ? httpd_resp_send_chunk(req, NULL, 0) : ESP_FAIL;
}
