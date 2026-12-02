"""Validate pinned managed components and record the release's source inputs."""

import hashlib
import json
import sys
from pathlib import Path

import yaml
from idf_component_tools.hash_tools.validate import validate_hash_eq_hashdir


def release_inputs(source, source_revision, idf_revision):
    lock_bytes = (source / "dependencies.lock").read_bytes()
    lock = yaml.safe_load(lock_bytes)
    dependencies = {
        name.replace("/", "__"): entry["component_hash"]
        for name, entry in lock["dependencies"].items()
        if entry["source"]["type"] == "service"
    }
    managed = source / "managed_components"
    installed = {path.name for path in managed.iterdir() if path.is_dir()} if managed.exists() else set()
    if installed != dependencies.keys():
        raise ValueError("Installed components differ from dependencies.lock")
    for name, expected_hash in dependencies.items():
        validate_hash_eq_hashdir(managed / name, expected_hash)

    return {
        "source_commit": source_revision,
        "idf_commit": idf_revision,
        "dependency_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
    }


if __name__ == "__main__":
    source, source_revision, idf_revision = sys.argv[1:]
    try:
        print(json.dumps(release_inputs(Path(source), source_revision, idf_revision), indent=2))
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(f"Release input validation failed: {exc}")
