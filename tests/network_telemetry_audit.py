#!/usr/bin/env python3
"""Check the release UART event whitelist and real diagnostics line parser."""
from pathlib import Path
import importlib.util
import re

root = Path(__file__).resolve().parents[1]
source = (root / "components/lightsnapcast/release_telemetry.c").read_text()
header = (root / "components/lightsnapcast/include/release_telemetry.h").read_text()
main = (root / "main/main.c").read_text()
spec = importlib.util.spec_from_file_location("stream_validation", root / "tests/stream_validation.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

events = dict(re.findall(r'case (TELEMETRY_[A-Z_]+):\s*n = snprintf\(line, sizeof\(line\), "([^"\\]+)\\n"\); break;', source))
network = {line for line in events.values() if line.startswith("net ")}
reconnect = {line for line in events.values() if line.startswith("socket reconnect=")}
assert network == module.Diagnostics.network_lines
assert reconnect == module.Diagnostics.reconnect_lines
assert all(len(line) + 1 < 96 for line in network | reconnect)
assert all(token not in " ".join(network | reconnect).lower()
           for token in ("ssid", "password", "mac=", "addr=", "ip-address"))
assert all(name in header for name in events)
assert all(name in main for name in events if name.startswith("TELEMETRY_BOOT_") or
           name.startswith("TELEMETRY_RECONNECT_") or name.endswith("WAITING_IP"))
assert main.index("telemetry_init();") < main.index("telemetry_event(TELEMETRY_BOOT_")
reset = main.index("uint32_t reset_reason = (uint32_t)esp_reset_reason();")
assert main.index("telemetry_init();") < reset < main.index("telemetry_event(TELEMETRY_BOOT_")
assert main.count("telemetry_event(TELEMETRY_BOOT_WIFI, reset_reason);") == 1
assert main.count("telemetry_event(TELEMETRY_BOOT_ETHERNET, reset_reason);") == 1
assert "eth_has_link()" in main and "ETH_LINK_BIT" in (root / "components/eth_interface/eth_interface.c").read_text()

class Serial:
    def __init__(self):
        self.data = bytearray()

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, count):
        data = self.data[:count]
        del self.data[:count]
        return bytes(data)

port = Serial()
diag = module.Diagnostics(port)
port.data.extend(b"net boot=ether")
diag.poll()
assert diag.reboots == 0 and not any(diag.network_events.values())
port.data.extend(b"net\nnet eth=link-down\nnet eth=waiting-ip\n"
                 b"net eth=waiting-ip\nsocket reconnect=eth-change\n"
                 b"socket reconnect=unknown\nnet eth=ip-ready\n")
diag.poll()
assert diag.reboots == 1  # The split boot marker is accepted; unknown lines are not.
assert diag.network_events["net eth=waiting-ip"] == 2
assert diag.network_events["net eth=link-down"] == 1
assert diag.network_events["net eth=ip-ready"] == 1
assert diag.reconnect_reasons["socket reconnect=eth-change"] == 1
assert sum(diag.reconnect_reasons.values()) == 1
port.data.extend(b"net boot=ethernet\n")
diag.poll()
assert diag.reboots == 2 and diag.network_events["net boot=ethernet"] == 2
print("Network telemetry whitelist and parser checks pass")
