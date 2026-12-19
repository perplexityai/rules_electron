import json
from pathlib import Path
import sys
import unittest
import zipfile


class SmokeTest(unittest.TestCase):
    def test_consumer_outputs(self):
        package_json_path = Path(sys.argv[1])
        asar_path = Path(sys.argv[2])
        zip_path = Path(sys.argv[3])

        manifest = json.loads(package_json_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "rules-electron-bcr-test")
        self.assertEqual(manifest["version"], "1.2.3")

        self.assertGreater(asar_path.stat().st_size, 0)

        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
        self.assertIn("package_json.json", names)
        self.assertIn("main.js", names)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
