"""Build a pinned distribution or probe an explicit Lore release in isolation."""
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
from typing import NamedTuple


class LinuxTarget(NamedTuple):
    triple: str
    elf_machine: int


ROOT = Path(__file__).resolve().parents[1]
TARGET_DIR = ROOT / "target"
LINUX_TARGETS = {
    "linux-amd64": LinuxTarget("x86_64-unknown-linux-gnu", 62),
    "linux-arm64": LinuxTarget("aarch64-unknown-linux-gnu", 183),
}
ZIG_INSTALL = "python -m pip install cargo-zigbuild==0.25.0 ziglang==0.15.2"


def build_target():
    target = os.environ.get("TARGET")
    if target is not None and (target not in LINUX_TARGETS or platform.system() != "Darwin"):
        sys.exit(f"Invalid TARGET={target!r}. On macOS use linux-amd64 or linux-arm64. "
                 "Omit TARGET for a native build.")
    return target


def platform_name(system, machine):
    machine = machine.lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system.lower()}-{arch}"


def check_elf(binary, header, expected_machine):
    if len(header) != 64 or not header.startswith(b"\x7fELF\x02\x01\x01"):
        raise ValueError("expected a little-endian ELF64 executable")
    kind, machine, version, entry, offset, size, stride, count = struct.unpack_from(
        "<HHIQQ12xHHH", header, 16)
    if kind not in (2, 3) or version != 1 or size != 64 or machine != expected_machine:
        raise ValueError(f"invalid ELF header (type={kind}, machine={machine}, expected={expected_machine})")

    length = os.fstat(binary.fileno()).st_size
    if offset < size or not count or stride != 56 or offset + count * stride > length:
        raise ValueError("missing or truncated ELF program header table")
    binary.seek(offset)
    has_entry = False
    for _ in range(count):
        segment = binary.read(stride)
        if len(segment) != stride:
            raise ValueError("truncated ELF program header")
        kind, flags, start, address, _, filesz, memsz, _ = struct.unpack("<II6Q", segment)
        if filesz and start + filesz > length:
            raise ValueError("ELF segment extends beyond the file")
        if kind == 1:  # PT_LOAD
            if filesz > memsz:
                raise ValueError("invalid ELF load segment size")
            if flags & 1 and address <= entry < address + filesz:  # PF_X
                has_entry = True
    if not has_entry:
        raise ValueError("ELF entry point is outside executable load segments")


def check_binary(path, target):
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"missing or non-executable loreserver at {path}")
    with path.open("rb") as binary:
        header = binary.read(64)
        if target in LINUX_TARGETS:
            check_elf(binary, header, LINUX_TARGETS[target].elf_machine)
        elif target in ("darwin-arm64", "darwin-amd64"):
            cpu = 0x0100000C if target == "darwin-arm64" else 0x01000007
            if len(header) < 32 or struct.unpack_from("<II4xI", header) != (0xFEEDFACF, cpu, 2):
                raise ValueError("expected a matching Mach-O executable")
        elif target in ("windows-amd64", "windows-arm64"):
            if len(header) != 64 or not header.startswith(b"MZ"):
                raise ValueError("expected a Windows executable")
            binary.seek(struct.unpack_from("<I", header, 60)[0])
            machine = 0x8664 if target == "windows-amd64" else 0xAA64
            if binary.read(6) != struct.pack("<4sH", b"PE\0\0", machine):
                raise ValueError("expected a matching PE executable")
        else:
            raise ValueError(f"unsupported native platform {target}")


def ensure_cargo(target=None):
    """Use the selected toolchain first, then Homebrew's keg-only rustup."""
    if shutil.which("cargo"):
        return
    if shutil.which("brew"):
        result = subprocess.run(["brew", "--prefix", "rustup"], capture_output=True, encoding="utf-8")
        prefix = result.stdout.strip()
        if result.returncode == 0 and prefix:
            bindir = str(Path(prefix) / "bin")
            if shutil.which("cargo", path=bindir):
                os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", os.defpath)
                return
    prefix = f"{target}: " if target else ""
    sys.exit(prefix + "Cargo not found. Install Rust with rustup or add Cargo's bin directory to PATH.")


def resolve_tag(repository, version):
    ref = "refs/tags/" + version
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", repository, ref, ref + "^{}"],
        stdout=subprocess.PIPE, encoding="utf-8"
    )
    if result.returncode == 2:
        raise ValueError(f"Lore tag {version} not found")
    if result.returncode:
        raise ValueError(f"git ls-remote failed for Lore {version} (exit {result.returncode})")
    refs = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2 or not re.fullmatch(r"[0-9a-f]{40}", fields[0]):
            raise ValueError(f"invalid Git response for Lore {version}")
        refs[fields[1]] = fields[0]
    if ref not in refs:
        raise ValueError(f"missing Git ref for Lore {version}")
    return refs.get(ref + "^{}", refs[ref])


def cargo_executable(output):
    executable = None
    for number, line in enumerate(output.splitlines(), 1):
        try:
            record = json.loads(line)
            if record["reason"] != "compiler-artifact" or record.get("executable") is None:
                continue
            target = record["target"]
            if target["name"] != "loreserver":
                continue
            if not isinstance(target["kind"], list):
                raise ValueError
            if "bin" in target["kind"]:
                path = record["executable"]
                if not isinstance(path, str) or not path or "\0" in path:
                    raise ValueError
                executable = Path(path)
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"invalid Cargo build report on line {number}") from None
    if executable is None:
        raise ValueError("Cargo did not report a loreserver executable")
    return executable


