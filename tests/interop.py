"""Compile the released schema as a Go server and exercise it from Rust."""
import os
import sys
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"protoc": "36.2", "protoc-gen-go": "v1.36.12", "protoc-gen-go-grpc": "1.6.2"}
SCHEMA = "maxloreserver/v1/hook.proto"


def check_interop(work):
    for tool, version in TOOLS.items():
        actual = subprocess.check_output([tool, "--version"], encoding="utf-8").split()[-1]
        if actual != version:
            raise RuntimeError(f"{tool} requires {version}, got {actual}")
    subprocess.run(["make", "protocol"], cwd=ROOT, check=True)
    with tarfile.open(ROOT / "target/maxloreserver-proto.tar.gz") as archive:
        archive.extractall(work, filter="data")
    assert (work / "proto" / SCHEMA).read_bytes() == (ROOT / "proto" / SCHEMA).read_bytes()
    shutil.copytree(ROOT / "tests/interop", work, dirs_exist_ok=True)
    command = ["protoc", "-I", "proto"]
    for plugin in ("go", "go-grpc"):
        command.extend([f"--{plugin}_out=.", f"--{plugin}_opt=paths=source_relative",
                        f"--{plugin}_opt=M{SCHEMA}=example.org/interop/maxloreserver/v1"])
    subprocess.run([*command, SCHEMA], check=True, cwd=work)
    generated = {p: p.read_bytes() for p in work.rglob("*.pb.go")}
    subprocess.run([*command, SCHEMA], check=True, cwd=work)
    assert len(generated) == 2 and all(p.read_bytes() == data for p, data in generated.items())
    binary = work / ("receiver.exe" if os.name == "nt" else "receiver")
    subprocess.run(["go", "build", "-mod=mod", "-o", binary, "."], cwd=work, check=True)
    subprocess.run(["go","test","-mod=mod","."],cwd=work,check=True)
    server = subprocess.Popen([binary], stdout=subprocess.PIPE, encoding="utf-8")
    try:
        address = server.stdout.readline().strip()
        assert address.startswith("http://127.0.0.1:")
        subprocess.run(["cargo", "test", "--locked", "--test", "protocol", "--", "--ignored"],
                       env=dict(os.environ, HOOK_TEST_SERVER=address), cwd=ROOT, check=True)
    finally:
        server.terminate()
        server.wait(timeout=5)


    from secure import certificates, run_fixture
    cert, key = certificates(work)
    empty_ca = work / "empty.pem"
    empty_ca.touch()
    # Plaintext discovery must work even without a native certificate store.
    for host, listen, args, ca in [
        ("127.0.0.1", "127.0.0.1:0", ["--h2c"], empty_ca),
        ("[::1]", "[::1]:0", ["--h2c"], empty_ca),
        ("localhost", "127.0.0.1:0", ["--h2c"], empty_ca),
        ("localhost", "[::1]:0", ["--h2c"], empty_ca),
        ("localhost", "127.0.0.1:0", [cert, key], work / "ca.pem"),
    ]:
        server = subprocess.Popen([binary, *args], stdout=subprocess.PIPE, encoding="utf-8",
                                  cwd=work, env=dict(os.environ, TEST_LISTEN_ADDRESS=listen))
        try:
            address = server.stdout.readline().strip()
            assert address, listen
            if args == ["--h2c"]:
                address = f"http://{host}:{address.rsplit(':', 1)[1]}"
            with tempfile.TemporaryDirectory(dir=work) as directory:
                run_fixture("discovery_transport", dict(os.environ, RECEIVER=address,
                            SSL_CERT_FILE=str(ca)), directory)
        finally:
            server.terminate()
            events = server.communicate(timeout=5)[0].splitlines()
        peers = [line.split()[1] for line in events if line.startswith(("ready ", "invoke "))]
        assert any(line.startswith("ready ") for line in events), events
        assert sum(line.startswith("invoke ") for line in events) == 7, events
        assert len(set(peers)) == 1, peers
    if "--server" in sys.argv:
        from discovery import check_discovery
        check_discovery(binary, work, cert, key)
        from test_push import Push
        (work / "policy").write_text("allow", encoding="utf-8")
        with (work / "events").open("w+") as capture:
            server = subprocess.Popen([binary, cert, key], cwd=work, stdout=capture)
            case = Push()
            try:
                import time
                for _ in range(100):
                    if (work / "events").stat().st_size:
                        break
                    time.sleep(.02)
                address = (work / "events").read_text(encoding="utf-8").splitlines()[0]
                case.setUp()
                case.discovery(address, work, work / "ca.pem")
            finally:
                case.doCleanups()
                server.terminate()
                server.wait(timeout=5)
            events = (work / "events").read_text(encoding="utf-8")
            # The Lore CLI can retry UNAVAILABLE. Only pre may repeat.
            assert events.count("PHASE_PRE") >= 3, events
            assert events.count("PHASE_RESPONSE") == 1, events
            assert events.count("PHASE_POST") == 3, events
            assert events.count("invoke ") == events.count("PHASE_PRE") + 4, events
            assert events.count("finalRevision") == 1, events


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check_interop(Path(directory))
