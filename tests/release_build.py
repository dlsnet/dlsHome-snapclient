"""Host checks for credential-free development and release builds."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run_case(pipeline, *, release=True, base_edit="", overlay_edit="", existing_config="",
             idf_append="", sequence="0000000001", key_inside=False, dirty=False,
             activation_fails=False):
    with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as key_temp:
        root = Path(temp)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        key = Path(key_temp) / "test.pem"
        key.write_text("test-only-placeholder")
        if key_inside:
            key = root / "test.pem"
            key.write_text("test-only-placeholder")
        for name in ("build_pipeline.sh", "sdkconfig.defaults", "sdkconfig.overlay.wifi", "sdkconfig.overlay.ethernet"):
            shutil.copy2(ROOT / name, root / name)
        base = root / "sdkconfig.defaults"
        base.write_text(base.read_text() + base_edit)
        overlay = root / f"sdkconfig.overlay.{pipeline}"
        overlay.write_text(overlay.read_text() + overlay_edit)
        (root / "sdkconfig.local.wifi").write_text('CONFIG_WIFI_SSID="LOCAL_SENTINEL"\nCONFIG_WIFI_PASSWORD="LOCAL_SECRET_SENTINEL"\n')
        (root / "sdkconfig.release").write_text((ROOT / "sdkconfig.release").read_text() if (ROOT / "sdkconfig.release").exists() else "")
        tracked = ["build_pipeline.sh", "sdkconfig.defaults", "sdkconfig.overlay.wifi",
                   "sdkconfig.overlay.ethernet", "sdkconfig.release", "dependencies.lock", "tools"]
        (root / "dependencies.lock").write_text("dependencies: {}\n")
        (root / "tools").mkdir()
        shutil.copy2(ROOT / "tools/release_inputs.py", root / "tools/release_inputs.py")
        subprocess.run(["git", "-C", str(root), "add", *tracked], check=True)
        commit = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "commit", "-qm", "initial"]
        subprocess.run(["git", "-C", str(root), *commit], check=True)
        revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        if dirty:
            base.write_text(base.read_text() + "# edit after commit\n")
        idf = Path(key_temp) / "idf"
        subprocess.run(["git", "init", "-q", str(idf)], check=True)
        (idf / "export.sh").write_text("return 9\n" if activation_fails else "")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "idf.py"
        fake.write_text("#!/bin/sh\nfor arg in \"$@\"; do\n"
                        "  case \"$arg\" in -DSDKCONFIG=*) cfg=${arg#*=};; esac\n"
                        "done\n"
                        'if [ "$AUDIT_SIGNED_BUILD" = true ]; then\n'
                        '  test "$(pwd -P)" = "$AUDIT_SOURCE_SNAPSHOT" || exit 70\n'
                        '  test ! -e sdkconfig.local.wifi || exit 71\n'
                        '  test "$(cd "$IDF_PATH" && pwd -P)" = "$AUDIT_IDF_SNAPSHOT" || exit 72\n'
                        '  test -z "${EXTRA_CPPFLAGS+x}${SDKCONFIG_DEFAULTS+x}" || exit 73\n'
                        'else\n'
                        '  test "$EXTRA_CPPFLAGS" = "-DLOCAL_FLAG" || exit 74\n'
                        'fi\n' + (f"printf '%s\\n' '{idf_append}' >> \"$cfg\"\n" if idf_append else "") +
                        "exit 0\n")
        fake.chmod(0o755)
        (idf / "tools").mkdir()
        shutil.copy2(fake, idf / "tools/idf.py")
        subprocess.run(["git", "-C", str(idf), "add", "export.sh", "tools/idf.py"], check=True)
        subprocess.run(["git", "-C", str(idf), *commit], check=True)
        build = root / f"build-{'release-' if release else ''}{pipeline}"
        build.mkdir()
        (build / "stale").write_text("old")
        if existing_config:
            (build / f"sdkconfig.{pipeline}").write_text(existing_config)
        env = os.environ.copy()
        env.update(IDF_PATH=str(idf), PATH=f"{bin_dir}:{Path(sys.executable).parent}:{env['PATH']}",
                   RELEASE_SEQUENCE=sequence, RELEASE_SIGNING_KEY=str(key),
                   AUDIT_SIGNED_BUILD="true" if release else "false",
                   AUDIT_SOURCE_SNAPSHOT=str((build / "source").resolve()),
                   AUDIT_IDF_SNAPSHOT=str((build / "idf").resolve()),
                   EXTRA_CPPFLAGS="-DLOCAL_FLAG", SDKCONFIG_DEFAULTS="local.defaults")
        args = [str(root / "build_pipeline.sh"), "release", pipeline] if release else [str(root / "build_pipeline.sh"), pipeline]
        result = subprocess.run(args, cwd=root,
                                env=env, text=True, capture_output=True)
        assert not build.with_name(build.name + ".lock").exists()
        if result.returncode == 0 and release:
            inputs = json.loads((build / "release-inputs.json").read_text())
            assert inputs["source_commit"] == revision
        config = (build / f"sdkconfig.{pipeline}").read_text() if (build / f"sdkconfig.{pipeline}").exists() else ""
        return result, config, (build / "stale").exists()


for pipeline in ("wifi", "ethernet"):
    result, config, stale = run_case(pipeline)
    assert result.returncode == 0, (pipeline, result.returncode, result.stdout, result.stderr)
    assert not stale, pipeline
    assert "LOCAL_SENTINEL" not in config and "LOCAL_SECRET_SENTINEL" not in config
    assert "LOCAL_SENTINEL" not in result.stdout + result.stderr
    assert "LOCAL_SECRET_SENTINEL" not in result.stdout + result.stderr
    assert "CONFIG_ENABLE_WIFI_PROVISIONING=y" in config
    assert "CONFIG_LWIP_TCP_OOSEQ_MAX_PBUFS=0" in config
    assert "# CONFIG_SNAPSERVER_USE_MDNS is not set" in config
    assert ("CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP=y" in config) == (pipeline == "wifi")
    assert ("CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC=y" in config) == (pipeline == "wifi")
    assert ("CONFIG_ESP_WIFI_STATIC_TX_BUFFER_NUM=8" in config) == (pipeline == "wifi")
    assert "CONFIG_ESP_CONSOLE_NONE=y" in config
    assert "CONFIG_ESP_CONSOLE_SECONDARY_NONE=y" in config
    assert "CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y" not in config
    assert "CONFIG_ESP_CONSOLE_SECONDARY_USB_SERIAL_JTAG=y" not in config
    for key in ("ALWAYS", "ON_POWER_ON", "IN_DEEP_SLEEP"):
        assert f"# CONFIG_BOOTLOADER_SKIP_VALIDATE_{key} is not set" in config
        assert f"CONFIG_BOOTLOADER_SKIP_VALIDATE_{key}=y" not in config

for change in ('CONFIG_WIFI_PASSWORD="CANARY_SECRET"\n', 'CONFIG_IDF_TARGET="esp32c6"\n',
               'CONFIG_ESPTOOLPY_FLASHSIZE_8MB=y\n', 'CONFIG_ESPTOOLPY_FLASHSIZE="8MB"\n',
               'CONFIG_DAC_TAS5805M=y\n'):
    result, config, _ = run_case("wifi", overlay_edit=change)
    assert result.returncode != 0, change.split("=")[0]
    assert "CANARY_SECRET" not in result.stdout + result.stderr
    assert "CANARY_SECRET" not in config, "rejected credential persisted in release output"

result, config, _ = run_case("wifi", overlay_edit='CONFIG_WIFI_PASSWORD="CANARY_SECRET"\n',
                             existing_config='CONFIG_WIFI_PASSWORD="OLD_SECRET"\n')
assert result.returncode != 0
assert "OLD_SECRET" not in config, "rejected release retained stale credential output"

result, _, _ = run_case("wifi", idf_append="CONFIG_BOOTLOADER_SKIP_VALIDATE_ON_POWER_ON=y")
assert result.returncode != 0, "effective boot validation bypass was accepted"

for sequence in ("0000000000", "1", "not-a-release"):
    result, _, _ = run_case("wifi", sequence=sequence)
    assert result.returncode != 0, "malformed release sequence was accepted"

result, _, _ = run_case("wifi", key_inside=True)
assert result.returncode != 0, "project-local signing key was accepted"

result, _, _ = run_case("wifi", dirty=True)
assert result.returncode != 0 and "tracked source changes" in result.stderr
result, _, _ = run_case("wifi", activation_fails=True)
assert result.returncode != 0

for pipeline in ("wifi", "ethernet"):
    result, config, _ = run_case(pipeline, release=False)
    assert result.returncode == 0, result.stderr
    assert "LOCAL_SENTINEL" not in config and "LOCAL_SECRET_SENTINEL" not in config
    assert "CONFIG_WIFI_SSID" not in config and "CONFIG_WIFI_PASSWORD" not in config
    assert "CONFIG_ENABLE_WIFI_PROVISIONING=y" in config
    assert "CONFIG_IMPROV_USB_SERIAL_JTAG=y" in config
    assert "CONFIG_ESP_CONSOLE_NONE=y" in config
    assert "CONFIG_ESP_CONSOLE_SECONDARY_NONE=y" in config
    result, config, _ = run_case(pipeline, release=False,
                                 overlay_edit='CONFIG_WIFI_PASSWORD="CANARY_SECRET"\n')
    assert result.returncode != 0
    assert "CANARY_SECRET" not in config + result.stdout + result.stderr

for pipeline in ("wifi", "ethernet"):
    ignored = subprocess.run(["git", "check-ignore", "--no-index", f"build-release-{pipeline}/snapclient.bin"],
                             cwd=ROOT, capture_output=True, text=True)
    assert ignored.returncode == 0, f"generated {pipeline} release output is not ignored"

print("release build host checks passed")
