#!/usr/bin/env python3
"""Check the local USB tool's frame format and secret-free output."""
import contextlib
import importlib.util
import io
from pathlib import Path
import sys

path = Path(__file__).resolve().parents[1] / "tools/commission_device.py"
spec = importlib.util.spec_from_file_location("commission_device", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
secret = "correctpassword"
fingerprint = bytes(range(32))


class Port:
    def __init__(self):
        self.reply = b""
        self.commands = []

    def write(self, data):
        assert data[:8] == module.MAGIC
        assert len(data) == 10 + int.from_bytes(data[8:10], "little")
        command = data[10]
        self.commands.append(command)
        assert command == 1 or data[11:] == secret.encode()
        payload = bytes([command, 0]) + (fingerprint if command == 1 else b"")
        self.reply = module.MAGIC + len(payload).to_bytes(2, "little") + payload

    def flush(self):
        pass

    def read(self, size):
        chunk, self.reply = self.reply[:size], self.reply[size:]
        return chunk


port = Port()
@contextlib.contextmanager
def fake_serial(_):
    yield port

module.serial_port = fake_serial
module.getpass.getpass = lambda _: secret
sys.argv = [str(path), "/dev/fake"]
stdout, stderr = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
    assert module.main() == 0
assert port.commands == [1, 2]
assert secret not in stdout.getvalue() + stderr.getvalue()
assert fingerprint.hex() in stdout.getvalue()
assert "Enrollment complete" in stdout.getvalue()
print("USB commissioning frames and secret-free output pass")
