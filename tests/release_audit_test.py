"""Small synthetic checks for the release artifact audit; run with ESP-IDF Python."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives import serialization

from esptool.bin_image import ESP32S3FirmwareImage, ImageSegment
from release_audit import audit, image


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(os.environ["IDF_PATH"]) / "components/partition_table"))
ELF = b"synthetic ELF for descriptor binding"
IDF_VERSION = "v6.1.1"


def firmware(descriptor=False, version=None, chip_id=9, extra_bytes=0, name="s3pcm5102a-p1-eth"):
    image = ESP32S3FirmwareImage()
    image.flash_size_freq = 0x4F  # 16 MB
    image.chip_id = chip_id
    payload = bytearray(256 + extra_bytes)
    if descriptor:
        payload[:4] = b"\x32\x54\xcd\xab"
        payload[16:48] = (version or "s0000000001-g" + subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "--short=12", "HEAD"], text=True).strip()).encode().ljust(32, b"\0")
        payload[48:80] = name.encode().ljust(32, b"\0")
        payload[112:144] = IDF_VERSION.encode().ljust(32, b"\0")
        payload[144:176] = hashlib.sha256(ELF).digest()
    image.segments = [ImageSegment(0x3c080020, bytes(payload))]
    data = bytearray(image.save(None))
    if chip_id != 9:
        data[12:14] = chip_id.to_bytes(2, "little")
        image_hash = hashlib.sha256(data[:-32]).digest()
        data[-32:] = image_hash
    return bytes(data)


def fixture(root, transport="ethernet", signing_key=None, sequence="0000000001"):
    from gen_esp32part import PartitionTable

    build = root / "build"
    stage = root / "stage"
    build.mkdir()
    stage.mkdir()
    key = root / "development-signing-key.pem"
    if signing_key is None:
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        key.write_bytes(private.private_bytes(serialization.Encoding.PEM,
                        serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()))
    else:
        key.write_bytes(signing_key.read_bytes())
    key.chmod(0o600)
    version = "s" + sequence + "-g" + subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "--short=12", "HEAD"], text=True).strip()
    unsigned = root / "unsigned.bin"
    unsigned.write_bytes(firmware(True, version, name=f"s3pcm5102a-p1-{'wifi' if transport == 'wifi' else 'eth'}"))
    signed = root / "signed.bin"
    subprocess.run([sys.executable, "-m", "espsecure", "sign-data", "--version", "2",
                    "--keyfile", str(key), "--output", str(signed), str(unsigned)],
                   check=True, capture_output=True)
    files = {
        0: ("bootloader/bootloader.bin", firmware()),
        0x8000: ("partition_table/partition-table.bin", PartitionTable.from_csv(
            "nvs,data,nvs,0x9000,16K,\n"
            "otadata,data,ota,0xd000,8K,\n"
            "phy_init,data,phy,0xf000,4K,\n"
            "ota_0,app,ota_0,0x10000,1728K,\n"
            "ota_1,app,ota_1,0x1c0000,1728K,\n"
            "storage,data,spiffs,0x370000,576K,\n").to_binary()),
        0xd000: ("ota_data_initial.bin", bytes(0x2000)),
        0x10000: ("snapclient.bin", signed.read_bytes()),
        0x370000: ("storage.bin", bytes(1024)),
    }
    roles = {"bootloader": 0, "partition-table": 0x8000, "otadata": 0xd000,
             "app": 0x10000, "storage": 0x370000}
    for offset, (name, data) in files.items():
        path = build / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        (stage / f"part-{offset:x}.bin").write_bytes(data)
    args = {"flash_files": {hex(offset): name for offset, (name, _) in files.items()},
            "extra_esptool_args": {"chip": "esp32s3"}}
    args.update({role: {"offset": hex(offset), "file": files[offset][0]}
                 for role, offset in roles.items()})
    (build / "flasher_args.json").write_text(json.dumps(args))
    (build / "flash_args").write_text("--flash-size detect\n" + "\n".join(
        f"{hex(offset)} {name}" for offset, (name, _) in files.items()))
    (build / "project_description.json").write_text(json.dumps({
        "target": "esp32s3", "build_dir": str(build), "config_file": str(build / "sdkconfig.ethernet"),
        "project_path": str(ROOT), "idf_path": os.environ["IDF_PATH"],
        "project_name": f"s3pcm5102a-p1-{'wifi' if transport == 'wifi' else 'eth'}",
        "project_version": version, "git_revision": IDF_VERSION,
        "app_elf": "snapclient.elf"}))
    (build / "snapclient.elf").write_bytes(ELF)
    (build / "sdkconfig.ethernet").write_text(
        'CONFIG_IDF_TARGET="esp32s3"\nCONFIG_ESPTOOLPY_FLASHSIZE="16MB"\n'
        "CONFIG_PARTITION_TABLE_OFFSET=0x8000\n"
        "CONFIG_ENABLE_WIFI_PROVISIONING=y\n"
        "CONFIG_LWIP_TCP_OOSEQ_MAX_PBUFS=0\n"
        "# CONFIG_SNAPSERVER_USE_MDNS is not set\n"
        "CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP=y\n"
        "CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC=y\n"
        "CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT=y\n"
        "CONFIG_SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT=y\n"
        "CONFIG_SECURE_SIGNED_APPS_RSA_SCHEME=y\n"
        "CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES=y\n"
        f'CONFIG_SECURE_BOOT_SIGNING_KEY="{key}"\n'
        "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y\n"
        "# CONFIG_SECURE_BOOT is not set\n"
        "# CONFIG_SECURE_FLASH_ENC_ENABLED is not set\n" + "".join(
            f"# CONFIG_BOOTLOADER_SKIP_VALIDATE_{suffix} is not set\n"
            for suffix in ("ALWAYS", "ON_POWER_ON", "IN_DEEP_SLEEP")))
    bootconfig = build / "bootloader/config/sdkconfig.h"
    bootconfig.parent.mkdir(parents=True)
    bootconfig.write_text("#define CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT 1\n"
                          "#define CONFIG_SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT 1\n"
                          "#define CONFIG_SECURE_SIGNED_APPS_RSA_SCHEME 1\n"
                          "#define CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE 1\n")
    manifest = {"version": version,
                "source_revision": subprocess.check_output(
                    ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip(),
                "project_name": f"s3pcm5102a-p1-{'wifi' if transport == 'wifi' else 'eth'}",
                "builds": [{"chipFamily": "ESP32-S3", "parts": [
        {"offset": hex(offset), "path": f"part-{offset:x}.bin",
         "sha256": hashlib.sha256(data).hexdigest()}
        for offset, (_, data) in files.items()]}]}
    (stage / "manifest.json").write_text(json.dumps(manifest))
    return build, stage


class ReleaseAuditTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.build, self.stage = fixture(Path(self.temp.name))

    def check(self, forbidden_config=None):
        revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                           text=True).strip()
        with contextlib.redirect_stdout(io.StringIO()):
            audit(self.build, self.stage, Path("manifest.json"), forbidden_config, revision)

    def rejects(self, expected):
        with self.assertRaisesRegex(ValueError, expected):
            self.check()

    def signed_app(self, *, version=None, extra_bytes=0):
        unsigned = Path(self.temp.name) / "replacement-unsigned.bin"
        signed = Path(self.temp.name) / "replacement-signed.bin"
        unsigned.write_bytes(firmware(True, version, extra_bytes=extra_bytes))
        subprocess.run([sys.executable, "-m", "espsecure", "sign-data", "--version", "2",
                        "--keyfile", str(Path(self.temp.name) / "development-signing-key.pem"),
                        "--output", str(signed), str(unsigned)], check=True, capture_output=True)
        (self.build / "snapclient.bin").write_bytes(signed.read_bytes())

    def test_valid(self):
        self.check()

    def test_stale_descriptor(self):
        self.signed_app(version="old1234")
        self.rejects("stale")

    def test_wrong_source_revision(self):
        with self.assertRaisesRegex(ValueError, "source revision"):
            with contextlib.redirect_stdout(io.StringIO()):
                audit(self.build, self.stage, Path("manifest.json"),
                      source_revision="abcdef0123456789")

    def test_invented_full_revision_with_matching_prefix(self):
        short = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "--short=7", "HEAD"],
            text=True).strip()
        invented = short + "0" * (40 - len(short))
        with self.assertRaisesRegex(ValueError, "source revision"):
            with contextlib.redirect_stdout(io.StringIO()):
                audit(self.build, self.stage, Path("manifest.json"),
                      source_revision=invented)

    def test_mutable_manifest_version(self):
        path = self.stage / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["version"] = "latest"
        path.write_text(json.dumps(manifest))
        self.rejects("not frozen")

    def test_unsigned_image(self):
        (self.build / "snapclient.bin").write_bytes(firmware(True))
        self.rejects("missing signature")

    def test_wrong_identity(self):
        project = self.build / "project_description.json"
        document = json.loads(project.read_text())
        document["project_name"] = "s3pcm5102a-p1-wifi"
        project.write_text(json.dumps(document))
        self.rejects("project mismatch")

    def test_malformed_sequence(self):
        self.signed_app(version="legacy")
        project = self.build / "project_description.json"
        document = json.loads(project.read_text())
        document["project_version"] = "legacy"
        project.write_text(json.dumps(document))
        self.rejects("malformed or legacy")

    def test_zero_sequence(self):
        self.signed_app(version="s0000000000-g123456789abc")
        project = self.build / "project_description.json"
        document = json.loads(project.read_text())
        document["project_version"] = "s0000000000-g123456789abc"
        project.write_text(json.dumps(document))
        self.rejects("malformed or legacy")

    def test_duplicate_sequence(self):
        with self.assertRaisesRegex(ValueError, "duplicate or decreasing"):
            audit(self.build, previous_sequence="0000000001")

    def test_decreasing_sequence(self):
        with self.assertRaisesRegex(ValueError, "duplicate or decreasing"):
            audit(self.build, previous_sequence="0000000002")

    def test_bootloader_rollback_mismatch(self):
        header = self.build / "bootloader/config/sdkconfig.h"
        header.write_text(header.read_text().replace(
            "#define CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE 1", ""))
        self.rejects("bootloader signing/rollback config mismatch")

    def test_signed_snapshot_uses_workspace_comparison_config(self):
        project_path = self.build / "project_description.json"
        project = json.loads(project_path.read_text())
        project["project_path"] = str(self.build / "source")
        (self.build / "source").mkdir()
        project_path.write_text(json.dumps(project))
        comparison = self.build.parent / "sdkconfig.local.wifi"
        comparison.write_text('CONFIG_WIFI_PASSWORD="SNAPSHOT_CREDENTIAL_CANARY"\n')
        (self.build / "storage.bin").write_bytes(b"SNAPSHOT_CREDENTIAL_CANARY")
        with self.assertRaisesRegex(ValueError, "known credential bytes"):
            audit(self.build)

    def test_missing_explicit_comparison_config_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "comparison config is missing"):
            audit(self.build, forbidden_config=self.build / "missing.wifi")

    def test_bootloader_signing_mismatch(self):
        header = self.build / "bootloader/config/sdkconfig.h"
        header.write_text(header.read_text().replace(
            "#define CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT 1", ""))
        self.rejects("bootloader signing/rollback config mismatch")

    def test_effective_signing_disabled(self):
        config = self.build / "sdkconfig.ethernet"
        config.write_text(config.read_text().replace(
            "CONFIG_SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT=y",
            "# CONFIG_SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT is not set"))
        self.rejects("release signing/rollback disabled")

    def test_effective_ooseq_cap_reenabled(self):
        config = self.build / "sdkconfig.ethernet"
        config.write_text(config.read_text().replace(
            "CONFIG_LWIP_TCP_OOSEQ_MAX_PBUFS=0",
            "CONFIG_LWIP_TCP_OOSEQ_MAX_PBUFS=4"))
        self.rejects("out-of-order queue cap")

    def test_snapserver_mdns_reenabled(self):
        config = self.build / "sdkconfig.ethernet"
        config.write_text(config.read_text().replace(
            "# CONFIG_SNAPSERVER_USE_MDNS is not set", "CONFIG_SNAPSERVER_USE_MDNS=y"))
        self.rejects("mDNS discovery re-enabled")

    def test_wifi_network_buffers_internal(self):
        for index, key in enumerate(("CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP",
                                     "CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC")):
            root = Path(self.temp.name) / f"wifi{index}"
            root.mkdir()
            self.build, self.stage = fixture(root, transport="wifi")
            config = self.build / "sdkconfig.ethernet"
            config.write_text(config.read_text().replace(f"{key}=y", f"# {key} is not set"))
            self.rejects("not in PSRAM")

    def test_trailing_signed_data(self):
        path = self.build / "snapclient.bin"
        path.write_bytes(path.read_bytes() + b"extra")
        self.rejects("trailing bytes")

    def test_staged_key_material(self):
        key = Path(self.temp.name) / "development-signing-key.pem"
        (self.stage / "accidental.pem").write_bytes(key.read_bytes())
        self.rejects("key or credential material")

    def test_staged_parser_delimiters_are_not_private_key_material(self):
        artifact = self.stage / "parser-strings.bin"
        artifact.write_bytes(b"-----BEGIN PRIVATE KEY-----\0-----END PRIVATE KEY-----\0"
                             b"-----BEGIN RSA PRIVATE KEY-----\0-----END RSA PRIVATE KEY-----\0"
                             b"-----BEGIN EC PRIVATE KEY-----\0-----END EC PRIVATE KEY-----")
        self.check()

        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ec_key = ec.generate_private_key(ec.SECP256R1())
        for key, format in ((other_key, serialization.PrivateFormat.PKCS8),
                            (other_key, serialization.PrivateFormat.TraditionalOpenSSL),
                            (ec_key, serialization.PrivateFormat.TraditionalOpenSSL)):
            with self.subTest(format=format, key=type(key).__name__):
                artifact.write_bytes(key.private_bytes(serialization.Encoding.PEM, format,
                                     serialization.NoEncryption()))
                self.rejects("key or credential material")

    def test_staged_credential_material(self):
        private = Path(self.temp.name) / "private-config"
        private.write_text('CONFIG_WIFI_PASSWORD="synthetic-secret"\n')
        (self.stage / "notes.txt").write_bytes(b"synthetic-secret")
        with self.assertRaisesRegex(ValueError, "key or credential material"):
            self.check(private)

    def test_wrong_target(self):
        args = json.loads((self.build / "flasher_args.json").read_text())
        args["extra_esptool_args"]["chip"] = "esp32c6"
        (self.build / "flasher_args.json").write_text(json.dumps(args))
        self.rejects("target")

    def test_wrong_image_target(self):
        (self.build / "snapclient.bin").write_bytes(firmware(True, chip_id=5))
        self.rejects("chip target")

    def test_hash_mismatch(self):
        (self.stage / "part-10000.bin").write_bytes(b"wrong")
        self.rejects("hash mismatch")

    def test_declared_manifest_hash_mismatch(self):
        path = self.stage / "manifest.json"
        document = json.loads(path.read_text())
        document["builds"][0]["parts"][3]["sha256"] = "0" * 64
        path.write_text(json.dumps(document))
        self.rejects("manifest declared hash mismatch")

    def test_partition_overflow(self):
        path = self.build / "snapclient.bin"
        self.signed_app(extra_bytes=1728 * 1024)
        image(path, "esp32s3", Path(self.temp.name) / "development-signing-key.pem")
        self.rejects("does not fit")

    def test_missing_second_ota_slot(self):
        from gen_esp32part import PartitionTable

        path = self.build / "partition_table/partition-table.bin"
        path.write_bytes(PartitionTable.from_csv(
            "nvs,data,nvs,0x9000,16K,\n"
            "otadata,data,ota,0xd000,8K,\n"
            "ota_0,app,ota_0,0x10000,1728K,\n"
            "storage,data,spiffs,0x370000,576K,\n").to_binary())
        (self.stage / "part-8000.bin").write_bytes(path.read_bytes())
        self.rejects("fixed partition layout")

    def test_wrong_second_ota_slot_size(self):
        from gen_esp32part import PartitionTable

        path = self.build / "partition_table/partition-table.bin"
        path.write_bytes(PartitionTable.from_csv(
            "nvs,data,nvs,0x9000,16K,\n"
            "otadata,data,ota,0xd000,8K,\n"
            "ota_0,app,ota_0,0x10000,1728K,\n"
            "ota_1,app,ota_1,0x1c0000,1664K,\n"
            "storage,data,spiffs,0x370000,576K,\n").to_binary())
        (self.stage / "part-8000.bin").write_bytes(path.read_bytes())
        self.rejects("fixed partition layout")

    def test_changed_nvs_size(self):
        from gen_esp32part import PartitionTable

        path = self.build / "partition_table/partition-table.bin"
        path.write_bytes(PartitionTable.from_csv(
            "nvs,data,nvs,0x9000,12K,\n"
            "otadata,data,ota,0xd000,8K,\n"
            "phy_init,data,phy,0xf000,4K,\n"
            "ota_0,app,ota_0,0x10000,1728K,\n"
            "ota_1,app,ota_1,0x1c0000,1728K,\n"
            "storage,data,spiffs,0x370000,576K,\n").to_binary())
        (self.stage / "part-8000.bin").write_bytes(path.read_bytes())
        self.rejects("fixed partition layout")

    def test_swapped_nvs_and_otadata(self):
        from gen_esp32part import PartitionTable

        path = self.build / "partition_table/partition-table.bin"
        path.write_bytes(PartitionTable.from_csv(
            "otadata,data,ota,0x9000,8K,\n"
            "nvs,data,nvs,0xb000,16K,\n"
            "phy_init,data,phy,0xf000,4K,\n"
            "ota_0,app,ota_0,0x10000,1728K,\n"
            "ota_1,app,ota_1,0x1c0000,1728K,\n"
            "storage,data,spiffs,0x370000,576K,\n").to_binary())
        (self.stage / "part-8000.bin").write_bytes(path.read_bytes())
        self.rejects("fixed partition layout")

    def test_partition_table_flash_offset(self):
        path = self.build / "flasher_args.json"
        args = json.loads(path.read_text())
        args["flash_files"]["0x7000"] = args["flash_files"].pop("0x8000")
        args["partition-table"]["offset"] = "0x7000"
        path.write_text(json.dumps(args))
        flash_args = self.build / "flash_args"
        flash_args.write_text(flash_args.read_text().replace("0x8000", "0x7000"))
        self.rejects("partition table offset mismatch")

    def test_missing_file(self):
        (self.stage / "part-8000.bin").unlink()
        self.rejects("missing file")

    def test_validation_bypass(self):
        path = self.build / "sdkconfig.ethernet"
        path.write_text(path.read_text().replace(
            "# CONFIG_BOOTLOADER_SKIP_VALIDATE_ALWAYS is not set",
            "CONFIG_BOOTLOADER_SKIP_VALIDATE_ALWAYS=y"))
        self.rejects("validation bypass")

    def test_conflicting_validation_bypass_before_disabled(self):
        path = self.build / "sdkconfig.ethernet"
        path.write_text("CONFIG_BOOTLOADER_SKIP_VALIDATE_ALWAYS=y\n" + path.read_text())
        self.rejects("conflicting effective configuration")

    def test_conflicting_validation_bypass_after_disabled(self):
        path = self.build / "sdkconfig.ethernet"
        path.write_text(path.read_text() + "CONFIG_BOOTLOADER_SKIP_VALIDATE_ALWAYS=y\n")
        self.rejects("conflicting effective configuration")

    def test_credential_config(self):
        with (self.build / "sdkconfig.ethernet").open("a") as config:
            config.write('CONFIG_WIFI_PASSWORD="synthetic-secret"\n')
        self.rejects("credential configuration")

    def test_known_credential_bytes(self):
        secret = b"synthetic-secret"
        private = Path(self.temp.name) / "private-config"
        private.write_text('CONFIG_WIFI_PASSWORD="synthetic-secret"\n')
        for path in (self.build / "storage.bin", self.stage / "part-370000.bin"):
            path.write_bytes(path.read_bytes() + secret)
        with self.assertRaisesRegex(ValueError, "known credential bytes"):
            self.check(private)


if __name__ == "__main__":
    unittest.main()