def build(target):
    manifest = (ROOT / "Cargo.toml").read_text(encoding="utf-8")
    config = tomllib.loads(manifest)
    baseline = config["package"]["metadata"]["lore"]["tag"]
    version = os.environ.get("LORE_VERSION") or baseline
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version):
        sys.exit("Invalid LORE_VERSION: expected vMAJOR.MINOR.PATCH")
    ensure_cargo(target)
    command = ["cargo", "build"]
    if target:
        if not shutil.which("cargo-zigbuild"):
            sys.exit(f"{target}: cargo-zigbuild not found. Activate the virtual environment "
                     f"or run: {ZIG_INSTALL}")
        triple = LINUX_TARGETS[target].triple
        command = ["cargo", "zigbuild", "--target", triple + ".2.28"]
    lore = config["dependencies"]["lore-server"]
    commit = lore["rev"]
    if version != baseline:
        commit = resolve_tag(lore["git"], version)
    app_version = archive_version(version)
    print(f"Building Lore {version} ({commit})", flush=True)
    TARGET_DIR.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TARGET_DIR) as staging:
        project = ROOT
        if version != baseline:
            project = Path(staging)
            for name in ("src", "proto"):
                if (ROOT / name).exists():
                    shutil.copytree(ROOT / name, project / name)
            if (ROOT / "build.rs").exists():
                shutil.copy2(ROOT / "build.rs", project)
            (project / "Cargo.toml").write_text(
                manifest.replace(lore["rev"], commit).replace(baseline, version), encoding="utf-8"
            )
            lock = subprocess.run(["cargo", "generate-lockfile", "--manifest-path",
                                   project / "Cargo.toml"])
            if lock.returncode:
                raise ValueError(f"cargo generate-lockfile failed for Lore {version} (exit {lock.returncode})")
        result = subprocess.run(
            [*command, "--locked", "--release", "--bin", "loreserver",
             "--manifest-path", project / "Cargo.toml", "--target-dir", TARGET_DIR,
             "--message-format=json-render-diagnostics"],
            env=dict(os.environ, MAXLORESERVER_VERSION=app_version), stdout=subprocess.PIPE, encoding="utf-8")
        if result.returncode:
            if target:
                sys.exit(f"Build failed for {target}. See the compiler output above.\n"
                         f"If dependencies are missing, run: rustup target add {triple}\n"
                         f"In the activated virtual environment: {ZIG_INSTALL}")
            sys.exit(result.returncode)
        executable = cargo_executable(result.stdout)
        check_binary(executable, target or platform_name(platform.system(), platform.machine()))
        if sys.argv[1] == "package":
            public = ROOT if (ROOT / "LICENSE").exists() else ROOT / "oss/public"
            sys.path.insert(0, str(public / "tools"))
            import notices
            text = notices.collect(public, project, triple if target else None)
            package(executable, version, app_version, target, public, text)
    return executable, version, app_version


def archive_version(version):
    if not (ROOT / ".git").exists() or not shutil.which("git"):
        return f"{version}-dev.unknown"

    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, encoding="utf-8")

    head = git("rev-parse", "--short=7", "HEAD")
    if head.returncode:
        return f"{version}-dev.unknown"
    tags = git("tag", "--points-at", "HEAD")
    pattern = re.compile(re.escape(version) + r"-maxloreserver\.([1-9][0-9]*)")
    releases = [int(match[1]) for tag in tags.stdout.splitlines()
                if (match := pattern.fullmatch(tag))]
    if tags.returncode == 0 and releases and git("diff", "--quiet", "HEAD", "--").returncode == 0:
        return f"{version}.{max(releases)}"
    return f"{version}-dev.{head.stdout.strip()}"


def archive_stem(version, system, machine):
    return f"maxloreserver-{version}-{platform_name(system, machine)}"


def package(executable, lore_version, app_version, target, public, text):
    system, machine = target.split("-") if target else (platform.system(), platform.machine())
    stem = archive_stem(app_version, system, machine)
    windows = system == "Windows"
    binary = "loreserver.exe" if windows else "loreserver"
    extension = ".ps1" if windows else ".sh"
    with tempfile.TemporaryDirectory(dir=TARGET_DIR) as tmp:
        app = Path(tmp) / "maxloreserver"
        (app / "bin").mkdir(parents=True)
        shutil.copy2(executable, app / "bin" / binary)
        shutil.copy2(ROOT / "packaging/local.toml", app)
        if not windows:
            (app / "local.toml").chmod(0o600)
        for script in ("start", "stop", "restart"):
            shutil.copy2(ROOT / "packaging" / (script + extension), app)
        for name in ("LICENSE", "NOTICE"):
            shutil.copy2(public / name, app)
        (app / "THIRD_PARTY_NOTICES.md").write_text(text, encoding="utf8")
        output = shutil.make_archive(str(Path(tmp) / stem),
                                     "zip" if windows else "gztar",
                                     root_dir=tmp, base_dir=app.name)
        dest = TARGET_DIR / Path(output).name
        if archive_version(lore_version) != app_version:
            raise ValueError("application version changed during packaging; rebuild and retry")
        os.replace(output, dest)
        print(dest)


if __name__ == "__main__":
    target = build_target()
    expected = target or platform_name(platform.system(), platform.machine())
    try:
        build(target)
    except (ValueError, OSError) as error:
        sys.exit(f"{expected}: loreserver: {error}")
