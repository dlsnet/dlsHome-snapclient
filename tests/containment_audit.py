#!/usr/bin/env python3
"""Check that maintained firmware and installer paths cannot expose old images."""
from pathlib import Path


root = Path(__file__).resolve().parents[1]
main = (root / "main/main.c").read_text()
cmake = (root / "main/CMakeLists.txt").read_text()
mdns = (root / "components/net_functions/net_functions.c").read_text()
defaults = (root / "sdkconfig.defaults").read_text()
installer = (root / "installer/index.html").read_text()
published = (root / "docs/index.html").read_text()

assert "ota_server_task" not in main
assert '"ota_server.h"' not in main
assert "ota_server" not in cmake
assert 'mdns_service_add(NULL, "_http", "_tcp", 8032' not in mdns
assert "ESP32 SNAPcast client OTA" not in mdns
assert "CONFIG_ESP_HTTPS_OTA_ALLOW_HTTP=y" not in defaults
for page in (installer, published):
    assert "esp-web-install-button" not in page
    assert "manifest-dlshome-" not in page
assert not list((root / "docs/artifacts").glob("*.bin"))
assert not list((root / "docs/artifacts").glob("manifest-dlshome-*.json"))
assert not (root / "docs/artifacts/manifest").exists()

print("Maintained OTA and stale installer entry points are absent")
