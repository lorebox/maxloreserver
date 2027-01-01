"""Isolated Make workspace with a selectable host and controlled build tools."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


class CrossBuild:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cross build ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ("Cargo.toml", "Cargo.lock", "Makefile"):
            shutil.copy2(ROOT / name, self.root)
        shutil.copytree(ROOT / "packaging", self.root / "packaging")
        (self.root / "tools").mkdir()
        shutil.copy2(ROOT / "tools/build.py", self.root / "tools")
        public = ROOT if (ROOT / "LICENSE").exists() else ROOT / "oss/public"
        for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
            shutil.copy2(public / name, self.root)
        (self.root / "tools/notices.py").write_text(
            "def collect(root, project, target): return (root / 'THIRD_PARTY_NOTICES.md').read_text(encoding='utf8')")
        (self.root / "sitecustomize.py").write_text(
            "import os, platform\nplatform.system = lambda: os.environ['TEST_HOST']\n"
            "platform.machine = lambda: os.environ.get('TEST_ARCH', 'arm64')\n")
        self.env = dict(os.environ, PATH=str(self.root), PYTHON=sys.executable,
                        PYTHONPATH=str(self.root), TEST_HOST="Darwin", LORE_VERSION="")
        self.env.pop("TARGET", None)
        self.binary = self.root / "reported" / "loreserver"
        self.binary.parent.mkdir()
        self.env["REPORT"] = json.dumps({
            "reason": "compiler-artifact", "executable": str(self.binary),
            "target": {"name": "loreserver", "kind": ["bin"]},
        })
        self.tool("cargo-zigbuild", "exit 0")
        self.tool("git", 'echo "$@" >> calls\necho "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa refs/tags/v0.16.0"')
        self.tool("cargo", """echo "$@" >> calls
if [ "$1" = generate-lockfile ]; then
    echo temporary > "${3%/*}/Cargo.lock"
    exit 0
fi
echo "$MAXLORESERVER_VERSION" > app-version
echo "$REPORT"
""")

    def write_binary(self, data):
        self.binary.write_bytes(data)
        self.binary.chmod(0o755)
        return data

    def executable(self, machine=62, kind=3):
        ident = b"\x7fELF\x02\x01\x01"
        header = struct.pack("<16sHHIQQQIHHHHHH", ident, kind, machine, 1, 0x400078, 64,
                             0, 0, 64, 56, 1, 0, 0, 0)
        segment = struct.pack("<II6Q", 1, 5, 0, 0x400000, 0, 121, 121, 4096)
        return self.write_binary(header + segment + b"\xc3")

    def macho(self, cpu=0x0100000C):
        return self.write_binary(struct.pack("<8I", 0xFEEDFACF, cpu, 0, 2, 0, 0, 0, 0))

    def pe(self, machine=0x8664):
        return self.write_binary(b"MZ" + bytes(58) + struct.pack("<I4sH", 64, b"PE\0\0", machine)
                                 + bytes(18))

    def tool(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def make(self, action, target=None, version=""):
        args = [shutil.which("make"), action, "LORE_VERSION=" + version]
        if target is not None:
            args.append("TARGET=" + target)
        return subprocess.run(args, cwd=self.root, env=self.env, text=True, capture_output=True)
