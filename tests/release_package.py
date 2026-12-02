"""Stage two audited ESP-IDF builds as a local, versioned WebSerial candidate.

Run with ESP-IDF's Python:
    python tests/release_package.py --wifi-build build-release-wifi \
        --ethernet-build build-release-ethernet --source-revision COMMIT \
        --version VERSION --output-dir candidate-root \
        --previous-release-dir published/release-version

For the first signed USB seed with a positive sequence, use --first-signed-seed instead.
The operator must confirm that the supplied directory is the actual prior published release.
"""

import argparse
from contextlib import ExitStack
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from release_audit import (audit, config_values, descriptor, flash_files, image,
                           inside, require, signing_key)


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def provenance(builds, source_revision):
    projects = {transport: json.loads(inside(build, "project_description.json").read_text())
                for transport, build in builds.items()}
    source_paths = {Path(project["project_path"]) for project in projects.values()}
    idf_paths = {Path(project["idf_path"]) for project in projects.values()}
    project = Path(projects["wifi"]["project_path"])
    idf = Path(projects["wifi"]["idf_path"])
    full_revision = git(project, "rev-parse", "--verify", source_revision + "^{commit}")
    require(full_revision.startswith(source_revision), "source revision does not resolve exactly")
    idf_revision = git(idf, "rev-parse", "HEAD")
    require(all(git(path, "rev-parse", "HEAD") == idf_revision for path in idf_paths),
            "builds have different ESP-IDF revisions")
    lock_digest = hashlib.sha256((project / "dependencies.lock").read_bytes()).hexdigest()
    submodules = {}
    for name in ("components/flac/flac", "components/opus/opus",
                 "components/improv_wifi/Improv-WiFi-Library"):
        line = git(project, "ls-tree", full_revision, name).split()
        require(len(line) >= 3 and line[0:2] == ["160000", "commit"],
                f"missing pinned submodule: {name}")
        submodules[name] = line[2]
    checkout = {
        "source_at_frozen_commit": all(git(path, "rev-parse", "HEAD") == full_revision
                                       for path in source_paths),
        "source_clean": all(not git(path, "status", "--porcelain", "--ignore-submodules=none")
                            for path in source_paths),
        "idf_clean": all(not git(path, "status", "--porcelain", "--ignore-submodules=none")
                         for path in idf_paths),
    }
    require(checkout["source_at_frozen_commit"] and checkout["source_clean"],
            "source checkout is advanced or dirty")
    require(checkout["idf_clean"], "ESP-IDF checkout is dirty")
    expected_inputs = {
        "source_commit": full_revision,
        "idf_commit": idf_revision,
        "dependency_lock_sha256": lock_digest,
    }
    for build in builds.values():
        recorded_inputs = json.loads(inside(build, "release-inputs.json").read_text())
        require(recorded_inputs == expected_inputs, "signed build input record mismatch")
    return {
        "source_commit": full_revision,
        "idf_commit": idf_revision,
        "dependency_lock_sha256": lock_digest,
        "submodules": submodules,
        "current_checkout": checkout,
        "build_inputs": {
            transport: {
                "effective_config_sha256": hashlib.sha256(inside(
                    build, Path(projects[transport]["config_file"]).name).read_bytes()).hexdigest(),
                "flasher_args_sha256": hashlib.sha256(inside(
                    build, "flasher_args.json").read_bytes()).hexdigest(),
            }
            for transport, build in builds.items()
        },
    }


