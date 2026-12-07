import importlib.util
from pathlib import Path
import tempfile
import json
import os
from unittest.mock import patch
import unittest

SPEC = importlib.util.spec_from_file_location("metadata", Path(__file__).resolve().parents[1] / "scripts/metadata.py")
metadata = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(metadata)


class MetadataTests(unittest.TestCase):
    def test_version_selection_numeric_and_ga_only(self):
        text = "\n\n".join(f"Package: {name}\nVersion: {version}" for name, version in [
            ("linux", "6.8.0-99.100"), ("linux", "6.8.0-100.101"),
            ("linux", "7.0.0-999.999"), ("linux-hwe-6.8", "6.8.0-999.999"),
            ("linux", "6.8.0-100.101.1"),
        ])
        self.assertEqual(metadata.select_version(text), "6.8.0-100.101.1")

    def test_missing_ga_is_error(self):
        with self.assertRaises(ValueError):
            metadata.select_version("Package: linux\nVersion: 7.0.0-31.31\n")

    def inventory(self):
        release = "6.8.0-100.101-bbrv3-1.0-r0"
        return release, [
            dict(name=f"linux-image-{release}", version=release, architecture="amd64",
                 depends="kmod, linux-base, initramfs-tools | linux-initramfs-tool", files=[
                f"boot/vmlinuz-{release}", f"lib/modules/{release}/kernel/net/ipv4/tcp_bbr.ko.zst"]),
            dict(name=f"linux-headers-{release}", version=release, architecture="amd64",
                 depends="make, gcc-13, libc6-dev, libelf-dev, libssl-dev", files=[
                f"usr/src/linux-headers-{release}/Makefile",
                f"usr/src/linux-headers-{release}/include/generated/autoconf.h"]),
        ]

    def test_matching_packages_accepted(self):
        release, packages = self.inventory()
        metadata.validate_inventory(packages, release, "amd64")

    def test_missing_bbr_module_rejected(self):
        release, packages = self.inventory()
        packages[0]["files"].pop()
        with self.assertRaisesRegex(ValueError, "BBR"):
            metadata.validate_inventory(packages, release, "amd64")

    def test_wrong_arch_rejected(self):
        release, packages = self.inventory()
        with self.assertRaisesRegex(ValueError, "架构"):
            metadata.validate_inventory(packages, release, "arm64")

    def test_system_libc_package_rejected(self):
        release, packages = self.inventory()
        packages.append(dict(name="linux-libc-dev", architecture="amd64", files=[]))
        with self.assertRaises(ValueError):
            metadata.validate_inventory(packages, release, "amd64")

    def test_incomplete_headers_rejected(self):
        release, packages = self.inventory()
        packages[1]["files"].pop()
        with self.assertRaisesRegex(ValueError, "headers"):
            metadata.validate_inventory(packages, release, "amd64")

    def test_version_preserves_complete_original_before_suffix(self):
        self.assertEqual(metadata.kernel_version("6.8.0-100.101.1", "1.0-r0"),
                         "6.8.0-100.101.1-bbrv3-1.0-r0")

    def test_version_rejects_unsupported_source_and_invalid_suffix(self):
        for original, suffix in [("7.0.0-31.31", "1.0-r0"), ("6.8.0-100.101", "../bad"),
                                 ("6.8.0-100.101", "1..0"), ("6.8.0-100.101", "1.")]:
            with self.subTest(original=original, suffix=suffix), self.assertRaises(ValueError):
                metadata.kernel_version(original, suffix)

    def test_makefile_version_fields_normalized_and_source_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Makefile"
            original = "VERSION = 6\nPATCHLEVEL = 8\nSUBLEVEL = 12\nEXTRAVERSION = -old\nNAME = Test\n"
            path.write_text(original)
            metadata.normalize_makefile(path, Path(directory))
            self.assertIn("SUBLEVEL = 0\nEXTRAVERSION = \nNAME = Test", path.read_text())
            self.assertEqual((Path(directory) / "Makefile.original").read_text(), original)
            self.assertIn("-SUBLEVEL = 12", (Path(directory) / "version-Makefile.patch").read_text())

    def test_makefile_other_series_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Makefile"
            path.write_text("VERSION = 7\nPATCHLEVEL = 0\nSUBLEVEL = 0\nEXTRAVERSION =\n")
            with self.assertRaises(ValueError):
                metadata.normalize_makefile(path, Path(directory))

    def test_control_dependencies_preserve_existing_fields_and_continuations(self):
        original = "Package: test\nDepends: libc6 (>= 2.39),\n libzstd1\nDescription: example\n text\n"
        updated = metadata.add_dependencies(original, "kmod, initramfs-tools | linux-initramfs-tool")
        self.assertIn("Depends: libc6 (>= 2.39), libzstd1, kmod, initramfs-tools | linux-initramfs-tool\n", updated)
        self.assertIn("Description: example\n text\n", updated)
        self.assertEqual(metadata.add_dependencies("Package: test\n", "kmod"),
                         "Package: test\nDepends: kmod\n")

    def test_mismatched_deb_version_rejected(self):
        release, packages = self.inventory()
        packages[1]["version"] = release + "-old"
        with self.assertRaisesRegex(ValueError, "版本"):
            metadata.validate_inventory(packages, release, "amd64")

    def test_missing_apt_dependencies_rejected(self):
        release, packages = self.inventory()
        packages[0]["depends"] = "kmod"
        with self.assertRaisesRegex(ValueError, "APT"):
            metadata.validate_inventory(packages, release, "amd64")

    def test_manifest_records_configured_image_for_base_and_userspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "provenance").mkdir()
            (root / "config").mkdir()
            release = "6.8.0-100.101-bbrv3-1.0-r0"
            for path, content in {
                "source-version": "6.8.0-100.101\n", "kernel-release": release,
                "package-version": release, "provenance/patches.list": "# fixture\n",
                "provenance/packages.json": "[]", "config/kernel.config": "CONFIG_MODULES=y\n",
            }.items():
                (root / path).write_text(content, encoding="utf-8")
            selected = "registry.example/ubuntu:noble-custom"
            environment = dict(TARGET="ubuntu-24.04-ga", TARGET_ARCH="amd64", PROJECT_RELEASE="1.0-r0",
                               BUILD_ID="test", SOURCE_SELECTION="explicit", BUILDER_ID="sha256:test", BASE_IMAGE=selected)
            with patch.dict(os.environ, environment, clear=True):
                metadata.manifest(root)
            result = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(result["builder"]["base"], selected)
            self.assertEqual(result["builder"]["userspace_base"], selected)
            self.assertEqual(result["builder"]["image_id"], "sha256:test")
            self.assertEqual(result["patches"]["local_fixes"], [])
            fixes = root / "provenance/local-fixes"
            fixes.mkdir()
            maintenance = {"id": "bbrv3-snd-ssthresh-write-once",
                           "upstream_commit": "fd571afb05ebaeac5d8f09460a0640d4cf6755f8",
                           "functions": {"bbr_init": "applied", "bbr_check_drain": "already-present"}}
            (fixes / "ssthresh.json").write_text(json.dumps(maintenance), encoding="utf-8")
            with patch.dict(os.environ, environment, clear=True):
                metadata.manifest(root)
            result = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(result["patches"]["local_fixes"], [maintenance])


if __name__ == "__main__":
    unittest.main()
