"""Exercise the actual Make entry point, archives and platform-specific layout."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from cross_build import CrossBuild

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import build

WIN = os.name == "nt"
EXE = "loreserver.exe" if WIN else "loreserver"


def make_package(version="", root=ROOT, env=None):
    env = dict(os.environ if env is None else env)
    env.pop("TARGET", None)
    output = subprocess.check_output(["make", "package", "LORE_VERSION=" + version],
                                     cwd=root, env=env, encoding="utf-8")
    return Path(output.splitlines()[-1])


@unittest.skipIf(WIN, "POSIX build tools")
class CrossPackageTest(CrossBuild, unittest.TestCase):
    def test_package_uses_this_build_and_protects_settings(self):
        stale = self.root / "target/release/loreserver"
        stale.parent.mkdir(parents=True)
        stale.write_text("old", encoding="utf-8")
        fresh = self.macho()
        result = self.make("package")
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = Path(result.stdout.splitlines()[-1])
        self.assertEqual(archive.parent, self.root / "target")
        self.assertEqual(archive.name, "maxloreserver-v0.16.1-dev.unknown-darwin-arm64.tar.gz")
        shutil.unpack_archive(archive, self.root)
        app = self.root / "maxloreserver"
        for name in ("NOTICE", "LICENSE", "THIRD_PARTY_NOTICES.md"):
            self.assertTrue((app / name).is_file(), name)
        self.assertEqual((app / "local.toml").stat().st_mode & 0o777, 0o600)
        self.assertEqual((app / "bin/loreserver").read_bytes(), fresh)

    def test_changed_release_inputs_preserve_previous_archive(self):
        (self.root / ".git").mkdir()
        self.tool("git", """case "$1" in
    rev-parse) echo abcdef0 ;;
    tag) echo v0.16.1-maxloreserver.1 ;;
    diff) test ! -f modified ;;
esac""")
        self.macho()
        output = self.root / "target/maxloreserver-v0.16.1.1-darwin-arm64.tar.gz"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"prior release")
        self.tool("cargo", 'echo changed > modified\necho "$REPORT"')
        result = self.make("package")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("version changed", result.stderr)
        self.assertEqual(output.read_bytes(), b"prior release")

    def test_target_archives(self):
        (self.root / ".git").mkdir()
        self.tool("git", """case "$1" in
    rev-parse) echo abcdef0 ;;
    tag) echo "$TAG" ;;
    diff) exit 0 ;;
