"""Test a private CA without changing the system trust store."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]


def certificates(tmp):
    cert = tmp / "cert.pem"
    key = tmp / "key.pem"
    def openssl(*args):
        result = subprocess.run(["openssl", *args], cwd=tmp, capture_output=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise RuntimeError(f"openssl {args[0]} failed: {result.stdout}{result.stderr}")
    # Do not rely on the host's openssl.cnf for extensions or default key usage.
    (tmp / "fixture.cnf").write_text("""[req]
distinguished_name = dn
[dn]
[ca_ext]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[server_ext]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
""", encoding="ascii")
    openssl("req", "-config", "fixture.cnf", "-sha256", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", "ca.key", "-out", "ca.pem", "-days", "1", "-subj", "/CN=test-ca",
            "-extensions", "ca_ext")
    openssl("req", "-config", "fixture.cnf", "-sha256", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
            "-out", "server.csr", "-subj", "/CN=localhost")
    openssl("x509", "-sha256", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "1", "-extfile", "fixture.cnf",
            "-extensions", "server_ext", "-out", cert)
    openssl("verify", "-x509_strict", "-purpose", "sslserver", "-verify_hostname", "localhost",
            "-CAfile", "ca.pem", cert)
    return cert, key


def test():
    seen = []

    class Receiver(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["content-length"]))
            seen.append((self.path, self.headers.get("authorization"), body))
            fail = self.path == "/error" or self.path == "/post" and sum(p == self.path for p, _, _ in seen) < 3
            self.send_response(503 if fail else 200)
            reply = b'{"decision":"allow","message":"link"}'
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        cert, key = certificates(Path(folder))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        # The h2 probe closes immediately after ALPN. Avoid post-handshake ticket writes.
        ctx.num_tickets = 0
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            env = dict(os.environ, RECEIVER=f"https://localhost:{server.server_port}", SSL_CERT_FILE=str(cert.parent / "ca.pem"))
            env.pop("SSL_CERT_DIR", None)
            with tempfile.TemporaryDirectory(dir=folder) as isolated:
                run_fixture("discovery_requires_http2", env, isolated)
            run_fixture("secure_routes", env, folder)
        finally:
            server.shutdown()
        assert [p for p, _, _ in seen] == ["/pre", "/post", "/response", "/post", "/post", "/error", "/error"]
        assert all(t == "Bearer shared-private" and b"shared-private" not in b for _, t, b in seen)
        assert seen[1] == seen[3] == seen[4]


def run_fixture(name, env, folder):
    result = subprocess.check_output(["cargo", "test", "--locked", "--test", "secure",
        "--no-run", "--message-format=json"], cwd=ROOT, encoding="utf-8")
    binary = next(data["executable"] for data in map(json.loads, result.splitlines())
                  if data.get("executable") and data["target"]["name"] == "secure")
    subprocess.run([binary, "--ignored", name], cwd=folder, env=env, check=True, timeout=30)


if __name__ == "__main__":
    test()
