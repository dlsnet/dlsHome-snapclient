#!/usr/bin/env python3
"""Check the pinned Snapcast 0.27.0 FLAC ownership fixture with ffmpeg."""

import hashlib
import json
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from flac_fixture_generate import require_clean_checkout


FIXTURE = Path(__file__).with_name("fixtures") / "snapcast_v027_flac_96k.json"


def pcm(start, count):
    data = bytearray()
    for position in range(start, start + count):
        sample = position % 30000
        data += struct.pack("<hh", sample, -sample)
    return bytes(data)


def decoded(data):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to decode the pinned FLAC fixture")
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "flac", "-i", "pipe:0",
         "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"],
        input=data, capture_output=True, check=True,
    )
    return result.stdout


def check_metadata(header, fixture):
    assert header[:4] == b"fLaC"
    types = []
    offset = 4
    while True:
        block = header[offset]
        size = int.from_bytes(header[offset + 1:offset + 4], "big")
        types.append(block & 127)
        if len(types) == 1:
            info = header[offset + 4:offset + 4 + size]
            assert len(info) == 34
            assert int.from_bytes(info[:2], "big") == 1152
            assert int.from_bytes(info[2:4], "big") == 1152
            packed = int.from_bytes(info[10:18], "big")
            assert packed >> 44 == fixture["sample_rate"]
            assert (packed >> 41) & 7 == fixture["channels"] - 1
            assert (packed >> 36) & 31 == fixture["bits"] - 1
        offset += 4 + size
        if block & 128:
            break
    assert offset == len(header)
    assert types == fixture["metadata_types"] == [0, 4, 1]


def check_frames(item, source_start):
    payload = bytes.fromhex(item["payload_hex"])
    offset = 0
    for frame in item["frames"]:
        assert frame["source_start"] == source_start
        assert frame["byte_offset"] == offset
        assert frame["bytes"] > 0
        assert frame["blocksize"] > 0
        assert hashlib.sha256(pcm(source_start, frame["blocksize"])).hexdigest() == frame["pcm_sha256"]
        offset += frame["bytes"]
        source_start += frame["blocksize"]
    assert offset == len(payload)
    assert source_start == item["source_start"] + item["frames_count"]
    return source_start, payload


def check_checkout_gate():
    with tempfile.TemporaryDirectory(prefix="flac-provenance-") as temporary:
        repo = Path(temporary)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        tracked = repo / "source.cpp"
        tracked.write_text("pinned\n")
        subprocess.run(["git", "-C", str(repo), "add", "source.cpp"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture Test",
                        "-c", "user.email=fixture@example.invalid", "commit", "-qm", "pinned"], check=True)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        assert require_clean_checkout(repo, head) == head
        try:
            require_clean_checkout(repo, "0" * 40)
        except ValueError:
            pass
        else:
            raise AssertionError("wrong revision accepted")
        tracked.write_text("changed\n")
        try:
            require_clean_checkout(repo, head)
        except ValueError:
            pass
        else:
            raise AssertionError("dirty checkout accepted")
        tracked.write_text("pinned\n")
        (repo / "untracked").write_text("local\n")
        try:
            require_clean_checkout(repo, head)
        except ValueError:
            pass
        else:
            raise AssertionError("untracked file accepted")


def main():
    check_checkout_gate()
    fixture = json.loads(FIXTURE.read_text())
    assert fixture["source"]["snapcast_commit"] == "54a3d86200a52a36ab5cf1d699eee572539db52d"
    assert fixture["sample_rate"] == 96000
    assert fixture["input_frames_per_call"] == 1920
    assert fixture["flac_blocksize"] == 1152
    assert [len(wire["frames"]) for wire in fixture["wires"]] == [1, 2, 1, 2, 2]
    assert [(entry["call"], entry["source_start"], entry["frames"]) for entry in fixture["inputs"]] == [
        (i, 1920 * i, 1920) for i in range(5)
    ]
    header = bytes.fromhex(fixture["header_hex"])
    check_metadata(header, fixture)
    offset = 0
    for callback in fixture["header_callbacks"]:
        assert callback["blocksize"] == 0
        assert callback["byte_offset"] == offset
        offset += callback["bytes"]
    assert offset == len(header)
    stream = bytearray(header)
    position = 0
    frame_number = 0
    for call, wire in enumerate(fixture["wires"]):
        assert wire["call"] == call
        assert wire["source_start"] == position
        assert wire["timestamp_us"] == position * 1000000 // fixture["sample_rate"]
        assert all(frame["call"] == call for frame in wire["frames"])
        assert [frame["flac_frame"] for frame in wire["frames"]] == list(range(frame_number, frame_number + len(wire["frames"])))
        frame_number += len(wire["frames"])
        position, payload = check_frames(wire, position)
        stream += payload
        assert decoded(stream) == pcm(0, position)
    assert position == 9216
    tail = fixture["finish_tail"]
    assert tail["source_start"] == position
    assert tail["frames_count"] == 384
    assert [(frame["call"], frame["flac_frame"], frame["blocksize"]) for frame in tail["frames"]] == [(5, frame_number, 384)]
    position, payload = check_frames(tail, position)
    stream += payload
    assert position == sum(entry["frames"] for entry in fixture["inputs"]) == 9600
    output = decoded(stream)
    assert output == pcm(0, position)
    for item in [*fixture["wires"], tail]:
        for frame in item["frames"]:
            start, count = frame["source_start"], frame["blocksize"]
            assert hashlib.sha256(output[start * 4:(start + count) * 4]).hexdigest() == frame["pcm_sha256"]
    print("FLAC ownership fixture: pass (5 wires, 9,216 wire frames, 384 finish-only frames)")


if __name__ == "__main__":
    main()
