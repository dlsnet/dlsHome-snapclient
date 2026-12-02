# Snapcast 0.27.0 FLAC ownership fixture

`snapcast_v027_flac_96k.json` contains a separate FLAC codec header, five WireChunk payloads, and a finish-only tail. The hex values are compact indexed test audio, not a captured private stream.

Provenance: Snapcast `v0.27.0` peeled commit `54a3d86200a52a36ab5cf1d699eee572539db52d`, [`FlacEncoder`](https://github.com/badaix/snapcast/blob/v0.27.0/server/encoder/flac_encoder.cpp), compression level 2; the repository's pinned libFLAC submodule `b358381a102a2c1c153ee4cf95dfc04af62faa1a`. `tests/flac_fixture_generate.py` requires clean checkouts at those exact commits, copies the upstream encoder source to a temporary directory, and adds one callback recorder. It compiles that source with a temporary driver, then deletes the build. The committed host check needs only Python and `ffmpeg`; it does not fetch upstream code.

```sh
git submodule update --init components/flac/flac
python3 tests/flac_fixture_generate.py --snapcast-source /path/to/snapcast-v0.27.0
python3 tests/flac_fixture_test.py
```

Five input calls supply 1,920 stereo frames each at 96 kHz. FLAC emits complete 1,152-frame callbacks in the wire-message pattern `1, 2, 1, 2, 2`. The second input call starts at source sample 1,920, but its wire message starts at decoded sample 1,152. The probe assigns it a 12,000 µs relative timestamp by reproducing the duration arithmetic in Snapcast `PcmStream::chunkEncoded`; the host test does not compile that server clock path. The fixture records every input range, callback byte offset and size, FLAC frame number, decoded source start, and per-frame SHA-256. The separate header has STREAMINFO, Vorbis comment, and padding metadata at callback offsets 0, 4, 42, and 124. The host check decodes every wire prefix and then the complete stream and compares all PCM samples and frame hashes.

The fifth call leaves 384 source frames buffered. `FLAC__stream_encoder_finish` writes a valid 384-frame final block, but Snapcast's `FlacEncoder` does not publish that block through `encoded_callback_`. The fixture stores it as `finish_tail`, outside `wires`; the test checks the 9,216 wire frames separately from the 9,600 frames available after appending the tail. Task 5 must not treat this tail as a real WireChunk. The relative timestamp rule remains a source-level inference pending an integrated server clock test. The client ownership repair, live transport, board playback, and compressed input cancellation remain untested here.

Host results on 2026-09-24: fixture regeneration produced identical bytes on two runs; `python3 tests/flac_fixture_test.py`, `tests/audio_pcm_audit.py`, and `tests/buffer_audit.py` passed. The existing `tests/audio_audit.py` remains red for stereo, volume16, volume24, flac_multiframe, and pcm24_container; it also cannot compile its receive check in this isolated worktree because `managed_components/espressif__cjson/cJSON/cJSON.c` is absent. None of those files changed in this branch.

Review follow-up: regeneration now rejects a dirty Snapcast checkout, a dirty libFLAC checkout, or any commit mismatch before compiling. A temporary Git repository test covers clean, wrong revision, tracked edit, and untracked file cases. The pinned clean checkouts regenerated the identical fixture hash.
