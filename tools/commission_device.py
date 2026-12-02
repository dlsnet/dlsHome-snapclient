#!/usr/bin/env python3
"""Enroll a local Snapclient administrator over its USB Serial/JTAG port."""
import argparse
from contextlib import contextmanager
import getpass
import os
import select
import sys
import termios
import time
import tty

MAGIC = b"SNAPADM1"


@contextmanager
def serial_port(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    original = None
    try:
        original = termios.tcgetattr(fd)
        tty.setraw(fd)
        settings = termios.tcgetattr(fd)
        settings[4] = settings[5] = termios.B115200
        termios.tcsetattr(fd, termios.TCSANOW, settings)

        class Port:
            def write(self, data):
                while data:
                    if not select.select([], [fd], [], 2)[1]:
                        raise TimeoutError("USB write timed out")
                    data = data[os.write(fd, data):]

            def flush(self):
                pass

            def read(self, size):
                return os.read(fd, size) if select.select([fd], [], [], 0.1)[0] else b""

        yield Port()
    finally:
        if original is not None:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, original)
            except termios.error:
                pass
        os.close(fd)


def exchange(port, command, data=b"", timeout=5):
    payload = bytes([command]) + data
    port.write(MAGIC + len(payload).to_bytes(2, "little") + payload)
    port.flush()
    deadline = time.monotonic() + timeout
    buffer = bytearray()
    while time.monotonic() < deadline:
        chunk = port.read(128)
        buffer.extend(chunk)
        start = buffer.find(MAGIC)
        if start < 0:
            del buffer[:-7]
            continue
        del buffer[:start]
        if len(buffer) < 10:
            continue
        length = int.from_bytes(buffer[8:10], "little")
        if not 2 <= length <= 34:
            del buffer[0]
            continue
        if len(buffer) < 10 + length:
            continue
        response = bytes(buffer[10:10 + length])
        if response[0] == command:
            return response[1], response[2:]
        del buffer[:10 + length]
    raise TimeoutError("Device response timed out")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="local USB Serial/JTAG port")
    args = parser.parse_args()
    try:
        with serial_port(args.port) as port:
            status, fingerprint = exchange(port, 1)
            if status or len(fingerprint) != 32:
                raise RuntimeError("Fingerprint unavailable")
            print("Certificate SHA-256:", fingerprint.hex())
            password = getpass.getpass("Administrator password: ").encode("utf-8")
            if not 12 <= len(password) <= 64:
                raise ValueError("Password must be 12–64 UTF-8 bytes")
            status, _ = exchange(port, 2, password, timeout=45)
            print("Enrollment complete" if status == 0 else "Enrollment refused")
            return 0 if status == 0 else 1
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
