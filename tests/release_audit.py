"""Audit an ESP-IDF release build and optional staged WebSerial manifest.

Run with ESP-IDF's Python, for example after sourcing export.sh:
    python tests/release_audit.py build-release-ethernet --stage candidate --manifest manifest.json
"""

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def inside(root, name):
    path = (root / name).resolve()
    require(path.is_relative_to(root.resolve()), f"path escapes directory: {name}")
    require(path.is_file(), f"missing file: {name}")
    return path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def config_values(path):
    values = {}
    for line in path.read_text().splitlines():
        if line.startswith("# CONFIG_") and line.endswith(" is not set"):
            key = line[2:-11]
            require(key not in values or values[key] == "n",
                    f"conflicting effective configuration key: {key}")
            values[key] = "n"
        if line.startswith("CONFIG_") and "=" in line:
            key, value = line.split("=", 1)
            value = value.strip('"')
            require(key not in values or values[key] == value,
                    f"conflicting effective configuration key: {key}")
            values[key] = value
    return values


def signing_key(config, project):
    path = Path(config.get("CONFIG_SECURE_BOOT_SIGNING_KEY", ""))
    if not path.is_absolute():
        path = Path(project["project_path"]) / path
    require(path.is_file(), "private signing key unavailable")
    return path


def image(path, chip, signing_key=None):
    from esptool.bin_image import LoadFirmwareImage

    data = path.read_bytes()
    parsed = LoadFirmwareImage(chip, data)
    require(parsed.chip_id == 9, f"wrong chip target: {path.name}")
    require(parsed.append_digest and parsed.stored_digest == parsed.calc_digest,
            f"invalid image validation hash: {path.name}")
    require(parsed.checksum == parsed.calculate_checksum(), f"invalid image checksum: {path.name}")
    unsigned_end = parsed.data_length + 32
    if signing_key is None:
        require(len(data) == unsigned_end, f"trailing bytes in image: {path.name}")
    else:
        signature_start = (unsigned_end + 4095) & ~4095
        require(len(data) == signature_start + 4096,
                f"missing signature or trailing bytes in image: {path.name}")
        require(data[signature_start] == 0xE7 and data[signature_start + 1] == 2,
                f"missing RSA signature block: {path.name}")
        verified = subprocess.run(
            [sys.executable, "-m", "espsecure", "verify-signature", "--version", "2",
             "--keyfile", str(signing_key), str(path)], capture_output=True, text=True)
        require(verified.returncode == 0, f"invalid signed image: {path.name}")
    require((parsed.flash_size_freq & 0xF0) == 0x40, f"wrong flash size header: {path.name}")
    return parsed


def descriptor(parsed):
    require(parsed.segments, "app image has no segments")
    data = parsed.segments[0].data[:256]
    require(len(data) == 256 and data[:4] == b"\x32\x54\xcd\xab", "missing app descriptor")

    def field(start, size):
        return data[start:start + size].split(b"\0", 1)[0].decode("ascii")

    return field(16, 32), field(48, 32), field(112, 32), data[144:176]


def flash_files(build, args):
    entries = {int(offset, 0): name for offset, name in args["flash_files"].items()}
    require(len(entries) == len(args["flash_files"]), "duplicate flash offset")
    tokens = shlex.split(inside(build, "flash_args").read_text())
    from_text = {}
    for offset, name in zip(tokens, tokens[1:]):
        if re.fullmatch(r"0x[0-9a-fA-F]+", offset):
            from_text[int(offset, 0)] = name
    require(entries == from_text, "flash_args and flasher_args.json disagree")
    roles = {}
    for role in ("bootloader", "partition-table", "otadata", "storage", "app"):
        item = args.get(role)
        require(isinstance(item, dict), f"missing flash role: {role}")
        offset = int(item["offset"], 0)
        require(entries.get(offset) == item["file"], f"flash role mismatch: {role}")
        roles[role] = offset
    require(set(roles.values()) == set(entries), "unexpected or missing flash image")
    return entries, roles


def partition_table(idf_path, data, offset):
    sys.path.insert(0, str(idf_path / "components/partition_table"))
    import gen_esp32part
    from gen_esp32part import PartitionTable

    gen_esp32part.offset_part_table = offset
    table = PartitionTable.from_binary(data)
    table.verify()
    return table