def prior_sequence(manifest, key, transport):
    manifest_bytes = manifest.read_bytes()
    document = json.loads(manifest_bytes)
    require(isinstance(document, dict) and isinstance(document.get("version"), str),
            "prior manifest release sequence is malformed")
    match = re.fullmatch(r"s([0-9]{10})-g([0-9a-f]{12})", document.get("version", ""))
    require(match is not None and int(match[1]) > 0,
            "prior manifest release sequence is malformed")
    # Only the twelve-character prefix is bound by the signed app descriptor.
    require(isinstance(document.get("source_revision"), str)
            and re.fullmatch(r"[0-9a-f]{40}", document["source_revision"]) is not None
            and document["source_revision"].startswith(match[2]),
            "prior manifest source revision mismatch")
    expected_project = f"s3pcm5102a-p1-{'wifi' if transport == 'wifi' else 'eth'}"
    require(document.get("project_name") == expected_project,
            "prior manifest project identity mismatch")
    builds = document.get("builds")
    require(isinstance(builds, list) and len(builds) == 1 and isinstance(builds[0], dict)
            and builds[0].get("chipFamily") == "ESP32-S3", "prior manifest target mismatch")
    parts = builds[0].get("parts")
    require(isinstance(parts, list) and all(isinstance(part, dict)
            and isinstance(part.get("offset"), str) for part in parts),
            "prior manifest parts missing")
    apps = [part for part in parts if int(part["offset"], 0) == 0x10000]
    require(len(apps) == 1, "prior manifest app missing or duplicated")
    app = apps[0]
    require(isinstance(app.get("path"), str), "prior manifest app path missing")
    path = inside(manifest.parent, app["path"])
    require(app.get("sha256") == hashlib.sha256(path.read_bytes()).hexdigest(),
            "prior manifest app hash mismatch")
    version, project, _, _ = descriptor(image(path, "esp32s3", key))
    require(version == document["version"] and project == document["project_name"],
            "prior manifest app identity mismatch")
    return (int(match[1]), document["version"], document["source_revision"],
            hashlib.sha256(manifest_bytes).hexdigest())


def package(wifi_build, ethernet_build, source_revision, version, output_dir,
            forbidden_config=None, previous_release_dir=None, first_signed_seed=False):
    builds = {"wifi": wifi_build.resolve(), "ethernet": ethernet_build.resolve()}
    with ExitStack() as stack:
        for build in sorted(set(builds.values())):
            require(build.is_dir(), f"missing release build directory: {build}")
            lock = build.with_name(build.name + ".lock")
            try:
                lock.mkdir()
            except FileExistsError as exc:
                raise ValueError(f"release build is in use: {build}") from exc
            stack.callback(lock.rmdir)
        return package_locked(builds, source_revision, version, output_dir, forbidden_config,
                              previous_release_dir, first_signed_seed)


