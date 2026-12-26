import io
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from tools.ci.run_native_smoke import extract_variant
from tools.ci.smoke_shards import archive_name


class ArtifactHandoffTest(unittest.TestCase):
    def test_archive_name_rejects_unknown_shards(self) -> None:
        with self.assertRaises(ValueError):
            archive_name("../other")

    def test_variant_extraction_rejects_escape_and_links(self) -> None:
        for name, mode in [
            ("windows_x86_64_msvc/../../escape", 0o100644),
            ("windows_x86_64_msvc/app/link", 0o120777),
        ]:
            content = io.BytesIO()
            with ZipFile(content, "w") as archive:
                info = ZipInfo(name)
                info.external_attr = mode << 16
                archive.writestr(info, b"data")
            with (
                tempfile.TemporaryDirectory() as directory,
                ZipFile(content) as archive,
            ):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    extract_variant(archive, Path(directory), "windows_x86_64_msvc")
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_file_directory_collisions_fail_before_extracting(self) -> None:
        prefix = "windows_x86_64_msvc/app/"
        for names in (
            ("cache", "cache/empty/"),
            ("cache", "cache/"),
            ("cache", "CACHE/empty/"),
            ("cache/", "CACHE/"),
        ):
            content = io.BytesIO()
            with ZipFile(content, "w") as archive:
                for name in names:
                    archive.writestr(
                        prefix + name, b"" if name.endswith("/") else b"file"
                    )
            with (
                tempfile.TemporaryDirectory() as directory,
                ZipFile(content) as archive,
            ):
                with self.subTest(names=names), self.assertRaises(ValueError):
                    extract_variant(archive, Path(directory), "windows_x86_64_msvc")
                self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
