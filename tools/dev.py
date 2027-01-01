"""Manage the development server in the current checkout."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

if __package__:
    from .build import ensure_cargo
else:
    from build import ensure_cargo

DEV = Path.cwd() / "dev"
PID = DEV / "server.pid"
BINARY = DEV / "server.path"
LOG = DEV / "logs/server.log"
HOOK_LOG = DEV / "logs/app.log"
START_TIMEOUT = 20
STOP_TIMEOUT = 30


def build():
    config = DEV / "local.toml"
    if not config.exists() and not (DEV / "data").exists():
        template = Path("packaging/local.toml").read_bytes()
        with config.open("xb") as output:
            output.write(template)
    if not config.is_file() or not os.access(config, os.R_OK):
        sys.exit("Restore dev/local.toml before starting the existing instance.")

    ensure_cargo()
    report = subprocess.check_output(
        ["cargo", "build", "--locked", "--bin", "loreserver",
         "--message-format=json-render-diagnostics"], text=True)
    for item in map(json.loads, report.splitlines()):
        if (item.get("reason") == "compiler-artifact" and item.get("executable")
                and item["target"]["name"] == "loreserver" and "bin" in item["target"]["kind"]):
            return Path(item["executable"]).resolve()
    sys.exit("Cargo did not report a loreserver executable")


def probe_listener(executable, timeout=START_TIMEOUT):
    result = subprocess.run([executable, "--check-listener"], cwd=DEV,
                            stdout=subprocess.PIPE, timeout=timeout)
    if result.returncode == 3:
        return None
    if result.returncode:
        sys.exit("Check the public gRPC listener in dev/local.toml")
    # Lore prints configuration diagnostics before the probe result.
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(b"grpc-listener="):
            return line.removeprefix(b"grpc-listener=").decode("ascii")
    sys.exit("The listener probe did not report the public gRPC address")


def owns_listener(pid, address, timeout):
    host, port = address.rsplit(":", 1)
    family = 6 if host.startswith("[") else 4
    # macOS can exclude dual-stack sockets from -i6. Match each file's type
    # and endpoint together because both wildcard families render as *:port.
    endpoint = f"*:{port}" if host in ("0.0.0.0", "[::]") else address
    result = subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{port}",
         "-sTCP:LISTEN", "-Fftn"], capture_output=True, timeout=timeout)
    expected = {f"tIPv{family}".encode(), f"n{endpoint}".encode()}
    return result.returncode == 0 and any(
        expected.issubset(record.splitlines()) for record in result.stdout.split(b"\nf")[1:])


@contextmanager
def locked():
    with (DEV / "server.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def clear_record():
    PID.unlink(missing_ok=True)
    BINARY.unlink(missing_ok=True)


def owned(pid):
    try:
        if os.getsid(pid) != pid:
            return False
        result = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                                env=dict(os.environ, LC_ALL="C.UTF-8"),
                                capture_output=True, encoding="utf-8")
        if result.returncode or not result.stdout.strip():
            os.kill(pid, 0)
            sys.exit(f"Cannot confirm the identity of process {pid}")
    except ProcessLookupError:
        return False
    except UnicodeError:
        sys.exit(f"Cannot confirm the identity of process {pid}: invalid ps output")

    command = result.stdout.strip()
    suffix = f" --config {DEV}"
    if not command.startswith("/") or not command.endswith("/loreserver" + suffix):
        return False
    # The process looks like this instance. Missing evidence is not a stale PID.
    try:
        recorded = BINARY.read_text()
    except (OSError, UnicodeError) as error:
        sys.exit(f"Cannot confirm the identity of process {pid}: {BINARY}: {error}")
    if recorded != command.removesuffix(suffix):
        sys.exit(f"Cannot confirm the identity of process {pid}: check {BINARY}")
    return True


def current():
    try:
        raw = PID.read_bytes().strip()
    except FileNotFoundError:
        if not BINARY.exists():
            return None
        sys.exit(f"Missing {PID}. Verify the running instance before restoring its PID.")
    if not raw.isdigit() or len(raw) > 10 or not 1 < int(raw) <= 2**31 - 1:
        sys.exit(f"Invalid {PID}. Verify the running instance before restoring its PID.")
    pid = int(raw)
    if owned(pid):
        return pid
    clear_record()
    return None


def stop():
    pid = current()
    if pid is None:
        print("Development server is not running.")
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        clear_record()
        return
    deadline = time.monotonic() + STOP_TIMEOUT
    while current() == pid:
        if time.monotonic() >= deadline:
            sys.exit(f"Shutdown timed out for {pid}")
        time.sleep(.1)
    print(f"Stopped {pid}")


def start(executable, live):
    if probe_listener(executable):
        sys.exit("Configured gRPC listener is already in use")
    LOG.parent.mkdir(exist_ok=True)
    HOOK_LOG.touch()
    command = [executable, "--config", DEV]
    if live:
        child = subprocess.Popen(command, cwd=DEV, start_new_session=True)
    else:
        with LOG.open("ab") as log:
            child = subprocess.Popen(command, cwd=DEV, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        BINARY.write_text(str(executable))
        PID.write_text(f"{child.pid}\n")
        if live:
            return child
        deadline = time.monotonic() + START_TIMEOUT
        while child.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                sys.exit(f"Startup timed out. See {LOG}")
            address = probe_listener(executable, remaining)
            if address and child.poll() is None:
                if not owns_listener(child.pid, address, deadline - time.monotonic()):
                    sys.exit(f"Cannot confirm process {child.pid} owns {address}. See {LOG}")
                if child.poll() is not None:
                    break
                print(f"Started {child.pid}. See {LOG}")
                return
            time.sleep(.1)
        sys.exit(f"Startup failed. See {LOG}")
    except BaseException:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        clear_record()
        raise


def terminate(signum, _frame):
    # Make may forward the same signal the terminal sent to the process group.
    signal.signal(signum, signal.SIG_IGN)
    sys.exit(128 + signum)


def main():
    os.umask(0o077)
    action = sys.argv[1]
    if action == "logs":
        paths = [str(path) for path in (LOG, HOOK_LOG) if path.is_file()]
        if not paths:
            print("No logs yet. Start the server with make dev.")
            return
        os.execvp("tail", ["tail", "-n", "20", "-F", *paths])

    DEV.mkdir(exist_ok=True)
    signal.signal(signal.SIGTERM, terminate)
    if action == "live":
        signal.signal(signal.SIGHUP, terminate)
    with locked():
        if action == "stop":
            return stop()
        pid = current()
        if pid and action != "restart":
            sys.exit(f"Already running as {pid}. Use make logs or make restart.")
        if action != "live" and not shutil.which("lsof"):
            sys.exit("Install lsof to verify the background server's gRPC listener.")
        executable = build()
        if pid:
            # Validate settings first. The old server may still own the port.
            probe_listener(executable)
            stop()
        child = start(executable, action == "live")

    if child is not None:
        try:
            sys.exit(child.wait())
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=STOP_TIMEOUT)
            with locked():
                if PID.exists() and PID.read_text().strip() == str(child.pid):
                    clear_record()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