def package_locked(builds, source_revision, version, output_dir, forbidden_config,
                   previous_release_dir, first_signed_seed):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", version) is not None
            and version != "latest" and version not in (".", ".."),
            "version must be a fixed directory name")
    match = re.fullmatch(r"s([0-9]{10})-g[0-9a-f]{12}", version)
    require(match is not None, "malformed release sequence")
    require(int(match[1]) > 0, "zero release sequence is not buildable")
    require(not (previous_release_dir is not None and first_signed_seed),
            "choose prior published release directory or first signed seed")
    require(previous_release_dir is not None or first_signed_seed,
            "prior published release directory required except for first signed seed")
    output_dir = output_dir.resolve()
    destination = output_dir / version
    require(not destination.exists(), f"candidate already exists: {destination}")
    project = json.loads(inside(builds["wifi"], "project_description.json").read_text())
    config = config_values(inside(builds["wifi"], Path(project["config_file"]).name))
    release_key = signing_key(config, project)
    if previous_release_dir is not None:
        previous_release_dir = previous_release_dir.resolve(strict=True)
        require(previous_release_dir.is_dir(), "prior published release directory required")
        priors = {
            transport: prior_sequence(inside(previous_release_dir,
                f"manifest-dlshome-{transport}.json"), release_key, transport)
            for transport in builds
        }
        previous, prior_version, prior_source, _ = priors["wifi"]
        require((priors["ethernet"][0], priors["ethernet"][1], priors["ethernet"][2]) ==
                (previous, prior_version, prior_source), "prior transport release mismatch")
        require(int(match[1]) > previous, "duplicate or decreasing release sequence")
    for transport, build in builds.items():
        project = json.loads(inside(build, "project_description.json").read_text())
        config = config_values(inside(build, Path(project["config_file"]).name))
        expected = "n" if transport == "wifi" else "y"
        require(config.get("CONFIG_SNAPCLIENT_USE_SPI_ETHERNET") == expected,
                f"{transport} build has the wrong transport")
        require(project["project_name"] == f"s3pcm5102a-p1-{'wifi' if transport == 'wifi' else 'eth'}",
                f"{transport} build has the wrong signed identity")
        require(project["project_version"] == version, "release version differs between builds")
        audit(build, forbidden_config=forbidden_config, source_revision=source_revision)
    ethernet_args = json.loads(inside(builds["ethernet"], "flasher_args.json").read_text())
    ethernet_entries, ethernet_roles = flash_files(builds["ethernet"], ethernet_args)
    ethernet_app = inside(builds["ethernet"], ethernet_entries[ethernet_roles["app"]])
    try:
        image(ethernet_app, "esp32s3", release_key)
    except ValueError as exc:
        raise ValueError("candidate transports require one shared release signing key") from exc
    record = provenance(builds, source_revision)
    record["release_history"] = (
        {"previous_manifest_sha256": {transport: item[3] for transport, item in priors.items()},
         "previous_sequence": f"{previous:010d}"}
        if previous_release_dir is not None else {"first_signed_seed": True})

    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".release-package-", dir=output_dir) as temporary:
        stage = Path(temporary)
        for transport, build in builds.items():
            args = json.loads(inside(build, "flasher_args.json").read_text())
            entries, _ = flash_files(build, args)
            parts = []
            for offset, name in sorted(entries.items()):
                require(not Path(name).is_absolute() and ".." not in Path(name).parts,
                        f"unsafe flash image path: {name}")
                path = Path(transport) / name
                target = stage / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(inside(build, name), target)
                parts.append({"path": path.as_posix(), "offset": hex(offset),
                              "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
            manifest = Path(f"manifest-dlshome-{transport}.json")
            document = {
                "name": f"dlsHome Snapclient {transport.title()}",
                "version": version,
                "source_revision": record["source_commit"],
                "project_name": json.loads(inside(build, "project_description.json").read_text())["project_name"],
                "home_assistant_domain": "media_player",
                "new_install_prompt_erase": True,
                "builds": [{"chipFamily": "ESP32-S3", "parts": parts}],
            }
            if transport == "wifi":
                document["new_install_improv_wait_time"] = 20
            (stage / manifest).write_text(json.dumps(document, indent=2) + "\n")
            audit(build, stage, manifest, forbidden_config, source_revision)
            record["build_inputs"][transport]["images"] = {
                part["offset"]: {
                    "path": part["path"],
                    "sha256": hashlib.sha256(inside(stage, part["path"]).read_bytes()).hexdigest(),
                }
                for part in parts
            }
        (stage / "provenance.json").write_text(json.dumps(record, indent=2) + "\n")
        for path in stage.rglob("*"):
            path.chmod(0o700 if path.is_dir() else 0o600)
        stage.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wifi-build", required=True, type=Path)
    parser.add_argument("--ethernet-build", required=True, type=Path)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--forbidden-config", type=Path)
    history = parser.add_mutually_exclusive_group(required=True)
    history.add_argument("--previous-release-dir", type=Path,
                         help="directory with both actual prior published signed-release manifests")
    history.add_argument("--first-signed-seed", action="store_true",
                         help="explicit first signed USB seed with positive sequence and no prior published release")
    options = parser.parse_args()
    try:
        print(package(options.wifi_build, options.ethernet_build,
                      options.source_revision, options.version, options.output_dir,
                      options.forbidden_config, options.previous_release_dir,
                      options.first_signed_seed))
    except (ValueError, KeyError, OSError, ImportError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"release packaging failed: {exc}\n")


if __name__ == "__main__":
    main()
