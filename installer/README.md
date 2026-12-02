# dlsHome Snapclient Installer

This installer builds the static web page published from [`docs/`](../docs) for this fork.

The installer is temporarily unavailable while replacement firmware is validated. The older Wi-Fi and Ethernet manifests and binaries have been retired. `npm run build` emits the notice page into [`docs/`](../docs); no browser flash action is available until qualified artifacts are published.

Local candidate staging, after both clean release builds, uses ESP-IDF's Python:

```sh
python tests/release_package.py --wifi-build build-release-wifi --ethernet-build build-release-ethernet --source-revision FULL_COMMIT --version CANDIDATE_VERSION --output-dir PRIVATE_STAGE_ROOT
```

Run the command from the repository root with the source checkout at `FULL_COMMIT` and the source and ESP-IDF worktrees clean. It audits both builds, copies their five images and creates one WebSerial manifest per transport under `PRIVATE_STAGE_ROOT/CANDIDATE_VERSION`. `provenance.json` records the source, installed ESP-IDF and pinned FLAC/Opus/Improv commits, effective build-input hashes, and each staged image hash. This is a local candidate only; the installer remains disabled until qualification and publication.
