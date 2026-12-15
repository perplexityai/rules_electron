import json
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast, final
from unittest import mock
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from electron.private.archive import create_archive, inventory, write_zip

RULE_OUTPUTS = sys.argv[1:]
del sys.argv[1:]


@final
class ArchiveTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = self.root / "first app"
        self.app.mkdir()
        (self.app / "sample").write_bytes(b"executable\0bytes")
        (self.app / "sample").chmod(0o755)
        (self.app / "resource 世界").write_bytes(b"resource\0bytes")
        (self.app / "resource 世界").chmod(0o644)
        (self.app / "empty").mkdir()
        (self.app / "link").symlink_to("resource 世界")

    def archive(
        self,
        format: str = "zip",
        source: Path | None = None,
        platform: str = "linux",
        root_name: str = "Sample 世界",
        level: int = 6,
        name: str = "release",
    ) -> Path:
        output = self.root / (name + "." + format)
        create_archive(source or self.app, platform, root_name, format, level, output)
        return output

    def test_zip_workers_reproducibility(self) -> None:
        with inventory(self.app, "linux") as (entries, open_entry):
            members = sorted(entries.items())
            serial = self.root / "serial.zip"
            parallel = self.root / "parallel.zip"
            write_zip(members, open_entry, serial, 6, workers=1)
            write_zip(members, open_entry, parallel, 6, workers=4)
            self.assertEqual(serial.read_bytes(), parallel.read_bytes())

    def test_zipinfo_parallel_compression_reproducibility(self) -> None:
        entries = [
            (
                f"Old.app/Contents/Resources/file_{i}.bin",
                stat.S_IFREG | (0o755 if i % 2 == 0 else 0o644),
                bytes((i * 31 + j) % 251 for j in range(4096)),
            )
            for i in range(6)
        ] + [
            (
                "Old.app/Contents/Resources/link",
                stat.S_IFLNK | 0o777,
                b"file_0.bin",
            )
        ]
        for compress_type, label in (
            (ZIP_STORED, "stored"),
            (ZIP_DEFLATED, "deflated"),
        ):
            with self.subTest(compress_type=label):
                src = self.root / f"mac_{label}.zip"
                with ZipFile(src, "w", compression=compress_type) as zf:
                    for path, mode, content in entries:
                        info = ZipInfo(path)
                        info.create_system = 3
                        info.external_attr = mode << 16
                        info.compress_type = compress_type
                        zf.writestr(info, content)
                with inventory(src, "macos") as (inv, open_entry):
                    members = sorted(
                        ("Sample.app/" + name, entry) for name, entry in inv.items()
                    )
                    serial = self.root / f"mac_{label}_serial.zip"
                    parallel = self.root / f"mac_{label}_parallel.zip"
                    write_zip(members, open_entry, serial, 5, workers=1)
                    write_zip(members, open_entry, parallel, 5, workers=4)
                    self.assertEqual(serial.read_bytes(), parallel.read_bytes())
                    with ZipFile(parallel) as out:
                        self.assertIsNone(out.testzip())
                        for path, mode, content in entries:
                            name = path.replace("Old.app/", "Sample.app/", 1)
                            self.assertEqual(out.read(name), content)
                            self.assertEqual(
                                out.getinfo(name).external_attr >> 16, mode
                            )

    def test_large_file_block_parallel_deflate_reproducibility(self) -> None:
        # 17 MiB + 123 bytes spans 3 x 8 MiB DEFLATE blocks with a partial tail.
        chunk = bytes(range(256)) * 4096  # 1 MiB
        payload = (
            b"".join(
                bytes((b + i) & 0xFF for b in chunk[:1024]) * 1024 for i in range(17)
            )
            + b"tail-bytes-" * 11
            + b"XY"
        )
        self.assertEqual(len(payload), 17 * 1024 * 1024 + 123)

        # 1) Path source
        large_dir = self.root / "large_app"
        large_dir.mkdir()
        (large_dir / "framework.bin").write_bytes(payload)
        (large_dir / "small.txt").write_bytes(b"small-file")
        with inventory(large_dir, "linux") as (inv, open_entry):
            members = sorted(("app/" + name, entry) for name, entry in inv.items())
            serial = self.root / "large_path_serial.zip"
            parallel = self.root / "large_path_parallel.zip"
            write_zip(members, open_entry, serial, 5, workers=1)
            write_zip(members, open_entry, parallel, 5, workers=4)
            self.assertEqual(serial.read_bytes(), parallel.read_bytes())
            with ZipFile(parallel) as out:
                self.assertIsNone(out.testzip())
                self.assertEqual(out.read("app/framework.bin"), payload)
                self.assertEqual(out.read("app/small.txt"), b"small-file")

        # 2) ZIP_STORED and ZIP_DEFLATED ZipInfo sources
        for compress_type, label in (
            (ZIP_STORED, "stored"),
            (ZIP_DEFLATED, "deflated"),
        ):
            with self.subTest(compress_type=label):
                src = self.root / f"large_{label}.zip"
                with ZipFile(src, "w", compression=compress_type) as zf:
                    info = ZipInfo("Old.app/Contents/MacOS/Framework")
                    info.create_system = 3
                    info.external_attr = (stat.S_IFREG | 0o755) << 16
                    info.compress_type = compress_type
                    zf.writestr(info, payload)
                with inventory(src, "macos") as (inv, open_entry):
                    members = sorted(
                        ("Sample.app/" + name, entry) for name, entry in inv.items()
                    )
                    serial = self.root / f"large_{label}_serial.zip"
                    parallel = self.root / f"large_{label}_parallel.zip"
                    write_zip(members, open_entry, serial, 5, workers=1)
                    write_zip(members, open_entry, parallel, 5, workers=4)
                    self.assertEqual(serial.read_bytes(), parallel.read_bytes())
                    with ZipFile(parallel) as out:
                        self.assertIsNone(out.testzip())
                        self.assertEqual(
                            out.read("Sample.app/Contents/MacOS/Framework"), payload
                        )

    def test_large_file_stream_fallback_without_pread(self) -> None:
        # 9 MiB + 37 bytes exceeds the 8 MiB block threshold, exercising both
        # large-file and small-file fallbacks when os.pread is absent (Windows).
        chunk = bytes(range(256)) * 4096  # 1 MiB
        payload = (
            b"".join(
                bytes((b + i) & 0xFF for b in chunk[:1024]) * 1024 for i in range(9)
            )
            + b"windows-fallback-tail-0123456789abcde"
        )
        self.assertEqual(len(payload), 9 * 1024 * 1024 + 37)

        large_dir = self.root / "win_large_app"
        large_dir.mkdir()
        (large_dir / "electron.exe").write_bytes(payload)
        (large_dir / "small.txt").write_bytes(b"small-win-file")
        with inventory(large_dir, "windows") as (inv, open_entry):
            members = sorted(("app/" + name, entry) for name, entry in inv.items())
            with_pread = self.root / "win_path_pread.zip"
            write_zip(members, open_entry, with_pread, 5, workers=4)
            with mock.patch.object(os, "pread", None):
                fallback_serial = self.root / "win_path_fallback_serial.zip"
                fallback_parallel = self.root / "win_path_fallback_parallel.zip"
                write_zip(members, open_entry, fallback_serial, 5, workers=1)
                write_zip(members, open_entry, fallback_parallel, 5, workers=4)
            self.assertEqual(with_pread.read_bytes(), fallback_serial.read_bytes())
            self.assertEqual(with_pread.read_bytes(), fallback_parallel.read_bytes())

        src = self.root / "win_stored.zip"
        with ZipFile(src, "w", compression=ZIP_STORED) as zf:
            for name, content in (
                ("Old.app/Contents/MacOS/Framework", payload),
                ("Old.app/Contents/Resources/small.txt", b"small-stored"),
            ):
                info = ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o755) << 16
                info.compress_type = ZIP_STORED
                zf.writestr(info, content)
        with inventory(src, "macos") as (inv, open_entry):
            members = sorted(
                ("Sample.app/" + name, entry) for name, entry in inv.items()
            )
            with_pread = self.root / "win_stored_pread.zip"
            write_zip(members, open_entry, with_pread, 5, workers=4)
            with mock.patch.object(os, "pread", None):
                fallback_serial = self.root / "win_stored_fallback_serial.zip"
                fallback_parallel = self.root / "win_stored_fallback_parallel.zip"
                write_zip(members, open_entry, fallback_serial, 5, workers=1)
                write_zip(members, open_entry, fallback_parallel, 5, workers=4)
            self.assertEqual(with_pread.read_bytes(), fallback_serial.read_bytes())
            self.assertEqual(with_pread.read_bytes(), fallback_parallel.read_bytes())

    def test_tree_modes_bytes_links_and_reproducibility(self) -> None:
        for format in ("zip", "tar", "tar.gz", "tar.xz", "tar.bz2"):
            for level in (1, 9) if format == "tar.bz2" else (0, 9):
                with self.subTest(format=format, level=level):
                    first = self.archive(format, level=level)
                    relocated = self.root / f"other-{format}-{level}"
                    shutil.copytree(self.app, relocated, symlinks=True)
                    for path in relocated.rglob("*"):
                        os.utime(path, (1234567890, 1234567890), follow_symlinks=False)
                    second = self.archive(
                        format, source=relocated, level=level, name="other"
                    )
                    self.assertEqual(first.read_bytes(), second.read_bytes())
                    if format == "zip":
                        with ZipFile(first) as archive:
                            self.assertEqual(
                                archive.read("Sample 世界/sample"), b"executable\0bytes"
                            )
                            self.assertEqual(
                                archive.read("Sample 世界/link").decode(),
                                "resource 世界",
                            )
                            self.assertEqual(
                                archive.getinfo("Sample 世界/sample").external_attr
                                >> 16,
                                stat.S_IFREG | 0o755,
                            )
                            self.assertEqual(
                                archive.getinfo(
                                    "Sample 世界/resource 世界"
                                ).external_attr
                                >> 16,
                                stat.S_IFREG | 0o644,
                            )
                            self.assertTrue(
                                stat.S_ISLNK(
                                    archive.getinfo("Sample 世界/link").external_attr
                                    >> 16
                                )
                            )
                            self.assertTrue(
                                archive.getinfo("Sample 世界/empty/").is_dir()
                            )
                            self.assertTrue(
                                all(
                                    info.date_time == (1980, 1, 1, 0, 0, 0)
                                    for info in archive.infolist()
                                )
                            )
                            if level == 0:
                                self.assertTrue(
                                    all(
                                        info.compress_type == ZIP_STORED
                                        for info in archive.infolist()
                                    )
                                )
                    else:
                        with tarfile.open(first) as archive:
                            self.assertEqual(
                                cast(
                                    Any, archive.extractfile("Sample 世界/sample")
                                ).read(),
                                b"executable\0bytes",
                            )
                            self.assertEqual(
                                archive.getmember("Sample 世界/sample").mode, 0o755
                            )
                            self.assertEqual(
                                archive.getmember("Sample 世界/resource 世界").mode,
                                0o644,
                            )
                            self.assertEqual(
                                archive.getmember("Sample 世界/link").linkname,
                                "resource 世界",
                            )
                            self.assertTrue(
                                archive.getmember("Sample 世界/empty").isdir()
                            )
                            self.assertTrue(
                                all(
                                    (
                                        entry.uid,
                                        entry.gid,
                                        entry.mtime,
                                        entry.uname,
                                        entry.gname,
                                    )
                                    == (0, 0, 0, "", "")
                                    for entry in archive
                                )
                            )

    def mac_input(
        self, entries: list[tuple[str, int, bytes]], name: str = "input"
    ) -> Path:
        output = self.root / (name + ".zip")
        with ZipFile(output, "w") as archive:
            for path, mode, content in entries:
                info = ZipInfo(path)
                info.create_system = 3
                info.external_attr = mode << 16
                archive.writestr(info, content)
        return output

    def test_macos_zip_preserves_signed_bytes_and_framework_links(self) -> None:
        entries = [
            (
                "Old.app/Contents/MacOS/sample",
                stat.S_IFREG | 0o755,
                b"Mach-O with signature bytes\0",
            ),
            (
                "Old.app/Contents/_CodeSignature/CodeResources",
                stat.S_IFREG | 0o644,
                b"signed resource manifest",
            ),
            (
                "Old.app/Contents/Frameworks/F.framework/Versions/A/F",
                stat.S_IFREG | 0o755,
                b"framework",
            ),
            (
                "Old.app/Contents/Frameworks/F.framework/Versions/Current",
                stat.S_IFLNK | 0o777,
                b"A",
            ),
            (
                "Old.app/Contents/Frameworks/F.framework/F",
                stat.S_IFLNK | 0o777,
                b"Versions/Current/F",
            ),
        ]
        source = self.mac_input(entries)
        reverse = self.mac_input(list(reversed(entries)), name="reordered")
        for format in ("zip", "tar", "tar.gz", "tar.xz", "tar.bz2"):
            output = self.archive(
                format, source=source, platform="macos", root_name="Sample.app"
            )
            repeat = self.archive(
                format,
                source=reverse,
                platform="macos",
                root_name="Sample.app",
                name="repeat",
            )
            self.assertEqual(output.read_bytes(), repeat.read_bytes())
            if format == "zip":
                with ZipFile(output) as archive:
                    for path, mode, content in entries:
                        name = path.replace("Old.app/", "Sample.app/", 1)
                        self.assertEqual(archive.read(name), content)
                        self.assertEqual(
                            archive.getinfo(name).external_attr >> 16, mode
                        )
            else:
                with tarfile.open(output) as archive:
                    self.assertEqual(
                        archive.getmember(
                            "Sample.app/Contents/Frameworks/F.framework/F"
                        ).linkname,
                        "Versions/Current/F",
                    )
                    self.assertEqual(
                        cast(
                            Any,
                            archive.extractfile(
                                "Sample.app/Contents/_CodeSignature/CodeResources"
                            ),
                        ).read(),
                        b"signed resource manifest",
                    )

    def test_invalid_archive_graphs_fail(self) -> None:
        for format, level in [("rar", 6), ("zip", -1), ("tar.xz", 10), ("tar.bz2", 0)]:
            with (
                self.subTest(format=format, level=level),
                self.assertRaises(ValueError),
            ):
                self.archive(format, level=level)
        for target in (
            "/outside",
            "../outside",
            "missing",
            "link",
            "C:/outside",
            "empty/../../outside",
            "sample/../resource 世界",
        ):
            (self.app / "link").unlink()
            (self.app / "link").symlink_to(target)
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.archive()
        bad_inputs = [
            [("Old.app/../escape", stat.S_IFREG, b"x")],
            [
                ("Old.app/file", stat.S_IFREG, b"x"),
                ("Old.app/file", stat.S_IFREG, b"y"),
            ],
            [
                ("Old.app/file", stat.S_IFREG, b"x"),
                ("Old.app/file/child", stat.S_IFREG, b"y"),
            ],
            [("Old.app/a", stat.S_IFREG, b"x"), ("Other.app/b", stat.S_IFREG, b"y")],
            [("Old.app/a", stat.S_IFREG, b"x"), ("Old.app/A", stat.S_IFREG, b"y")],
            [("Old.app/device", stat.S_IFCHR, b"")],
        ]
        for entries in bad_inputs:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.archive(
                    source=self.mac_input(entries),
                    platform="macos",
                    root_name="Sample.app",
                )

    def test_symlink_parent_components_follow_directory_links(self) -> None:
        (self.app / "folder/sub").mkdir(parents=True)
        (self.app / "folder/data").write_bytes(b"data")
        (self.app / "alias").symlink_to("folder/sub")
        (self.app / "relative").symlink_to("alias/../data")
        output = self.archive()
        with ZipFile(output) as archive:
            self.assertEqual(archive.read("Sample 世界/relative"), b"alias/../data")

    def test_bazel_rule_outputs_contain_actual_app(self) -> None:
        self.assertEqual(len(RULE_OUTPUTS), 5, "Expected ZIP and four tar rule outputs")
        with ZipFile(RULE_OUTPUTS[0]) as archive:
            self.assertEqual(archive.read("electron/electron")[:4], b"\x7fELF")
            self.assertTrue(
                archive.getinfo("electron/electron").external_attr >> 16 & 0o111
            )
            self.assertEqual(
                json.loads(archive.read("electron/resources/app/package.json"))["name"],
                "packaging-fixture",
            )
        for output in RULE_OUTPUTS[1:]:
            with (
                self.subTest(output=Path(output).suffix),
                tarfile.open(output) as archive,
            ):
                self.assertEqual(
                    cast(Any, archive.extractfile("electron/electron")).read()[:4],
                    b"\x7fELF",
                )
                self.assertEqual(
                    cast(Any, archive.extractfile("electron/icudtl.dat")).read(),
                    b"Packaging fixture data; not real ICU data.\n",
                )


if __name__ == "__main__":
    unittest.main()
