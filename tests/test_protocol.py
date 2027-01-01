from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = Path("maxloreserver/v1/hook.proto")


def compile_descriptor(schema, descriptor):
    command = ["protoc", "-I", ROOT / "proto", "--descriptor_set_out=" + str(descriptor), schema.as_posix()]
    subprocess.run(command, check=True)
    return descriptor.read_bytes()


class ProtocolTest(unittest.TestCase):
    def test_schema_is_reproducible(self):
        self.assertTrue((ROOT / "proto" / SCHEMA).is_file(), "Missing public v1 protocol")
        with tempfile.TemporaryDirectory() as temp:
            descriptor = Path(temp) / "hook.pb"
            original = compile_descriptor(SCHEMA, descriptor)
            self.assertEqual(original, compile_descriptor(SCHEMA, descriptor))
            windows = PureWindowsPath(SCHEMA)
            self.assertEqual(original, compile_descriptor(windows, descriptor))
            self.assertIn(b"maxloreserver/v1/hook.proto", original)
            for name in [b"maxloreserver.v1", b"HookService", b"Discover", b"Invoke",
                         b"requested_revision", b"final_revision", b"occurred_at_ms"]:
                self.assertIn(name, original)


if __name__ == "__main__":
    unittest.main()
