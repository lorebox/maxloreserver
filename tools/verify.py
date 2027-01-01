"""Validate the exact native archive later uploaded by CI."""

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build
import client
import notices
import release

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import test_lifecycle


class Load(test_lifecycle.Distribution):
    def test_health(self):
        port = tomllib.loads(self.settings)['server']['http']['port']
        self.invoke('start')

        def probe(_):
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/health_check', timeout=5) as response:
                return response.status

        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(probe, range(100))), [200] * 100)
        print(f'100 health checks in {time.monotonic() - start:.3f}s')


def run(*command):
    subprocess.run(command, check=True)


def accept(package, out, target):
    archive = out / package.name
    before = release.digest(package)

    with tempfile.TemporaryDirectory() as tmp:
        shutil.unpack_archive(package, tmp)
        app = Path(tmp) / 'maxloreserver'
        for name in ('LICENSE', 'NOTICE'):
            if (app / name).read_bytes() != (ROOT / name).read_bytes():
                raise ValueError(name)
        if (app / 'THIRD_PARTY_NOTICES.md').read_text(encoding='utf8') != notices.collect(ROOT, ROOT):
            raise ValueError('Incorrect dependency notices')
        binary = app / 'bin' / ('loreserver.exe' if target.startswith('windows') else 'loreserver')
        build.check_binary(binary, target)
        version = subprocess.check_output([binary, '--version'], encoding="utf-8").split()[1]
        if not archive.name.startswith(f'maxloreserver-{version}-{target}.'):
            raise ValueError('Archive version mismatch')
    shutil.copyfile(package, archive)
    if release.digest(archive) != before:
        raise ValueError('Archive changed during copy')
    return archive


def verify(target, sha, out):
    # Do not pass the workflow credential to builds, tests or the downloaded CLI.
    token = os.environ.pop('GITHUB_TOKEN', None)
    out.mkdir()
    checks = dict.fromkeys(release.CHECKS, 'skipped')
    archive = None
    evidence = {}
    stage = 'build'
    try:
        if build.platform_name(platform.system(), platform.machine()) != target:
            raise ValueError('Runner does not match target')
        stage = 'test'
        run(sys.executable, 'tools/test_release.py')
        run(sys.executable, 'tests/test_protocol.py')
        run(sys.executable, 'tests/test_build.py', 'BuildTest.test_utf8_build_output',
            'BuildTest.test_invalid_version_rejected_before_build')
        run(sys.executable, 'tests/test_package.py', 'PackageTest.test_windows_sources',
            'PackageTest.test_archive_stem', 'PackageTest.test_archive_version',
            'PackageTest.test_windows_foreground_exit')
        stage = 'build'
        run('cargo', 'build', '--locked', '--release', '--bin', 'loreserver')
        checks[stage] = 'passed'
        stage = 'test'
        run('cargo', 'test', '--locked')
        run(sys.executable, 'tests/test_build.py')
        run(sys.executable, 'tests/test_package.py')
        checks[stage] = 'passed'
        stage = 'package'
        run(sys.executable, 'tools/build.py', 'package')
        (package,) = (ROOT / 'target').glob(f'maxloreserver-*-{target}.*')
        archive = accept(package, out, target)
        before = release.digest(archive)
        checks[stage] = 'passed'
        test_lifecycle.distribution_archive = lambda: archive
        for stage, case in [('runtime', test_lifecycle.Lifecycle), ('load', Load)]:
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(case)
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            if not result.wasSuccessful() or result.testsRun == len(result.skipped):
                raise ValueError(stage)
            checks[stage] = 'passed'
        stage = 'client'
        with tempfile.TemporaryDirectory() as tmp:
            client.install(ROOT, Path(tmp), target, evidence, token=token)
            checks[stage] = 'passed'
            stage = 'push'
            import test_push

            suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_push.Push)
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            if not result.wasSuccessful() or result.testsRun == len(result.skipped):
                raise ValueError(stage)
            if shutil.which('openssl'):
                run(sys.executable, 'tests/secure.py')
                evidence['secure'] = 'passed'
            else:
                evidence['secure'] = 'skipped: missing OpenSSL'
            import interop

            tools = ['openssl', 'go', *interop.TOOLS]
            missing = [tool for tool in tools if not shutil.which(tool)]
            if missing:
                evidence['interop'] = 'skipped: missing ' + ', '.join(missing)
            elif 'go1.27.4 ' not in subprocess.check_output(['go', 'version'], encoding="utf-8") or any(
                subprocess.check_output([t, '--version'], encoding="utf-8").split()[-1] != v
                for t, v in interop.TOOLS.items()
            ):
                evidence['interop'] = 'skipped: toolchain version mismatch'
            else:
                run(sys.executable, 'tests/interop.py', '--server')
                evidence['interop'] = 'passed including discovery'
            checks[stage] = 'passed'
        if release.digest(archive) != before:
            raise ValueError('Archive changed')
    except Exception:
        checks[stage] = 'failed'
        raise
    finally:
        release.record(out, target, sha, checks, archive, evidence)


if __name__ == '__main__':
    verify(sys.argv[1], sys.argv[2], ROOT / 'verified')