esac""")
        expected = {}
        for tag, version in (("", "v0.16.1-dev.abcdef0"), ("v0.16.1-maxloreserver.2", "v0.16.1.2")):
            self.env["TAG"] = tag
            for target, machine in ((None, 0), ("linux-amd64", 62), ("linux-arm64", 183)):
                data = self.executable(machine, kind=2) if target else self.macho()
                result = self.make("package", target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.root / "app-version").read_text(encoding="utf-8").strip(), version)
                suffix = target or "darwin-arm64"
                archive = self.root / "target" / f"maxloreserver-{version}-{suffix}.tar.gz"
                self.assertEqual(result.stdout.splitlines()[-1], str(archive))
                expected[archive] = data
        for archive, data in expected.items():
            with tempfile.TemporaryDirectory() as tmp:
                shutil.unpack_archive(archive, tmp)
                app = Path(tmp) / "maxloreserver"
                self.assertEqual((app / "bin/loreserver").read_bytes(), data)
                self.assertTrue(os.access(app / "bin/loreserver", os.X_OK))
                self.assertEqual((app / "local.toml").stat().st_mode & 0o777, 0o600)
                for script in ("start.sh", "stop.sh", "restart.sh"):
                    self.assertTrue(os.access(app / script, os.X_OK))

    def test_failure_preserves_packages_and_retry_replaces_only_target(self):
        (self.root / "target").mkdir()
        prefix = "maxloreserver-v0.16.1-dev.unknown-"
        files = [self.root / "target" / (prefix + arch + ".tar.gz")
                 for arch in ("linux-amd64", "linux-arm64", "darwin-arm64")]
        for path in files:
            path.write_bytes(b"previous")
        self.binary.write_bytes(self.executable()[:64])
        bad = self.make("package", "linux-amd64")
        self.assertNotEqual(bad.returncode, 0)
        self.assertNotIn(".tar.gz", bad.stdout)
        self.assertEqual(files[0].read_bytes(), b"previous")
        self.executable()
        script = self.root / "packaging/start.sh"
        script.rename(script.with_suffix(".old"))
        result = self.make("package", "linux-amd64")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(".tar.gz", result.stdout)
        for path in files:
            self.assertEqual(path.read_bytes(), b"previous")
        script.with_suffix(".old").rename(script)
        self.binary.write_bytes(self.executable() + b"retry")
        retry = self.make("package", "linux-amd64")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout.splitlines()[-1], str(files[0]))
        shutil.unpack_archive(files[0], self.root)
        self.assertEqual((self.root / "maxloreserver/bin/loreserver").read_bytes(),
                         self.binary.read_bytes())
        for path in files[1:]:
            self.assertEqual(path.read_bytes(), b"previous")


class PackageTest(unittest.TestCase):
    def test_archive_version(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(build, "ROOT", Path(tmp)):
            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false", *args],
                    cwd=tmp, encoding="utf-8").strip()

            git("init", "-q")
            self.assertEqual(build.archive_version("v0.16.1"), "v0.16.1-dev.unknown")
            source = Path(tmp) / "source"
            source.write_text("original", encoding="utf-8")
            git("add", "source")
            git("commit", "-qm", "Fixture")
            dev = "v0.16.1-dev." + git("rev-parse", "--short=7", "HEAD")
            self.assertEqual(build.archive_version("v0.16.1"), dev)
            git("tag", "v0.16.1-maxloreserver.1-rc")
            git("tag", "v0.16.0-maxloreserver.3")
            self.assertEqual(build.archive_version("v0.16.1"), dev)
            self.assertEqual(build.archive_version("v0.16.0"), "v0.16.0.3")
            git("tag", "-a", "v0.16.1-maxloreserver.1", "-m", "Release")
            self.assertEqual(build.archive_version("v0.16.1"), "v0.16.1.1")
            for n in (2, 10):
                git("tag", f"v0.16.1-maxloreserver.{n}")
            self.assertEqual(build.archive_version("v0.16.1"), "v0.16.1.10")
            source.write_text("edited", encoding="utf-8")
            self.assertEqual(build.archive_version("v0.16.1"), dev)

    def test_archive_stem(self):
        for system, machine, suffix in [
            ("Linux", "x86_64", "linux-amd64"), ("Linux", "aarch64", "linux-arm64"),
            ("Darwin", "arm64", "darwin-arm64"), ("Windows", "AMD64", "windows-amd64"),
        ]:
            with self.subTest(system=system, machine=machine):
                self.assertEqual(build.archive_stem("v0.16.1.1", system, machine),
                                 f"maxloreserver-v0.16.1.1-{suffix}")

    def test_windows_foreground_exit(self):
        shell = shutil.which("powershell.exe" if WIN else "pwsh")
        if not shell:
            self.skipTest("PowerShell unavailable")
        with tempfile.TemporaryDirectory(prefix="foreground launcher ") as tmp:
            app = Path(tmp)
            for name in ("start.ps1", "stop.ps1", "local.toml"):
                shutil.copy2(ROOT / "packaging" / name, app)
            # Simulate a service exiting before the first listener probe.
            script = app / "run.ps1"
            script.write_text(r"""
