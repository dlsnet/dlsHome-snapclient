"""Check the FLAC decoder task stack against the target's read_frame_ frame."""

import re
import shutil
import subprocess
import sys
from pathlib import Path


root = Path(__file__).resolve().parents[1]
source = (root / "main/main.c").read_text()
match = re.search(r"#define FLAC_DECODER_TASK_STACK_SIZE \((\d+) \* 1024\)", source)
assert match, "missing FLAC decoder task stack size"
stack_bytes = int(match.group(1)) * 1024
assert re.search(r"xTaskCreatePinnedToCore\(\s*&flac_decoder_task,.*?"
                 r"FLAC_DECODER_TASK_STACK_SIZE", source, re.S), "decoder task does not use stack budget"

build = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "build-release-wifi"
objects = list(build.glob("esp-idf/flac/**/stream_decoder.c.obj"))
assert len(objects) == 1, f"expected one compiled FLAC decoder in {build}"
objdump = shutil.which("xtensa-esp32s3-elf-objdump")
if objdump is None:
    tools = list(Path.home().glob(".espressif/tools/xtensa-esp-elf/*/xtensa-esp-elf/bin/xtensa-esp32s3-elf-objdump"))
    assert len(tools) == 1, "Xtensa objdump unavailable"
    objdump = str(tools[0])
disassembly = subprocess.check_output([objdump, "-d", str(objects[0])], text=True)
frame = re.search(r"<read_frame_>:\s*\n\s*0:\s*[0-9a-f]+\s+entry\s+a1,\s*(0x[0-9a-f]+|\d+)", disassembly)
assert frame, "cannot measure read_frame_ Xtensa stack frame"
frame_bytes = int(frame.group(1), 0)
assert stack_bytes >= frame_bytes + 8 * 1024, (
    f"FLAC decoder stack {stack_bytes} leaves less than 8 KiB above "
    f"read_frame_ frame {frame_bytes}"
)
print(f"FLAC decoder stack {stack_bytes}, read_frame_ frame {frame_bytes}, headroom {stack_bytes - frame_bytes}")