def audit(build, stage=None, manifest=None, forbidden_config=None, source_revision=None,
          previous_sequence=None):
    build = build.resolve()
    stage = (stage or build).resolve()
    args = json.loads(inside(build, "flasher_args.json").read_text())
    project = json.loads(inside(build, "project_description.json").read_text())
    require(project["target"] == "esp32s3" and args["extra_esptool_args"]["chip"] == "esp32s3",
            "wrong project/flash target")
    require(Path(project["build_dir"]).resolve() == build, "build metadata belongs to another directory")
    config = config_values(inside(build, Path(project["config_file"]).name))
    require(config.get("CONFIG_IDF_TARGET") == "esp32s3", "wrong configured target")
    require(config.get("CONFIG_ESPTOOLPY_FLASHSIZE") == "16MB", "wrong configured flash size")
    require(config.get("CONFIG_PARTITION_TABLE_OFFSET") == "0x8000",
            "partition table offset mismatch")
    require("CONFIG_WIFI_SSID" not in config and "CONFIG_WIFI_PASSWORD" not in config,
            "credential configuration present")
    require(config.get("CONFIG_ENABLE_WIFI_PROVISIONING") == "y", "provisioning disabled")
    require(config.get("CONFIG_LWIP_TCP_OOSEQ_MAX_PBUFS") == "0",
            "lwIP out-of-order queue cap re-enabled")
    require(config.get("CONFIG_SNAPSERVER_USE_MDNS") == "n",
            "Snapserver mDNS discovery re-enabled")
    if project["project_name"].endswith("-wifi"):
        require(config.get("CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP") == "y" and
                config.get("CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC") == "y",
                "Wi-Fi/lwIP or TLS buffers not in PSRAM")
    for key in ("CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT",
                "CONFIG_SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT",
                "CONFIG_SECURE_SIGNED_APPS_RSA_SCHEME",
                "CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES",
                "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE"):
        require(config.get(key) == "y", f"release signing/rollback disabled: {key}")
    for key in ("CONFIG_SECURE_BOOT", "CONFIG_SECURE_FLASH_ENC_ENABLED"):
        require(config.get(key) == "n", f"unsupported hardware security setting: {key}")
    key_path = signing_key(config, project)
    boot_header = inside(build, "bootloader/config/sdkconfig.h").read_text()
    for key in ("CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT",
                "CONFIG_SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT",
                "CONFIG_SECURE_SIGNED_APPS_RSA_SCHEME",
                "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE"):
        require(f"#define {key} 1" in boot_header,
                f"bootloader signing/rollback config mismatch: {key}")
    for suffix in ("ALWAYS", "ON_POWER_ON", "IN_DEEP_SLEEP"):
        require(config.get("CONFIG_BOOTLOADER_SKIP_VALIDATE_" + suffix) == "n",
                f"boot validation bypass enabled: {suffix}")

    entries, roles = flash_files(build, args)
    binaries = {offset: inside(build, name) for offset, name in entries.items()}
    table = partition_table(Path(project["idf_path"]),
                            binaries[roles["partition-table"]].read_bytes(),
                            roles["partition-table"])
    table.verify_size_fits(16 * 1024 * 1024)
    layout = sorted((part.offset, part.name, part.type, part.subtype, part.size,
                     part.encrypted, part.readonly) for part in table)
    require(layout == [
        (0x9000, "nvs", 1, 2, 16 * 1024, False, False),
        (0xd000, "otadata", 1, 0, 8 * 1024, False, False),
        (0xf000, "phy_init", 1, 1, 4 * 1024, False, False),
        (0x10000, "ota_0", 0, 16, 1728 * 1024, False, False),
        (0x1c0000, "ota_1", 0, 17, 1728 * 1024, False, False),
        (0x370000, "storage", 1, 130, 576 * 1024, False, False),
    ], "release requires fixed partition layout")
    require(roles["bootloader"] == 0, "bootloader offset mismatch")
    require(roles["partition-table"] == 0x8000, "partition table offset mismatch")
    for role, offset in roles.items():
        size = binaries[offset].stat().st_size
        if role == "bootloader":
            require(offset + size <= roles["partition-table"], "bootloader overlaps partition table")
        elif role == "partition-table":
            require(size <= 0x1000, "partition table image exceeds one sector")
        else:
            partitions = [p for p in table if p.offset == offset and size <= p.size]
            require(len(partitions) == 1, f"{role} image does not fit a partition")
            part = partitions[0]
            expected = {"app": (0, 16), "otadata": (1, 0), "storage": (1, 130)}[role]
            require((part.type, part.subtype) == expected, f"{role} partition type mismatch")

    boot = image(binaries[roles["bootloader"]], "esp32s3")
    app = image(binaries[roles["app"]], "esp32s3", key_path)
    version, name, idf_version, elf_sha = descriptor(app)
    require(name in ("s3pcm5102a-p1-wifi", "s3pcm5102a-p1-eth") and
            name == project["project_name"], "app descriptor project mismatch")
    require(version == project["project_version"] and "dirty" not in version,
            "stale or dirty app descriptor")
    match = re.fullmatch(r"s([0-9]{10})-g([0-9a-f]{12})", version)
    require(match is not None and int(match[1]) > 0, "malformed or legacy release sequence")
    if previous_sequence is not None:
        require(re.fullmatch(r"[0-9]{10}", previous_sequence) is not None,
                "malformed previous release sequence")
        require(int(match[1]) > int(previous_sequence),
                "duplicate or decreasing release sequence")
    if source_revision is not None:
        require(re.fullmatch(r"[0-9a-f]{7,40}", source_revision) is not None,
                "source revision must be a Git commit hash")
        resolved = subprocess.run(
            ["git", "-C", project["project_path"], "rev-parse", "--verify",
             source_revision + "^{commit}"], capture_output=True, text=True)
        require(resolved.returncode == 0, "source revision does not resolve to a project commit")
        full_revision = resolved.stdout.strip()
        require(full_revision.startswith(source_revision) and
                match[2] == full_revision[:12],
                "app descriptor source revision mismatch")
    require(idf_version == project["git_revision"] and idf_version.startswith("v6.1"),
            "app descriptor ESP-IDF revision mismatch")
    idf_revision = subprocess.run(["git", "-C", project["idf_path"], "describe", "--tags", "--always", "--dirty"],
                                  capture_output=True, text=True)
    require(idf_revision.returncode == 0, "cannot identify installed ESP-IDF revision")
    idf_revision = idf_revision.stdout.strip()
    require(idf_version == idf_revision, "installed ESP-IDF revision mismatch")
    require(elf_sha.hex() == digest(inside(build, project["app_elf"])),
            "app descriptor ELF hash mismatch")

    hashes = {offset: digest(path) for offset, path in binaries.items()}
    if forbidden_config is not None:
        require(forbidden_config.is_file(), "explicit Wi-Fi comparison config is missing")
        private_config = forbidden_config
    else:
        source = Path(project["project_path"]).resolve()
        # Signed builds use a detached source copy under the build directory.
        workspace = build.parent if source == build / "source" else source
        private_config = workspace / "sdkconfig.local.wifi"
    if private_config.is_file():
        private = config_values(private_config)
        secrets = [private[key].encode() for key in ("CONFIG_WIFI_SSID", "CONFIG_WIFI_PASSWORD")
                   if private.get(key)]
        for path in binaries.values():
            data = path.read_bytes()
            require(not any(secret in data for secret in secrets),
                    f"known credential bytes in image: {path.name}")
    if stage != build:
        require(manifest is not None, "staged audit requires a manifest")
        require(source_revision is not None, "staged audit requires frozen source revision")
    if manifest is not None:
        document = json.loads(inside(stage, manifest).read_text())
        require(document.get("version") not in (None, "", "latest"),
                "manifest version is not frozen")
        require(document.get("version") == version, "manifest release identity mismatch")
        if "project_name" in document:
            require(document["project_name"] == name, "manifest project identity mismatch")
        if stage != build:
            require(document.get("source_revision") == full_revision,
                    "manifest full source revision mismatch")
        require(isinstance(document.get("builds"), list) and len(document["builds"]) == 1,
                "manifest must have one build")
        listed = document["builds"][0]
        require(listed.get("chipFamily") == "ESP32-S3", "manifest target mismatch")
        parts = listed.get("parts")
        require(isinstance(parts, list), "manifest parts missing")
        observed = set()
        for part in parts:
            offset = int(part["offset"], 0)
            require(offset in entries and offset not in observed, "manifest offset mismatch")
            observed.add(offset)
            path = inside(stage, part["path"])
            require(digest(path) == hashes[offset], f"manifest binary hash mismatch: {path.name}")
            if "sha256" in part:
                require(part["sha256"] == hashes[offset],
                        f"manifest declared hash mismatch: {path.name}")
        require(observed == set(entries), "manifest omits flash images")
    if stage != build:
        known = [key_path.read_bytes()]
        if private_config.is_file():
            private = config_values(private_config)
            known.extend(private[key].encode() for key in ("CONFIG_WIFI_PASSWORD",)
                         if private.get(key))
        for path in stage.rglob("*"):
            if path.is_file():
                contents = path.read_bytes()
                require(re.search(rb"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----\r?\n"
                                  rb"(?:[A-Za-z-]+: [^\r\n]+\r?\n)*(?:\r?\n)?"
                                  rb"(?:[A-Za-z0-9+/=]{4,}\r?\n)+"
                                  rb"-----END \1-----", contents) is None and
                        not any(secret in contents for secret in known),
                        f"key or credential material in staged artifact: {path.name}")
    for offset, value in sorted(hashes.items()):
        print(f"0x{offset:x} {entries[offset]} sha256={value}")
    print(f"app={name} source={version} idf={idf_version}")
    if manifest is None:
        print("manifest paths: not checked (no staged manifest supplied)")
    if not private_config.is_file():
        print("known credential byte scan: not checked (no private comparison config supplied)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_dir", type=Path)
    parser.add_argument("--stage", type=Path, help="directory containing staged manifest and binaries")
    parser.add_argument("--manifest", type=Path, help="manifest path relative to the stage directory")
    parser.add_argument("--forbidden-config", type=Path,
                        help="private Wi-Fi config with known values to exclude from images")
    parser.add_argument("--source-revision", help="frozen source Git commit for staged artifacts")
    parser.add_argument("--previous-sequence", help="optional numeric preflight; final packaging verifies the signed prior manifest")
    options = parser.parse_args()
    try:
        audit(options.build_dir, options.stage, options.manifest,
              options.forbidden_config, options.source_revision, options.previous_sequence)
    except (ValueError, KeyError, OSError, ImportError) as exc:
        parser.exit(1, f"release audit failed: {exc}\n")


if __name__ == "__main__":
    main()
