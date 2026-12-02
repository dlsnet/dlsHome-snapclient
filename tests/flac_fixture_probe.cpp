// Build only with Snapcast v0.27.0 flac_encoder.cpp instrumented by flac_fixture_generate.py.
#include "server/encoder/flac_encoder.hpp"
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <vector>

struct Write {
    int call;
    unsigned frame;
    unsigned samples;
    size_t offset;
    size_t bytes;
    size_t source_start;
};
static std::vector<Write> writes;
static int call_index = -1;
static size_t encoded_frames = 0;

void flac_probe_write(unsigned frame, unsigned samples, size_t bytes, size_t offset) {
    writes.push_back({call_index, frame, samples, offset, bytes, encoded_frames});
    encoded_frames += samples;
}

static std::string hex(const char* data, size_t size) {
    constexpr char digits[] = "0123456789abcdef";
    std::string out;
    out.reserve(size * 2);
    for (size_t i = 0; i < size; i++) {
        auto value = static_cast<unsigned char>(data[i]);
        out += digits[value >> 4];
        out += digits[value & 15];
    }
    return out;
}

class Probe : public encoder::FlacEncoder {
public:
    using FlacEncoder::FlacEncoder;
    void finish() {
        if (!FLAC__stream_encoder_finish(encoder_)) std::abort();
        printf("TAIL %zu %s\n", encodedSamples_, hex(flacChunk_->payload, flacChunk_->payloadSize).c_str());
    }
};

int main() {
    constexpr int rate = 96000, frames_per_call = 1920, calls = 5;
    SampleFormat format(rate, 16, 2);
    Probe encoder("2");
    size_t wire_start = 0;
    int64_t clock_ns = 0;
    encoder.init([&](const encoder::Encoder&, std::shared_ptr<msg::PcmChunk> chunk, double duration_ms) {
        size_t count = static_cast<size_t>(duration_ms * rate / 1000 + 0.5);
        printf("WIRE %d %zu %zu %lld %s\n", call_index, wire_start, count,
               static_cast<long long>(clock_ns / 1000), hex(chunk->payload, chunk->payloadSize).c_str());
        wire_start += count;
        clock_ns += static_cast<int64_t>(duration_ms * 1000000);
    }, format);
    auto header = encoder.getHeader();
    printf("HEADER %s\n", hex(header->payload, header->payloadSize).c_str());
    for (call_index = 0; call_index < calls; call_index++) {
        msg::PcmChunk chunk(format, 0);
        chunk.payloadSize = frames_per_call * format.frameSize();
        chunk.payload = static_cast<char*>(realloc(chunk.payload, chunk.payloadSize));
        if (!chunk.payload) std::abort();
        auto* samples = reinterpret_cast<int16_t*>(chunk.payload);
        for (int i = 0; i < frames_per_call; i++) {
            int sample = (call_index * frames_per_call + i) % 30000;
            samples[2 * i] = sample;
            samples[2 * i + 1] = -sample;
        }
        printf("INPUT %d %d %d\n", call_index, call_index * frames_per_call, frames_per_call);
        encoder.encode(chunk);
    }
    call_index = calls;
    encoder.finish();
    for (const auto& write : writes)
        printf("WRITE %d %u %u %zu %zu %zu\n", write.call, write.frame,
               write.samples, write.offset, write.bytes, write.source_start);
}