function Get-CimInstance { return $null }
function Start-Process {
    param($FilePath, $ArgumentList, $WorkingDirectory, [switch]$PassThru, $WindowStyle)
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $env:TEST_PYTHON
    $info.Arguments = '-c "import sys; sys.exit(' + $env:TEST_EXIT + ')"'
    $info.UseShellExecute = $false
    return [Diagnostics.Process]::Start($info)
}
& (Join-Path $PSScriptRoot 'start.ps1') -Foreground
exit $LASTEXITCODE
""", encoding="utf-8")
            for code in (0, 23):
                with self.subTest(code=code):
                    result = subprocess.run(
                        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
                        cwd=app, env=dict(os.environ, TEST_PYTHON=sys.executable, TEST_EXIT=str(code)),
                        timeout=30, capture_output=True)
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertFalse((app / "server.pid").exists())

    def test_windows_sources(self):
        for action in ("start", "stop", "restart"):
            script = ROOT / "packaging" / (action + ".ps1")
            self.assertTrue(script.is_file(), action)
            self.assertIn("$PSScriptRoot", script.read_text(encoding="utf-8"))
        start = (ROOT / "packaging/start.ps1").read_text(encoding="utf-8")
        self.assertIn("$Foreground", start)
        self.assertIn("--check-listener", start)
        self.assertIn("-OwningProcess $instance.Id", start)
        self.assertIn("Join-Path $PSScriptRoot 'local.toml'", start)
        self.assertIn(r"bin\loreserver.exe --config . >>", start)
        stop = (ROOT / "packaging/stop.ps1").read_text(encoding="utf-8")
        self.assertIn("GenerateConsoleCtrlEvent", stop)
        self.assertIn("Console helper failed", stop)
        self.assertIn("Timed out waiting", stop)
        self.assertNotIn("Stop-Process", stop)
        server = (ROOT / "src/bin/loreserver.rs").read_text(encoding="utf-8")
        self.assertIn("SetConsoleCtrlHandler(std::ptr::null(), 0)", server)
        self.assertLess(server.index("restore_console_interrupts()?"), server.index("server_main(config)"))

    def test_package(self):
        for version in ["", "v0.16.1"]:
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                archive = make_package(version)
                self.assertTrue(archive.name.startswith("maxloreserver-v0.16.1"))
                self.assertTrue(archive.name.endswith(".zip" if WIN else ".tar.gz"))
                shutil.unpack_archive(archive, tmp)
                app = Path(tmp) / "maxloreserver"
                self.assertIn("Rekonor Dex", (app / "NOTICE").read_text(encoding="utf8"))
                self.assertIn("Apache License", (app / "LICENSE").read_text(encoding="utf8"))
                notices = (app / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf8")
                self.assertIn("Copyright (c) 2023 Roblox", notices)
                if "## option-ext 0.2.0 —" in notices:
                    self.assertIn("Mozilla Public License Version 2.0", notices)
                    self.assertIn("Exhibit B", notices)
                binary = app / "bin" / EXE
                self.assertEqual(list(app.glob("*.toml")), [app / "local.toml"])
                if not WIN:
                    self.assertEqual((app / "local.toml").stat().st_mode & 0o777, 0o600)
                self.assertEqual((app / "local.toml").read_bytes(),
                                 (ROOT / "packaging/local.toml").read_bytes())
                for action in ["start", "stop", "restart"]:
                    path = app / (action + (".ps1" if WIN else ".sh"))
                    self.assertTrue(path.is_file() and (WIN or os.access(path, os.X_OK)))
                report = subprocess.check_output([binary, "--version"], encoding="utf-8")
                app_version = build.archive_version("v0.16.1")
                self.assertTrue(archive.name.startswith(f"maxloreserver-{app_version}-"))
                self.assertTrue(report.startswith(f"MaxLoreServer {app_version} / Lore v0.16.1 ("), report)
                self.assertEqual(subprocess.check_output([binary, "-V"], encoding="utf-8"), report)
                self.assertIn("b878bc10334b639f4dd5dd89b591eb16f510cb9a", report)


if __name__ == "__main__":
    unittest.main()
