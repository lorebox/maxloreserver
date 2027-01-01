import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from cross_build import CrossBuild

ROOT = pathlib.Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name == "nt", "POSIX build tools")
class CrossBuildTest(CrossBuild, unittest.TestCase):
    def test_invalid_elf_segments(self):
        elf = self.executable()
        for name, data in (
            ("header only", elf[:64]), ("short table", elf[:119]), ("short segment", elf[:-1]),
            ("no entries", elf[:56] + bytes(2) + elf[58:]),
            ("wrong entry size", elf[:54] + bytes(2) + elf[56:]),
            ("table outside file", elf[:32] + b"\xff" * 8 + elf[40:]),
            ("no PT_LOAD", elf[:64] + bytes(4) + elf[68:]),
            ("no executable segment", elf[:68] + bytes(4) + elf[72:]),
            ("file larger than memory", elf[:104] + bytes(8) + elf[112:]),
            ("entry outside segment", elf[:24] + bytes(8) + elf[32:]),
        ):
            self.write_binary(data)
            for action in ("build", "package"):
                with self.subTest(name=name, action=action):
                    result = self.make(action, "linux-amd64")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("linux-amd64", result.stderr)
                    self.assertIn("ELF", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertNotIn(".tar.gz", result.stdout)

    def test_native_format_and_architecture(self):
        self.env["CARGO_BUILD_TARGET"] = "x86_64-unknown-linux-gnu"
        for host, arch, native, other in (
            ("Darwin", "arm64", self.macho(), self.macho(0x01000007)),
            ("Linux", "x86_64", self.executable(), self.executable(183)),
            ("Windows", "AMD64", self.pe(), self.pe(0xAA64)),
        ):
            self.env.update(TEST_HOST=host, TEST_ARCH=arch)
            foreign = self.macho() if host == "Linux" else self.executable()
            for action in ("build", "package"):
                with self.subTest(host=host, action=action):
                    self.write_binary(native)
                    result = self.make(action)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    for data in (other, foreign):
                        self.write_binary(data)
                        result = self.make(action)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(host.lower(), result.stderr)
                        self.assertNotIn(".tar.gz", result.stdout)
                        self.assertNotIn("Traceback", result.stderr)

    def test_malformed_cargo_report(self):
        self.executable()
        report = json.loads(self.env["REPORT"])
        for data in ("invalid json", "null", '{"reason":"compiler-artifact","executable":"x"}',
                     self.env["REPORT"] + "\ninvalid json",
                     json.dumps(dict(report, executable=42)), json.dumps(dict(report, target=None)),
                     json.dumps(dict(report, target={"name": "loreserver", "kind": "bin"}))):
            with self.subTest(data=data):
                self.env["REPORT"] = data
                result = self.make("package", "linux-amd64")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("linux-amd64", result.stderr)
                self.assertIn("Cargo", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn(".tar.gz", result.stdout)

    def test_version_lookup_failure(self):
        for command in ("exit 2", "exit 128", "echo broken", "echo 'bogus refs/tags/v0.16.0'"):
            self.tool("git", command)
            for action in ("build", "package"):
                with self.subTest(command=command, action=action):
                    result = self.make(action, "linux-arm64", "v0.16.0")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("linux-arm64", result.stderr)
                    self.assertIn("v0.16.0", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertFalse((self.root / "calls").exists())

    def test_lockfile_failure(self):
        self.tool("cargo", 'echo "resolution failed" >&2\nexit 42')
        result = self.make("build", "linux-arm64", "v0.16.0")
        self.assertNotEqual(result.returncode, 0)
        for detail in ("linux-arm64", "v0.16.0", "resolution failed", "generate-lockfile"):
            self.assertIn(detail, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_reject_wrong_artifact(self):
        header = self.executable()
        for name, data in (
            ("missing", None), ("Mach-O", b"\xcf\xfa\xed\xfe" + bytes(60)),
            ("truncated", header[:20]), ("wrong machine", self.executable(183)),
            ("wrong header size", header[:52] + bytes(2) + header[54:]),
            ("wrong version", header[:6] + b"\x00" + header[7:]),
            ("relocatable", self.executable(kind=1)), ("32-bit", header[:4] + b"\x01" + header[5:]),
            ("big-endian", header[:5] + b"\x02" + header[6:]), ("not executable", header),
        ):
            if data is None:
                self.binary.unlink()
            else:
                self.binary.write_bytes(data)
                self.binary.chmod(0o644 if name == "not executable" else 0o755)
            for action in ("build", "package"):
                with self.subTest(name=name, action=action):
                    result = self.make(action, "linux-amd64")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("linux-amd64", result.stderr)
                    self.assertIn("loreserver", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertNotIn(".tar.gz", result.stdout)
        self.assertFalse(list((self.root / "target").glob("*.tar.gz")))

    def test_missing_artifact_report(self):
        self.env["REPORT"] = '{"reason":"build-finished","success":true}'
        for action in ("build", "package"):
            with self.subTest(action=action):
                result = self.make(action, "linux-arm64")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("linux-arm64", result.stderr)
                self.assertIn("loreserver", result.stderr)

    def test_missing_cross_tools(self):
        self.executable()
        for tool, hint in (("cargo-zigbuild", "pip install"), ("cargo", "rustup")):
            with self.subTest(tool=tool):
                (self.root / tool).unlink()
                result = self.make("package", "linux-arm64")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("linux-arm64", result.stderr)
                self.assertIn(hint, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse((self.root / "calls").exists())

    def test_cross_build_failure(self):
        self.executable()
        stale = self.root / "target/release/loreserver"
        stale.parent.mkdir(parents=True)
        stale.write_text("old", encoding="utf-8")
        self.tool("cargo", 'echo "$@" >> calls\necho "$ERROR" >&2\nexit 42')
        for error, hint in (("cannot find crate for std", "rustup target add x86_64-unknown-linux-gnu"),
                            ("Zig not found", "ziglang"), ("compile error", "compile error"),
                            ("linking failed", "linking failed")):
            with self.subTest(error=error):
                self.env["ERROR"] = error
                result = self.make("package", "linux-amd64")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("linux-amd64", result.stderr)
                self.assertIn(error, result.stderr)
                self.assertIn(hint, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(list((self.root / "target").glob("*.tar.gz")))
                self.assertNotIn("build --locked", (self.root / "calls").read_text(encoding="utf-8"))

    def test_cross_build_arguments(self):
        manifest = self.root / "Cargo.toml"
        lock = self.root / "Cargo.lock"
        original = manifest.read_bytes(), lock.read_bytes()
        for target, arch, machine in (("linux-amd64", "x86_64", 62), ("linux-arm64", "aarch64", 183)):
            for version in ("", "v0.16.0"):
                with self.subTest(target=target, version=version):
                    self.executable(machine)
                    result = self.make("build", target, version)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    lines = (self.root / "calls").read_text(encoding="utf-8").splitlines()
                    args = lines[-1]
                    self.assertTrue(args.startswith("zigbuild "), args)
                    for flag in ("--locked", "--release", "--bin loreserver",
                                 "--message-format=json-render-diagnostics",
                                 f"--target {arch}-unknown-linux-gnu.2.28"):
                        self.assertIn(flag, args)
                    self.assertIn(version or "v0.16.1", result.stdout)
                    self.assertEqual((self.root / "app-version").read_text(encoding="utf-8").strip(),
                                     (version or "v0.16.1") + "-dev.unknown")
                    if version:
                        self.assertIn("generate-lockfile", lines[-2])
                        self.assertNotIn(str(manifest), args)
                    else:
                        self.assertIn(str(manifest), args)
                    self.assertEqual((manifest.read_bytes(), lock.read_bytes()), original)

    def test_invalid_target_before_lookup_or_build(self):
        for action in ("build", "package"):
            for host, target in (("Darwin", ""), ("Darwin", "linux-amd"),
                                 ("Linux", "linux-amd64"), ("Windows", "linux-arm64")):
                with self.subTest(action=action, host=host, target=target):
                    self.env["TEST_HOST"] = host
                    result = self.make(action, target, "v0.16.0")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((self.root / "calls").exists(), result.stderr)
                    for keyword in ("TARGET", "macOS", "linux-amd64", "linux-arm64"):
                        self.assertIn(keyword, result.stderr)


class BuildTest(unittest.TestCase):
    def test_utf8_build_output(self):
        run = subprocess.run

        def diagnostic(args, **kwargs):
            command = [sys.executable, "-c", "import sys; sys.stderr.buffer.write('═'.encode())"]
            return run(command, **kwargs)

        with patch("subprocess._text_encoding", return_value="cp1252"), patch("subprocess.run", diagnostic):
            self.assertEqual(self.run_make("build").stdout, "═")

    def run_make(self, target, version=None):
        env = os.environ.copy()
        env.pop("TARGET", None)
        env.pop("LORE_VERSION", None)
        args = ["make", target]
        if version is not None:
            args.append("LORE_VERSION=" + version)
        return subprocess.run(args, cwd=ROOT, env=env, encoding="utf-8",
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    @unittest.skipIf(os.name == "nt", "Homebrew uses POSIX executables")
    def test_cargo_lookup(self):
        with tempfile.TemporaryDirectory(prefix="rust tools ") as tmp:
            root = pathlib.Path(tmp)
            make = shutil.which("make")
            env = dict(os.environ, PATH=tmp, PYTHON=sys.executable, LORE_VERSION="")
            env.pop("TARGET", None)

            def run(target):
                return subprocess.run([make, target], cwd=ROOT, env=env, encoding="utf-8",
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

            def tool(path, body):
                path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
                path.chmod(0o700)

            brew = root / "brew"
            cargo = root / "rustup/bin/cargo"
            cargo.parent.mkdir(parents=True)
            tool(brew, 'test "$*" = "--prefix rustup" || exit 1\necho "$PATH/rustup"')
            tool(cargo, 'echo homebrew-cargo >&2\nexit 42')
            for target in ("build", "package"):
                with self.subTest(target=target):
                    result = run(target)
                    self.assertIn("homebrew-cargo", result.stdout)
                    self.assertNotEqual(result.returncode, 0)

            tool(root / "cargo", 'echo path-cargo >&2\nexit 42')
            self.assertIn("path-cargo", run("package").stdout)
            (root / "cargo").unlink()
            cargo.unlink()
            for state in ("missing rustup", "broken brew", "missing brew"):
                with self.subTest(state=state):
                    if state == "broken brew":
                        tool(brew, "exit 1")
                    elif state == "missing brew":
                        brew.unlink()
                    result = run("package")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Cargo", result.stdout)
                    self.assertIn("PATH", result.stdout)
                    self.assertNotIn("Traceback", result.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX development target")
    def test_dev_build_and_config_protection(self):
        with tempfile.TemporaryDirectory(prefix="dev build ") as tmp:
            root = pathlib.Path(tmp)
            (root / "packaging").symlink_to(ROOT / "packaging", target_is_directory=True)
            (root / "tools").symlink_to(ROOT / "tools", target_is_directory=True)
            cargo = root / "cargo"
            cargo.write_text('#!/bin/sh\necho "$@" > "$ARGS"\nexit 42\n', encoding="utf-8")
            cargo.chmod(0o700)
            env = dict(os.environ, ARGS=str(root / "args"), PATH=tmp + os.pathsep + os.environ["PATH"])
            result = subprocess.run(["make", "-f", ROOT / "Makefile", "dev"],
                                    cwd=root, env=env, capture_output=True, encoding="utf-8")
            self.assertNotEqual(result.returncode, 0)
            args = root / "args"
            self.assertTrue(args.is_file(), result.stderr)
            self.assertEqual(args.read_text(encoding="utf-8").split(),
                             ["build", "--locked", "--bin", "loreserver",
                              "--message-format=json-render-diagnostics"])
            self.assertEqual((root / "dev/local.toml").stat().st_mode & 0o777, 0o600)

            binary = root / "custom path/loreserver"
            binary.parent.mkdir()
            binary.write_text('#!/bin/sh\necho "$@" >> calls\nexit 1\n', encoding="utf-8")
            binary.chmod(0o700)
            report = json.dumps({"reason": "compiler-artifact", "executable": str(binary),
                                 "target": {"name": "loreserver", "kind": ["bin"]}})
            cargo.write_text(f'#!/bin/sh\necho "$@" > "$ARGS"\necho \'{report}\'\n', encoding="utf-8")
            result = subprocess.run(["make", "-f", ROOT / "Makefile", "dev"],
                                    cwd=root, env=env, capture_output=True, encoding="utf-8")
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((root / "dev/calls").is_file(), result.stderr)

            (root / "dev/data").mkdir()
            local = root / "dev/local.toml"
            local.unlink()
            args.unlink()
            result = subprocess.run(["make", "-f", ROOT / "Makefile", "dev"],
                                    cwd=root, env=env, capture_output=True, encoding="utf-8")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(local.exists() or args.exists())
            self.assertIn("dev/local.toml", result.stderr)
            subprocess.run(["make", "-f", ROOT / "Makefile", "dev/local.toml"],
                           cwd=root, env=env, check=True)
            self.assertTrue(local.is_file())

    def test_invalid_version_rejected_before_build(self):
        for target in ["build", "package"]:
            with self.subTest(target=target):
                result = self.run_make(target, "../invalid")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid LORE_VERSION", result.stdout)

    def test_default_and_explicit_baseline(self):
        for version in [None, "v0.16.1"]:
            with self.subTest(version=version):
                result = self.run_make("build", version)
                self.assertEqual(result.returncode, 0, result.stdout[-2000:])
                self.assertIn("v0.16.1", result.stdout)
                self.assertIn("b878bc10334b639f4dd5dd89b591eb16f510cb9a", result.stdout)
                binary = ROOT / "target/release" / ("loreserver.exe" if os.name == "nt" else "loreserver")
                reported = subprocess.check_output([binary, "--version"], encoding="utf-8")
                self.assertIn("v0.16.1", reported)
                self.assertIn("b878bc10334b639f4dd5dd89b591eb16f510cb9a", reported)


if __name__ == "__main__":
    unittest.main()
