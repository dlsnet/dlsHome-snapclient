#!/usr/bin/env python3
"""Regenerate the indexed FLAC fixture from an existing Snapcast v0.27.0 checkout."""

import argparse
import hashlib
import json
import platform
import struct
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
OUTPUT = HERE / "fixtures/snapcast_v027_flac_96k.json"
SNAPCAST_COMMIT = "54a3d86200a52a36ab5cf1d699eee572539db52d"
FLAC_COMMIT = "b358381a102a2c1c153ee4cf95dfc04af62faa1a"
MARKER = "    if ((current_frame == 0) && (bytes > 0) && (samples == 0))"
INSTRUMENT = (
    "    ::flac_probe_write(current_frame, samples, bytes, "
    "((current_frame == 0 && samples == 0) ? headerChunk_->payloadSize : "
    "(flacChunk_ ? flacChunk_->payloadSize : 0)));\n"
)


def run(command, **kwargs):
    return subprocess.run(command, check=True, text=True, **kwargs)


def require_clean_checkout(path, expected_commit):
    commit = run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True).stdout.strip()
    if commit != expected_commit:
        raise ValueError(f"expected revision {expected_commit}, got {commit}")
    status = run(["git", "-C", str(path), "status", "--porcelain=v1", "--untracked-files=all"],
                 capture_output=True).stdout
    if status:
        raise ValueError(f"{path} has local changes")
    return commit


def pcm_hash(start, count):
    pcm = bytearray()
    for position in range(start, start + count):
        sample = position % 30000
        pcm += struct.pack("<hh", sample, -sample)
    return hashlib.sha256(pcm).hexdigest()


def metadata_types(header):
    assert header[:4] == b"fLaC"
    types = []
    offset = 4
    while True:
        block = header[offset]
        size = int.from_bytes(header[offset + 1:offset + 4], "big")
        types.append(block & 127)
        offset += 4 + size
        if block & 128:
            assert offset == len(header)
            return types


def generate(upstream):
    require_clean_checkout(upstream, SNAPCAST_COMMIT)
    source = (upstream / "server/encoder/flac_encoder.cpp").read_text()
    assert source.count(MARKER) == 1
    flac = ROOT / "components/flac/flac"
    assert (flac / "CMakeLists.txt").exists(), "initialize the flac submodule first"
    require_clean_checkout(flac, FLAC_COMMIT)
    with tempfile.TemporaryDirectory(prefix="flac-fixture-") as temporary:
        temporary = Path(temporary)
        instrumented = temporary / "flac_encoder.cpp"
        instrumented.write_text(source.replace("namespace encoder\n{", "extern void flac_probe_write(unsigned, unsigned, size_t, size_t);\nnamespace encoder\n{", 1).replace(MARKER, INSTRUMENT + MARKER))
        build = temporary / "build"
        run(["cmake", "-S", str(flac), "-B", str(build), "-DBUILD_TESTING=OFF",
             "-DBUILD_PROGRAMS=OFF", "-DBUILD_EXAMPLES=OFF", "-DBUILD_SHARED_LIBS=OFF",
             "-DWITH_OGG=OFF", "-DCMAKE_BUILD_TYPE=Release"], stdout=subprocess.DEVNULL)
        run(["cmake", "--build", str(build), "--target", "FLAC", "-j", "6"], stdout=subprocess.DEVNULL)
        binary = temporary / "probe"
        command = ["c++", "-std=c++17", "-O0", '-DVERSION="0.27.0"',
                   "-I", str(upstream), "-I", str(upstream / "server/encoder"),
                   "-I", str(flac / "include")]
        if platform.system() == "Darwin":
            command.append("-DFREEBSD")  # Upstream sample_format.cpp includes Linux sysinfo otherwise.
        command += [str(HERE / "flac_fixture_probe.cpp"), str(instrumented),
                    str(upstream / "common/sample_format.cpp"),
                    str(build / "src/libFLAC/libFLAC.a"), "-o", str(binary)]
        run(command, stdout=subprocess.DEVNULL)
        lines = run([str(binary)], capture_output=True).stdout.splitlines()

    fixture = {"source": {"snapcast_commit": SNAPCAST_COMMIT,
                           "flac_submodule_commit": FLAC_COMMIT,
                           "sample_pattern": "stereo s16le: left=position%30000, right=-left",
                           "compression_level": 2},
               "sample_rate": 96000, "channels": 2, "bits": 16,
               "input_frames_per_call": 1920, "flac_blocksize": 1152,
               "inputs": [], "wires": []}
    writes = []
    for line in lines:
        parts = line.split()
        if parts[0] == "HEADER":
            fixture["header_hex"] = parts[1]
            fixture["metadata_types"] = metadata_types(bytes.fromhex(parts[1]))
        elif parts[0] == "INPUT":
            fixture["inputs"].append({"call": int(parts[1]), "source_start": int(parts[2]), "frames": int(parts[3])})
        elif parts[0] == "WIRE":
            fixture["wires"].append({"call": int(parts[1]), "source_start": int(parts[2]),
                                     "frames_count": int(parts[3]), "timestamp_us": int(parts[4]),
                                     "payload_hex": parts[5]})
        elif parts[0] == "TAIL":
            fixture["finish_tail"] = {"frames_count": int(parts[1]), "payload_hex": parts[2]}
        elif parts[0] == "WRITE":
            writes.append({"call": int(parts[1]), "flac_frame": int(parts[2]),
                           "blocksize": int(parts[3]), "byte_offset": int(parts[4]),
                           "bytes": int(parts[5]), "source_start": int(parts[6])})
        else:
            raise ValueError(line)
    fixture["header_callbacks"] = [w for w in writes if w["blocksize"] == 0]
    for wire in fixture["wires"]:
        wire["frames"] = [w for w in writes if w["call"] == wire["call"] and w["blocksize"]]
    tail = fixture["finish_tail"]
    tail["source_start"] = sum(w["frames_count"] for w in fixture["wires"])
    tail["frames"] = [w for w in writes if w["call"] == len(fixture["inputs"]) and w["blocksize"]]
    for item in [*fixture["wires"], tail]:
        for frame in item["frames"]:
            frame["pcm_sha256"] = pcm_hash(frame["source_start"], frame["blocksize"])
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps(fixture, indent=2) + "\n")
    print(f"generated {OUTPUT.name}: {len(fixture['wires'])} wire messages, {tail['frames_count']} finish-only frames")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapcast-source", required=True, type=Path)
    generate(parser.parse_args().snapcast_source)
