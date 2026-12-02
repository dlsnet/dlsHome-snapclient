"""Host check for atomic Wi-Fi/Ethernet candidate staging; run with ESP-IDF Python."""

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization

from release_audit_test import ROOT, firmware, fixture
import release_package
from release_package import package


class ReleasePackageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "wifi").mkdir()
        (root / "ethernet").mkdir()
        self.wifi, _ = fixture(root / "wifi", "wifi", sequence="0000000002")
        self.ethernet, _ = fixture(root / "ethernet", signing_key=root / "wifi/development-signing-key.pem",
                                   sequence="0000000002")
        config = self.wifi / "sdkconfig.ethernet"
        config.write_text(config.read_text() + "# CONFIG_SNAPCLIENT_USE_SPI_ETHERNET is not set\n")
        config = self.ethernet / "sdkconfig.ethernet"
        config.write_text(config.read_text() + "CONFIG_SNAPCLIENT_USE_SPI_ETHERNET=y\n")
        self.output = root / "output"
        self.revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                                text=True).strip()
        idf_revision = subprocess.check_output(
            ["git", "-C", os.environ["IDF_PATH"], "rev-parse", "HEAD"], text=True).strip()
        receipt = {"source_commit": self.revision, "idf_commit": idf_revision,
                   "dependency_lock_sha256": hashlib.sha256((ROOT / "dependencies.lock").read_bytes()).hexdigest()}
        for build in (self.wifi, self.ethernet):
            (build / "release-inputs.json").write_text(json.dumps(receipt))

    def stage(self, dirty=None, advanced=False, version=None, **kwargs):
        original_git = release_package.git

        def git_result(path, *args):
            if args[:2] == ("status", "--porcelain"):
                return " M changed" if dirty == Path(path) else ""
            if advanced and Path(path) == ROOT and args == ("rev-parse", "HEAD"):
                return "0" * 40
            return original_git(path, *args)

        with mock.patch("release_package.git", side_effect=git_result):
            with contextlib.redirect_stdout(io.StringIO()):
                return package(self.wifi, self.ethernet, self.revision,
                               version or "s0000000002-g" + self.revision[:12], self.output,
                               **kwargs)

    def previous(self, sequence="0000000001"):
        root = Path(self.temp.name) / "previous"
        root.mkdir(exist_ok=True)
        version = f"s{sequence}-g{self.revision[:12]}"
        key = Path(self.temp.name) / "wifi/development-signing-key.pem"
        for transport, project in (("wifi", "s3pcm5102a-p1-wifi"),
                                   ("ethernet", "s3pcm5102a-p1-eth")):
            unsigned = root / f"unsigned-{transport}.bin"
            signed = root / f"app-{transport}.bin"
            unsigned.write_bytes(firmware(True, version, name=project))
            subprocess.run([os.sys.executable, "-m", "espsecure", "sign-data", "--version", "2",
                            "--keyfile", str(key), "--output", str(signed), str(unsigned)],
                           check=True, capture_output=True)
            (root / f"manifest-dlshome-{transport}.json").write_text(json.dumps({
                "version": version, "source_revision": self.revision,
                "project_name": project,
                "builds": [{"chipFamily": "ESP32-S3", "parts": [
                    {"offset": "0x10000", "path": signed.name,
                     "sha256": hashlib.sha256(signed.read_bytes()).hexdigest()}]}],
            }))
        return root

    def test_packages_both_with_generated_offsets(self):
        destination = self.stage(first_signed_seed=True)
        record = json.loads((destination / "provenance.json").read_text())
        self.assertEqual(record["source_commit"], self.revision)
        self.assertEqual(record["release_history"], {"first_signed_seed": True})
        self.assertEqual(len(record["submodules"]), 3)
        self.assertTrue(all(record["current_checkout"].values()))
        for transport, build in (("wifi", self.wifi), ("ethernet", self.ethernet)):
            manifest = json.loads((destination / f"manifest-dlshome-{transport}.json").read_text())
            args = json.loads((build / "flasher_args.json").read_text())
            parts = manifest["builds"][0]["parts"]
            self.assertEqual(manifest["version"], "s0000000002-g" + self.revision[:12])
            self.assertEqual(manifest["source_revision"], self.revision)
            self.assertEqual(manifest["project_name"],
                             f"s3pcm5102a-p1-{'wifi' if transport == 'wifi' else 'eth'}")
            self.assertEqual({part["offset"] for part in parts}, set(args["flash_files"]))
            self.assertTrue(all((destination / part["path"]).is_file() for part in parts))
            images = record["build_inputs"][transport]["images"]
            self.assertEqual(set(images), set(args["flash_files"]))
            for part in parts:
                self.assertEqual(part["sha256"], images[part["offset"]]["sha256"])
                self.assertEqual(images[part["offset"]]["path"], part["path"])
                self.assertEqual(images[part["offset"]]["sha256"], hashlib.sha256(
                    (destination / part["path"]).read_bytes()).hexdigest())
        self.assertEqual(len(list(self.output.iterdir())), 1)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        for path in destination.rglob("*"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),
                             0o700 if path.is_dir() else 0o600)

    def test_advanced_source_leaves_no_candidate(self):
        with self.assertRaisesRegex(ValueError, "source checkout"):
            self.stage(advanced=True, first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_dirty_source_leaves_no_candidate(self):
        with self.assertRaisesRegex(ValueError, "source checkout"):
            self.stage(dirty=ROOT, first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_dirty_idf_leaves_no_candidate(self):
        with self.assertRaisesRegex(ValueError, "ESP-IDF checkout"):
            self.stage(dirty=Path(os.environ["IDF_PATH"]), first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_wrong_build_time_revision_leaves_no_candidate(self):
        receipt = self.ethernet / "release-inputs.json"
        recorded = json.loads(receipt.read_text())
        recorded["source_commit"] = "0" * 40
        receipt.write_text(json.dumps(recorded))
        with self.assertRaisesRegex(ValueError, "build input record mismatch"):
            self.stage(first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_build_in_progress_prevents_packaging_and_releases_other_lock(self):
        first, second = sorted((self.wifi, self.ethernet))
        first_lock = first.with_name(first.name + ".lock")
        busy_lock = second.with_name(second.name + ".lock")
        busy_lock.mkdir()
        with self.assertRaisesRegex(ValueError, "release build is in use"):
            self.stage(first_signed_seed=True)
        self.assertTrue(busy_lock.is_dir())
        self.assertFalse(first_lock.exists())
        self.assertFalse(self.output.exists())

    def test_bad_second_transport_leaves_no_candidate(self):
        (self.ethernet / "storage.bin").unlink()
        with self.assertRaisesRegex(ValueError, "missing file"):
            self.stage(first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_wrong_transport_leaves_no_candidate(self):
        config = self.wifi / "sdkconfig.ethernet"
        config.write_text(config.read_text().replace(
            "# CONFIG_SNAPCLIENT_USE_SPI_ETHERNET is not set",
            "CONFIG_SNAPCLIENT_USE_SPI_ETHERNET=y"))
        with self.assertRaisesRegex(ValueError, "wrong transport"):
            self.stage(first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_missing_previous_rejected(self):
        with self.assertRaisesRegex(ValueError, "prior published release directory"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_zero_sequence_rejected_for_seed(self):
        with self.assertRaisesRegex(ValueError, "zero release sequence"):
            self.stage(version="s0000000000-g" + self.revision[:12], first_signed_seed=True)
        self.assertFalse(self.output.exists())

    def test_signed_prior_pair_accepts_next_sequence(self):
        prior = self.previous()
        destination = self.stage(previous_release_dir=prior)
        record = json.loads((destination / "provenance.json").read_text())
        self.assertEqual(record["release_history"], {
            "previous_manifest_sha256": {
                transport: hashlib.sha256((prior / f"manifest-dlshome-{transport}.json").read_bytes()).hexdigest()
                for transport in ("wifi", "ethernet")},
            "previous_sequence": "0000000001",
        })

    def test_equal_or_lower_sequence_rejected(self):
        for sequence in ("0000000002", "0000000003"):
            with self.subTest(sequence=sequence):
                with self.assertRaisesRegex(ValueError, "duplicate or decreasing"):
                    self.stage(previous_release_dir=self.previous(sequence))
                self.assertFalse(self.output.exists())

    def test_prior_manifest_hash_mismatch_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-wifi.json"
        document = json.loads(manifest.read_text())
        document["builds"][0]["parts"][0]["sha256"] = "0" * 64
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "prior manifest app hash"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_malformed_prior_manifest_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-wifi.json"
        document = json.loads(manifest.read_text())
        document["version"] = None
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "prior manifest release sequence"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_prior_manifest_descriptor_mismatch_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-wifi.json"
        document = json.loads(manifest.read_text())
        document["version"] = "s0000000003-g" + self.revision[:12]
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "prior manifest app identity"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_prior_manifest_unsigned_app_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-wifi.json"
        app = prior / "app-wifi.bin"
        app.write_bytes(firmware(True, "s0000000001-g" + self.revision[:12],
                                 name="s3pcm5102a-p1-wifi"))
        document = json.loads(manifest.read_text())
        document["builds"][0]["parts"][0]["sha256"] = hashlib.sha256(app.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "missing signature"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_prior_app_signed_by_other_key_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-ethernet.json"
        app = prior / "app-ethernet.bin"
        unsigned = prior / "unsigned-ethernet.bin"
        key = Path(self.temp.name) / "other-signing-key.pem"
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        key.write_bytes(private.private_bytes(serialization.Encoding.PEM,
                        serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()))
        subprocess.run([os.sys.executable, "-m", "espsecure", "sign-data", "--version", "2",
                        "--keyfile", str(key), "--output", str(app), str(unsigned)],
                       check=True, capture_output=True)
        document = json.loads(manifest.read_text())
        document["builds"][0]["parts"][0]["sha256"] = hashlib.sha256(app.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "invalid signed image"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_missing_prior_sibling_rejected(self):
        prior = self.previous()
        (prior / "manifest-dlshome-ethernet.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing file"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_unequal_prior_sequences_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-ethernet.json"
        document = json.loads(manifest.read_text())
        document["version"] = "s0000000002-g" + self.revision[:12]
        unsigned = prior / "unsigned-ethernet.bin"
        app = prior / "app-ethernet.bin"
        unsigned.write_bytes(firmware(True, document["version"], name="s3pcm5102a-p1-eth"))
        subprocess.run([os.sys.executable, "-m", "espsecure", "sign-data", "--version", "2",
                        "--keyfile", str(Path(self.temp.name) / "wifi/development-signing-key.pem"),
                        "--output", str(app), str(unsigned)], check=True, capture_output=True)
        document["builds"][0]["parts"][0]["sha256"] = hashlib.sha256(app.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "prior transport release mismatch"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_unequal_prior_full_source_revision_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-ethernet.json"
        document = json.loads(manifest.read_text())
        document["source_revision"] = self.revision[:12] + "0" * 28
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "prior transport release mismatch"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_wrong_prior_transport_rejected(self):
        prior = self.previous()
        manifest = prior / "manifest-dlshome-ethernet.json"
        document = json.loads(manifest.read_text())
        document["project_name"] = "s3pcm5102a-p1-wifi"
        manifest.write_text(json.dumps(document))
        with self.assertRaisesRegex(ValueError, "prior manifest project identity"):
            self.stage(previous_release_dir=prior)
        self.assertFalse(self.output.exists())

    def test_new_ethernet_other_signing_key_rejected(self):
        key = Path(self.temp.name) / "other-signing-key.pem"
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        key.write_bytes(private.private_bytes(serialization.Encoding.PEM,
                        serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()))
        unsigned = self.ethernet.parent / "unsigned.bin"
        subprocess.run([os.sys.executable, "-m", "espsecure", "sign-data", "--version", "2",
                        "--keyfile", str(key), "--output", str(self.ethernet / "snapclient.bin"),
                        str(unsigned)], check=True, capture_output=True)
        config = self.ethernet / "sdkconfig.ethernet"
        config.write_text(config.read_text().replace(
            str(self.ethernet.parent / "development-signing-key.pem"), str(key)))
        with self.assertRaisesRegex(ValueError, "shared release signing key"):
            self.stage(first_signed_seed=True)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
