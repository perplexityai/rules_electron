import gzip
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any, cast, final
from unittest.mock import patch

from electron.private.archive import create_archive
from electron.private.linux import create_payload

XZ = Path(sys.argv.pop(1)).resolve()
ZSTD = Path(sys.argv.pop(1)).resolve()
ZSTD_DEB = Path(sys.argv.pop(1)).resolve()


@final
class LinuxPackageTest(unittest.TestCase):
    def png(self, width: int = 2, height: int = 2) -> bytes:
        def chunk(kind: bytes, payload: bytes) -> bytes:
            return (
                struct.pack(">I", len(payload))
                + kind
                + payload
                + struct.pack(">I", zlib.crc32(kind + payload))
            )

        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(
                b"IDAT", zlib.compress((b"\0" + b"\x21\x42\x63\xff" * width) * height)
            )
            + chunk(b"IEND", b"")
        )

    def test_xz_reproducibility_across_cpu_counts(self) -> None:
        outputs = []
        for cpus in (1, 2, 8):
            with patch("electron.private.linux._available_cpus", return_value=cpus):
                outputs.append(
                    self.payload(
                        name=f"payload-xz-{cpus}",
                        compression="xz",
                        compression_level=2,
                        xz=XZ,
                    ).read_bytes()
                )
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[1], outputs[2])

    def test_zstd_reproducibility_across_cpu_counts(self) -> None:
        outputs = []
        for cpus in (1, 2, 8):
            with patch("electron.private.linux._available_cpus", return_value=cpus):
                outputs.append(
                    self.payload(
                        name=f"payload-zstd-{cpus}",
                        compression="zstd",
                        compression_level=6,
                        zstd=ZSTD,
                    ).read_bytes()
                )
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[1], outputs[2])

    def test_file_type_png_and_svg_icons_use_mime_names_and_keep_source_bytes(
        self,
    ) -> None:
        png = self.root / "document.png"
        png.write_bytes(self.png())
        sources = [
            {"source": str(png), "mime_type": "application/x-sample"},
            {"source": str(self.icon), "mime_type": "application/x-sample"},
        ]
        output = self.payload(file_association_icons=sources)
        with tarfile.open(output) as archive:
            for size, extension, source in [
                ("2x2", ".png", png),
                ("scalable", ".svg", self.icon),
            ]:
                icon = archive.getmember(
                    "usr/share/icons/hicolor/"
                    + size
                    + "/mimetypes/application-x-sample"
                    + extension
                )
                self.assertEqual(icon.mode, 0o644)
                self.assertEqual(
                    cast(Any, archive.extractfile(icon)).read(), source.read_bytes()
                )
        self.assertEqual(png.read_bytes(), self.png())

    def test_file_type_icons_reject_unregistered_duplicate_non_square_and_corrupt_images(
        self,
    ) -> None:
        png, other = self.root / "document.png", self.root / "other.png"
        png.write_bytes(self.png())
        other.write_bytes(self.png())
        icons = [{"source": str(png), "mime_type": "application/x-sample"}]
        bad = [
            ([{**icons[0], "mime_type": "application/x-unregistered"}], self.png()),
            (
                icons + [{"source": str(other), "mime_type": "application/x-sample"}],
                self.png(),
            ),
            (icons, self.png(2, 3)),
            (icons, self.png()[:-1] + bytes([self.png()[-1] ^ 1])),
            (icons, self.png()[:-5]),
            (icons, b"not PNG"),
        ]
        for index, (mappings, data) in enumerate(bad):
            png.write_bytes(data)
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.payload(name="invalid-icon", file_association_icons=mappings)
        self.icon.write_text("<invalid/>")
        with self.assertRaises(ValueError):
            self.payload(
                name="invalid-icon",
                file_association_icons=[
                    {"source": str(self.icon), "mime_type": "application/x-sample"}
                ],
            )
        self.assertFalse((self.root / "invalid-icon.tar.gz").exists())

    def test_zip_payload_preserves_directory_aliases_and_matches_directory_bytes(
        self,
    ) -> None:
        (self.app / "data/v1").mkdir(parents=True)
        (self.app / "data/v1/payload").write_bytes(b"payload")
        (self.app / "current").symlink_to("data/v1", target_is_directory=True)
        packed = self.root / "input.zip"
        create_archive(self.app, "linux", "App 世界", "zip", 0, packed)
        before = packed.read_bytes()
        tree_payload = self.payload(name="tree")
        zip_payload = self.payload(name="zip", app=packed)
        self.assertEqual(zip_payload.read_bytes(), tree_payload.read_bytes())
        self.assertEqual(packed.read_bytes(), before)
        with tarfile.open(zip_payload) as archive:
            entry = archive.getmember("opt/org.example.sample/current")
            self.assertTrue(entry.issym())
            self.assertEqual(entry.linkname, "data/v1")
            destination = self.root / "installed"
            archive.extractall(destination, filter="data")
        self.assertEqual(
            (destination / "opt/org.example.sample/current/payload").read_bytes(),
            b"payload",
        )

    def test_setuid_sandbox_sets_only_helper_mode_without_changing_inputs(self) -> None:
        helper = self.app / "chrome-sandbox"
        header = bytearray(64)
        header[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<HH", header, 16, 3, 183)
        helper.write_bytes(header)
        helper.chmod(0o755)
        for enabled, expected_mode in ((False, 0o755), (True, 0o4755)):
            payload = self.payload(name=str(enabled), setuid_sandbox=enabled)
            with tarfile.open(payload) as archive:
                sandbox = archive.getmember("opt/org.example.sample/chrome-sandbox")
                main = archive.getmember("opt/org.example.sample/sample")
                self.assertEqual(
                    (sandbox.uid, sandbox.gid, sandbox.mode), (0, 0, expected_mode)
                )
                self.assertEqual(main.mode, 0o755)
                self.assertEqual(
                    cast(Any, archive.extractfile(sandbox)).read(), bytes(header)
                )
        self.assertEqual(helper.stat().st_mode & 0o7777, 0o755)

    def test_setuid_sandbox_rejects_missing_linked_wrong_architecture_and_script_helpers(
        self,
    ) -> None:
        helper = self.app / "chrome-sandbox"
        with self.assertRaises(ValueError):
            self.payload(name="missing", setuid_sandbox=True)
        helper.symlink_to("sample")
        with self.assertRaises(ValueError):
            self.payload(name="linked", setuid_sandbox=True)
        helper.unlink()
        for header in (
            b"#!/bin/sh\nexit 0\n",
            b"\x7fELF\x02\x01" + bytes(10) + struct.pack("<HH", 3, 62),
        ):
            helper.write_bytes(header)
            helper.chmod(0o755)
            with self.subTest(header=header[:6]), self.assertRaises(ValueError):
                self.payload(name="invalid", setuid_sandbox=True)
        for name in ("missing", "linked", "invalid"):
            self.assertFalse((self.root / (name + ".tar.gz")).exists())

    def test_tracked_empty_directories_reach_payload_and_reject_collisions(
        self,
    ) -> None:
        manifest = self.root / "directories.json"
        manifest.write_text(json.dumps(["cache/empty", ".hidden"]))
        output = self.payload(directory_manifest=str(manifest))
        with tarfile.open(output) as archive:
            for name in ("cache/empty", ".hidden"):
                entry = archive.getmember("opt/org.example.sample/" + name)
                self.assertTrue(entry.isdir())
                self.assertEqual((entry.mode, entry.mtime), (0o755, 0))
        for paths in (["../escape"], ["sample/child"], ["resource"]):
            manifest.write_text(json.dumps(paths))
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.payload(
                    name="invalid-directories", directory_manifest=str(manifest)
                )
        self.assertFalse((self.root / "invalid-directories.tar.gz").exists())

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = self.root / "app"
        self.app.mkdir()
        executable = self.app / "sample"
        executable.write_bytes(b"target executable")
        executable.chmod(0o755)
        (self.app / "resource").write_bytes(b"binary\x00resource")
        (self.app / "resource-link").symlink_to("resource")
        self.package = self.root / "package.json"
        self.package.write_text(
            json.dumps({"name": "sample", "version": "1.2.3-beta.2+build.7"})
        )
        self.icon = self.root / "sample.svg"
        self.icon.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')

    def payload(self, name: str = "payload", **kwargs: object) -> Path:
        compression = kwargs.get("compression", "gzip")
        extension = {"gzip": "gz", "xz": "xz", "zstd": "zst"}.get(
            str(compression), "gz"
        )
        options: dict[str, object] = dict(
            app=self.app,
            package_json=self.package,
            app_id="org.example.sample",
            product_name="Sample 世界\nInjected=false",
            executable_name="sample",
            architecture="arm64",
            revision="2",
            description="A sample app",
            categories=["Utility"],
            protocols=["sample+test"],
            file_associations={"application/x-sample": ["*.sample", "*.test&sample"]},
            icons=[{"source": str(self.icon), "size": "scalable"}],
            output=self.root / (name + ".tar." + extension),
            version_output=self.root / (name + ".version"),
        )
        options.update(kwargs)
        create_payload(**options)
        return self.root / (name + ".tar." + extension)

    def test_xz_payload_matches_gzip_contents_and_ignores_ambient_compressor_options(
        self,
    ) -> None:
        gzip_payload = self.payload()
        with patch.dict(
            os.environ,
            {"XZ_OPT": "--invalid-option", "XZ_DEFAULTS": "--invalid-option"},
        ):
            first = self.payload(
                name="xz", compression="xz", compression_level=6, xz=XZ
            )
            second = self.payload(
                name="repeat-xz", compression="xz", compression_level=6, xz=XZ
            )
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(first.read_bytes()[:6], b"\xfd7zXZ\x00")
        with (
            tarfile.open(gzip_payload) as gzip_archive,
            tarfile.open(first) as xz_archive,
        ):

            def contents(
                archive: tarfile.TarFile,
            ) -> list[tuple[str, int, bytes, str, bytes | None]]:
                return [
                    (
                        member.name,
                        member.mode,
                        member.type,
                        member.linkname,
                        cast(Any, archive.extractfile(member)).read()
                        if member.isfile()
                        else None,
                    )
                    for member in archive
                ]

            self.assertEqual(contents(gzip_archive), contents(xz_archive))

    def test_zstd_payload_matches_gzip_contents_and_ignores_ambient_compressor_options(
        self,
    ) -> None:
        gzip_payload = self.payload()
        with patch.dict(
            os.environ,
            {"ZSTD_CLEVEL": "invalid", "ZSTD_NBTHREADS": "invalid"},
        ):
            first = self.payload(
                name="zstd", compression="zstd", compression_level=6, zstd=ZSTD
            )
            second = self.payload(
                name="repeat-zstd", compression="zstd", compression_level=6, zstd=ZSTD
            )
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(first.read_bytes()[:4], b"\x28\xb5\x2f\xfd")
        decompressed = subprocess.run(
            [str(ZSTD), "-d", "--stdout", "-q", str(first)],
            capture_output=True,
            check=True,
        ).stdout
        with (
            tarfile.open(gzip_payload) as gzip_archive,
            tarfile.open(fileobj=io.BytesIO(decompressed), mode="r:") as zstd_archive,
        ):

            def contents(
                archive: tarfile.TarFile,
            ) -> list[tuple[str, int, bytes, str, bytes | None]]:
                return [
                    (
                        member.name,
                        member.mode,
                        member.type,
                        member.linkname,
                        cast(Any, archive.extractfile(member)).read()
                        if member.isfile()
                        else None,
                    )
                    for member in archive
                ]

            self.assertEqual(contents(gzip_archive), contents(zstd_archive))

    def test_zstd_deb_has_data_tar_zst_and_valid_contents(self) -> None:
        data = ZSTD_DEB.read_bytes()
        self.assertTrue(data.startswith(b"!<arch>\n"))
        members: dict[str, bytes] = {}
        offset = 8
        while offset < len(data):
            header = data[offset : offset + 60]
            if len(header) < 60:
                break
            name = header[:16].decode("ascii").strip().rstrip("/")
            size = int(header[48:58].decode("ascii").strip())
            offset += 60
            members[name] = data[offset : offset + size]
            offset += size + (size % 2)
        self.assertIn("debian-binary", members)
        self.assertIn("control.tar.gz", members)
        self.assertIn("data.tar.zst", members)
        self.assertEqual(members["data.tar.zst"][:4], b"\x28\xb5\x2f\xfd")
        decompressed = subprocess.run(
            [str(ZSTD), "-d", "--stdout", "-q"],
            input=members["data.tar.zst"],
            capture_output=True,
            check=True,
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(decompressed), mode="r:") as archive:
            names = {member.name.lstrip("./") for member in archive.getmembers()}
        self.assertIn("opt/org.example.empty/sample", names)
        self.assertIn("usr/share/applications/org.example.empty.desktop", names)

    def test_invalid_compression_fails_before_creating_payload(self) -> None:
        for options in [
            {"compression": "invalid"},
            {"compression": "xz"},
            {"compression": "zstd"},
            {"compression": "zstd", "compression_level": 0, "zstd": ZSTD},
            {"compression": "zstd", "compression_level": 20, "zstd": ZSTD},
            {"compression_level": -1},
            {"compression_level": 10},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.payload(name="invalid-compression", **cast(Any, options))
        self.assertFalse(any(self.root.glob("invalid-compression.tar.*")))

    def test_declared_tree_accepts_sandbox_file_projections_without_loosening_archive_links(
        self,
    ) -> None:
        projected = self.root / "LICENSE"
        projected.write_bytes(b"license payload")
        (self.app / "LICENSE").symlink_to(projected)
        with self.assertRaisesRegex(ValueError, "Invalid archive symlink"):
            self.payload(name="untrusted-links")
        output = self.payload(app_is_tree=True)
        with tarfile.open(output) as archive:
            member = archive.getmember("opt/org.example.sample/LICENSE")
            self.assertTrue(member.isfile())
            self.assertEqual(
                cast(Any, archive.extractfile(member)).read(), b"license payload"
            )
            self.assertEqual(
                archive.getmember("opt/org.example.sample/resource-link").linkname,
                "resource",
            )
        self.assertFalse((self.root / "untrusted-links.tar.gz").exists())

    def test_custom_install_directory_and_service_payload_keep_launch_paths_consistent(
        self,
    ) -> None:
        service = self.root / "sample.service"
        service.write_bytes(b"[Service]\nExecStart=/opt/Sample/sample\n")
        output = self.payload(
            install_directory="opt/Sample",
            desktop_id="sample",
            startup_wm_class="Sample",
            payload_files=[
                {"source": str(service), "path": "lib/systemd/system/sample.service"},
            ],
        )
        with tarfile.open(output) as archive:
            self.assertEqual(
                cast(Any, archive.extractfile("opt/Sample/sample")).read(),
                b"target executable",
            )
            self.assertEqual(
                cast(
                    Any, archive.extractfile("lib/systemd/system/sample.service")
                ).read(),
                service.read_bytes(),
            )
            self.assertIn(
                b"exec /opt/Sample/sample",
                cast(Any, archive.extractfile("usr/bin/sample")).read(),
            )
            desktop = cast(
                Any, archive.extractfile("usr/share/applications/sample.desktop")
            ).read()
            self.assertIn(b"Exec=/opt/Sample/sample %U\n", desktop)
            self.assertIn(b"StartupWMClass=Sample\n", desktop)
            self.assertIn(b"Icon=sample\n", desktop)
            self.assertEqual(
                cast(
                    Any,
                    archive.extractfile(
                        "usr/share/icons/hicolor/scalable/apps/sample.svg"
                    ),
                ).read(),
                self.icon.read_bytes(),
            )
            self.assertEqual(
                archive.getmember("lib/systemd/system/sample.service").mode, 0o644
            )

    def test_custom_payload_rejects_escapes_and_existing_destinations_before_writing(
        self,
    ) -> None:
        for destination in [
            "../escape",
            "/absolute",
            "opt/org.example.sample/sample",
            "usr/bin/sample",
            "opt/org.example.sample/resource/child",
        ]:
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                self.payload(
                    name="invalid-payload",
                    payload_files=[{"source": str(self.icon), "path": destination}],
                )
        for directory in [
            "../escape",
            "/opt/Sample",
            "opt/Sample/../Other",
            "opt/Sample name",
            "opt/Sample\nInjected",
        ]:
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                self.payload(name="invalid-payload", install_directory=directory)
        self.assertFalse((self.root / "invalid-payload.tar.gz").exists())

    def test_payload_metadata_modes_symlinks_and_reproducibility(self) -> None:
        first = self.payload()
        os.utime(self.app / "sample", (123456789, 123456789))
        second = self.payload("repeat")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(
            (self.root / "payload.version").read_text(), "1.2.3~beta.2+build.7-2\n"
        )
        with tarfile.open(first) as archive:
            executable = archive.getmember("opt/org.example.sample/sample")
            self.assertEqual(executable.mode, 0o755)
            resource = archive.getmember("opt/org.example.sample/resource")
            self.assertEqual(resource.mode, 0o644)
            self.assertEqual(
                cast(Any, archive.extractfile(resource)).read(), b"binary\x00resource"
            )
            self.assertEqual(
                archive.getmember("opt/org.example.sample/resource-link").linkname,
                "resource",
            )
            launcher = cast(Any, archive.extractfile("usr/bin/sample")).read().decode()
            self.assertIn('exec /opt/org.example.sample/sample "$@"', launcher)
            desktop = (
                cast(
                    Any,
                    archive.extractfile(
                        "usr/share/applications/org.example.sample.desktop"
                    ),
                )
                .read()
                .decode()
            )
            self.assertIn("Name=Sample 世界\\nInjected=false\n", desktop)
            self.assertNotIn("\nInjected=", desktop)
            self.assertIn("Exec=/opt/org.example.sample/sample %U\n", desktop)
            self.assertIn(
                "MimeType=x-scheme-handler/sample+test;application/x-sample;\n", desktop
            )
            metadata = ET.fromstring(
                cast(
                    Any,
                    archive.extractfile(
                        "usr/share/mime/packages/org.example.sample.xml"
                    ),
                ).read()
            )
            namespace = {"m": "http://www.freedesktop.org/standards/shared-mime-info"}
            self.assertEqual(
                [
                    n.attrib["pattern"]
                    for n in metadata.findall("m:mime-type/m:glob", namespace)
                ],
                ["*.sample", "*.test&sample"],
            )
            self.assertEqual(
                cast(
                    Any,
                    archive.extractfile(
                        "opt/org.example.sample/resources/package-type"
                    ),
                ).read(),
                b"deb\n",
            )
            self.assertEqual(
                cast(
                    Any,
                    archive.extractfile(
                        "usr/share/icons/hicolor/scalable/apps/org.example.sample.svg"
                    ),
                ).read(),
                self.icon.read_bytes(),
            )
            for member in archive:
                self.assertEqual((member.uid, member.gid, member.mtime), (0, 0, 0))

    def test_long_and_non_ascii_names_use_gnu_headers_dpkg_accepts(self) -> None:
        # dpkg's own unpacker rejects PAX 'x'/'g' headers; tarfile reads them.
        deep = "node_modules/" + "nested-package-name/" * 6 + "index.js"
        (self.app / deep).parent.mkdir(parents=True)
        (self.app / deep).write_bytes(b"deep")
        (self.app / "资源.txt").write_bytes(b"wide")
        (self.app / "deep-link").symlink_to(deep)
        prefix = "opt/org.example.sample/"
        self.assertGreater(len((prefix + deep).encode()), 100)

        output = self.payload()
        data = gzip.decompress(output.read_bytes())
        typeflags = set()
        offset = 0
        while data[offset : offset + 512].strip(b"\0"):
            header = data[offset : offset + 512]
            typeflags.add(header[156:157])
            size = int(header[124:136].strip(b"\0 ") or b"0", 8)
            offset += 512 + (size + 511) // 512 * 512
        self.assertFalse(typeflags & {b"x", b"g"}, typeflags)
        self.assertLessEqual({b"L", b"K"}, typeflags)

        with tarfile.open(output) as archive:
            self.assertLessEqual(
                {prefix + deep, prefix + "资源.txt"}, set(archive.getnames())
            )
            self.assertEqual(archive.getmember(prefix + "deep-link").linkname, deep)

    def test_invalid_metadata_and_conflicting_package_type_fail(self) -> None:
        for kwargs in [
            {"app_id": "../escape"},
            {"executable_name": "sample --flag"},
            {"protocols": ["bad;scheme"]},
            {"categories": ["Utility\nType=Link"]},
            {"file_associations": {"invalid": ["*.x"]}},
            {"file_associations": {"application/x-sample": ["../*.x"]}},
            {"revision": "1\nPackage: injection"},
            {"architecture": "host"},
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.payload(**cast(Any, kwargs))
        resources = self.app / "resources"
        resources.mkdir()
        (resources / "package-type").write_text("rpm\n")
        with self.assertRaisesRegex(ValueError, "conflicting package-type"):
            self.payload()

    def test_escaping_and_absolute_symlinks_fail(self) -> None:
        link = self.app / "bad"
        for target in ["../package.json", str(self.app / "resource")]:
            link.symlink_to(target)
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.payload()
            link.unlink()

    def test_omit_bin_wrapper_and_revision(self) -> None:
        archive_path = self.payload(name="no_wrapper", bin_wrapper=False, revision="")
        self.assertEqual(
            (self.root / "no_wrapper.version").read_text(encoding="utf-8").strip(),
            "1.2.3~beta.2+build.7",
        )
        with tarfile.open(archive_path, "r:gz") as archive:
            names = set(archive.getnames())
            self.assertIn("opt/org.example.sample/sample", names)
            self.assertNotIn("usr/bin/sample", names)


if __name__ == "__main__":
    unittest.main()
