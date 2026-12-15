"""Signing scopes follow declared entitlement policy and real bundle paths."""

import os
import plistlib
import shutil
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from electron.private.mac_sign import (
    archive_bundle,
    sign_bundle,
    signing_arguments,
    unpack_bundle,
)


class MacSignTest(unittest.TestCase):
    def test_signing_preserves_empty_leaves_and_keeps_input_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "input.app", root / "output.app"
            (source / "Contents/Resources/empty/nested").mkdir(parents=True)
            binary = source / "Contents/MacOS/sample"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"unsigned")

            def sign(command: list[str], **_kwargs: object) -> None:
                original, signed = map(Path, command[-2:])
                if original != signed:
                    for file in original.rglob("*"):
                        if file.is_file():
                            destination = signed / file.relative_to(original)
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(file, destination)
                (signed / "Contents/MacOS/sample").write_bytes(b"signed")

            with patch("electron.private.mac_sign.subprocess.run", side_effect=sign):
                sign_bundle("declared-signer", source, output)
            self.assertTrue((output / "Contents/Resources/empty/nested").is_dir())
            self.assertEqual(binary.read_bytes(), b"unsigned")
            self.assertEqual((output / "Contents/MacOS/sample").read_bytes(), b"signed")
            self.assertFalse((root / "rcodesign.toml").exists())

    def test_in_place_signing_skips_copy_and_leaves_parent_clean(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "Sample.app"
            (bundle / "Contents/Resources/empty/nested").mkdir(parents=True)
            binary = bundle / "Contents/MacOS/sample"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"unsigned")

            def sign(command: list[str], **_kwargs: object) -> None:
                original, signed = map(Path, command[-2:])
                self.assertEqual(original, bundle)
                self.assertEqual(signed, bundle)
                (signed / "Contents/MacOS/sample").write_bytes(b"signed")

            with (
                patch("electron.private.mac_sign.subprocess.run", side_effect=sign),
                patch(
                    "electron.private.mac_sign.shutil.copytree",
                    side_effect=AssertionError("unexpected copytree"),
                ),
            ):
                sign_bundle("declared-signer", bundle, bundle)
            self.assertTrue((bundle / "Contents/Resources/empty/nested").is_dir())
            self.assertEqual(binary.read_bytes(), b"signed")
            self.assertFalse((root / "rcodesign.toml").exists())

    def test_bundle_zip_preserves_empty_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "Sample.app"
            (bundle / "Contents/Resources/empty/nested").mkdir(parents=True)
            (bundle / "Contents/Resources/message").write_bytes(b"message")
            output = root / "app.zip"
            archive_bundle(bundle, output, "Sample.app")
            with ZipFile(output) as archive:
                self.assertTrue(
                    archive.getinfo(
                        "Sample.app/Contents/Resources/empty/nested/"
                    ).is_dir()
                )
                self.assertEqual(
                    archive.read("Sample.app/Contents/Resources/message"), b"message"
                )

    def test_scopes_cover_main_nested_binaries_and_skip_aliases_and_resources(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "Sample.app"
            files = {
                "Contents/MacOS/sample": 2,
                "Contents/Frameworks/library.dylib": 6,
                "Contents/Resources/addon.node": 8,
            }
            for name, kind in files.items():
                target = app / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(
                    struct.pack("<8I", 0xFEEDFACF, 0x100000C, 0, kind, 0, 0, 0, 0)
                )
            (app / "Contents/Info.plist").write_bytes(
                plistlib.dumps({"CFBundleExecutable": "sample"})
            )
            (app / "Contents/Resources/Alias.node").symlink_to("addon.node")
            (app / "Contents/Resources/not-native.class").write_bytes(
                bytes.fromhex("cafebabe0000003d") + bytes(24)
            )
            main, inherited = root / "main.plist", root / "inherited.plist"
            main.write_bytes(plistlib.dumps({"main": True}))
            inherited.write_bytes(plistlib.dumps({"nested": True}))
            arguments = signing_arguments(app, str(main), str(inherited), True)
            entries = list(zip(arguments[::2], arguments[1::2]))
            entitlements = dict(
                value.rsplit(":", 1)
                for option, value in entries
                if option == "--entitlements-xml-file"
            )
            self.assertEqual(
                entitlements,
                {
                    "@main": str(main),
                    "Contents/MacOS/sample": str(main),
                    "Contents/Frameworks/library.dylib": str(inherited),
                    "Contents/Resources/addon.node": str(inherited),
                },
            )
            flags = {
                value for option, value in entries if option == "--code-signature-flags"
            }
            self.assertEqual(
                flags, {"@main:runtime", *(name + ":runtime" for name in files)}
            )

    def test_invalid_entitlements_fail_before_signer_or_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entitlements = root / "invalid.plist"
            entitlements.write_bytes(plistlib.dumps(["not a dictionary"]))
            output = root / "signed.app"
            with self.assertRaisesRegex(ValueError, "plist dictionary"):
                sign_bundle(
                    "/missing-signer", root / "missing.app", output, str(entitlements)
                )
            self.assertFalse(output.exists())
            self.assertFalse((root / "rcodesign.toml").exists())

    def test_unpack_bundle_preserves_symlinks_and_modes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "Sample.app"
            version_a = bundle / "Contents/Frameworks/Sample.framework/Versions/A"
            (version_a / "Resources").mkdir(parents=True)
            framework_bin = version_a / "Sample"
            framework_bin.write_bytes(b"framework-binary")
            framework_bin.chmod(0o755)
            resource = version_a / "Resources/info.txt"
            resource.write_bytes(b"data")
            resource.chmod(0o644)
            versions_dir = version_a.parent
            (versions_dir / "Current").symlink_to("A")
            fw_dir = versions_dir.parent
            (fw_dir / "Sample").symlink_to("Versions/Current/Sample")
            (fw_dir / "Resources").symlink_to("Versions/Current/Resources")

            archive = root / "app.zip"
            archive_bundle(bundle, archive, "Sample.app")

            unpacked = root / "unpacked"
            unpack_bundle(archive, unpacked)

            unpacked_fw = unpacked / "Sample.app/Contents/Frameworks/Sample.framework"
            current = unpacked_fw / "Versions/Current"
            self.assertTrue(current.is_symlink())
            self.assertEqual(os.readlink(current), "A")
            top_bin = unpacked_fw / "Sample"
            self.assertTrue(top_bin.is_symlink())
            self.assertEqual(os.readlink(top_bin), "Versions/Current/Sample")
            self.assertEqual(top_bin.read_bytes(), b"framework-binary")
            real_bin = unpacked_fw / "Versions/A/Sample"
            self.assertEqual(stat.S_IMODE(real_bin.stat().st_mode), 0o755)
            real_res = unpacked_fw / "Versions/A/Resources/info.txt"
            self.assertEqual(stat.S_IMODE(real_res.stat().st_mode), 0o644)

    def test_unpack_bundle_rejects_escaping_symlink_and_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside.txt"
            outside.write_bytes(b"secret")

            escape_zip = root / "escape_link.zip"
            with ZipFile(escape_zip, "w") as archive:
                info = ZipInfo("Sample.app/Contents/escape")
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, str(outside).encode("utf-8"))
            with self.assertRaisesRegex(ValueError, "escapes output root"):
                unpack_bundle(escape_zip, root / "out_link")

            traversal_zip = root / "traversal.zip"
            with ZipFile(traversal_zip, "w") as archive:
                archive.writestr("../escape.txt", b"bad")
            with self.assertRaisesRegex(ValueError, "Invalid archive member path"):
                unpack_bundle(traversal_zip, root / "out_path")

    def test_unpack_bundle_rejects_symlink_write_escape_and_duplicates_before_writing(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            victim = outside_dir / "victim.txt"
            victim.write_bytes(b"original")

            # Crafted ZIP with an escaping symlink followed by a write through it
            # must fail in the pre-pass before touching victim or output_dir.
            crafted_zip = root / "crafted_escape.zip"
            with ZipFile(crafted_zip, "w") as archive:
                link_info = ZipInfo("Sample.app/Contents/link")
                link_info.create_system = 3
                link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(link_info, b"../../../outside_dir")
                archive.writestr("Sample.app/Contents/link/victim.txt", b"pwned")
            out_dir = root / "out_crafted"
            with self.assertRaisesRegex(ValueError, "escapes output root"):
                unpack_bundle(crafted_zip, out_dir)
            self.assertEqual(victim.read_bytes(), b"original")
            self.assertFalse(out_dir.exists())

            # Entry beneath an internal (non-escaping) symlink must also be rejected.
            beneath_zip = root / "beneath_link.zip"
            with ZipFile(beneath_zip, "w") as archive:
                link_info = ZipInfo("Sample.app/Contents/Current")
                link_info.create_system = 3
                link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(link_info, b"A")
                archive.writestr("Sample.app/Contents/Current/file.txt", b"data")
            out_beneath = root / "out_beneath"
            with self.assertRaisesRegex(ValueError, "beneath symlink"):
                unpack_bundle(beneath_zip, out_beneath)
            self.assertFalse(out_beneath.exists())

            # Duplicate normalized paths must be rejected before writing.
            dup_zip = root / "dup.zip"
            with ZipFile(dup_zip, "w") as archive:
                archive.writestr("Sample.app/Contents/Info.plist", b"first")
                archive.writestr("Sample.app/Contents/./Info.plist", b"second")
            out_dup = root / "out_dup"
            with self.assertRaisesRegex(ValueError, "Duplicate archive member path"):
                unpack_bundle(dup_zip, out_dup)
            self.assertFalse(out_dup.exists())


if __name__ == "__main__":
    unittest.main()
