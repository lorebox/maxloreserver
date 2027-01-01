import pathlib
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class BaselineTest(unittest.TestCase):
    def test_pinned_distribution(self):
        manifest = ROOT / "Cargo.toml"
        self.assertTrue(manifest.exists(), "Missing MaxLoreServer package")
        package = tomllib.loads(manifest.read_text())
        self.assertEqual(package["package"]["name"], "maxloreserver")
        self.assertEqual(package["package"]["metadata"]["lore"]["tag"], "v0.16.1")
        commit = "b878bc10334b639f4dd5dd89b591eb16f510cb9a"
        for dep in (package["dependencies"]["lore-server"],
                    *package["patch"]["crates-io"].values()):
            self.assertEqual(dep["rev"], commit)
        toolchain = tomllib.loads((ROOT / "rust-toolchain.toml").read_text())
        self.assertRegex(toolchain["toolchain"]["channel"], r"^\d+\.\d+\.\d+$")


if __name__ == "__main__":
    unittest.main()
