"""Install one digest-checked official Lore client into a temporary directory."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

TRIPLES = {
    'linux-amd64': 'x86_64-unknown-linux-gnu',
    'linux-arm64': 'aarch64-unknown-linux-gnu',
    'windows-amd64': 'x86_64-pc-windows-msvc',
    'darwin-arm64': 'aarch64-apple-darwin',
}


def version(tag):
    if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise ValueError(tag)
    return tuple(map(int, tag[1:].split('.')))


def select(releases, requested, target):
    stable = {
        r['tag_name']: r['assets']
        for r in releases
        if not r.get('draft')
        and not r.get('prerelease')
        and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', r['tag_name'])
    }
    older = [tag for tag in stable if version(tag) < version(requested)]
    ext = '.zip' if target.startswith('windows') else '.tar.gz'
    for tag in [requested] + sorted(older, key=version, reverse=True)[:1]:
        name = f'lore-{tag}-{TRIPLES[target]}{ext}'
        for asset in stable.get(tag, []):
            if asset['name'] == name:
                return tag, asset
    raise ValueError('No matching Lore client in requested or previous release')


def install(root, directory, target, result, *, token=None):
    requested = tomllib.loads((root / 'Cargo.toml').read_text(encoding="utf-8"))['package']['metadata']['lore']['tag']
    result['requested'] = requested
    releases = []
    page = 1
    while True:
        url = f'https://api.github.com/repos/EpicGames/lore/releases?per_page=100&page={page}'
        request = urllib.request.Request(url)
        if token:
            request.add_unredirected_header('Authorization', f'Bearer {token}')
        with urllib.request.urlopen(request, timeout=30) as response:
            batch = json.load(response)
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    tag, asset = select(releases, requested, target)
    result.update(selected=tag, reason='same version' if tag == requested else 'requested asset unavailable')
    archive = directory / asset['name']
    url = f'https://github.com/EpicGames/lore/releases/download/{tag}/{archive.name}'
    with urllib.request.urlopen(url, timeout=120) as response, archive.open('wb') as out:
        shutil.copyfileobj(response, out)
    with archive.open('rb') as src:
        digest = hashlib.file_digest(src, 'sha256').hexdigest()
    if asset['digest'] != 'sha256:' + digest:
        raise ValueError('Lore checksum mismatch')
    windows = target.startswith('windows')
    binary = directory / ('lore.exe' if windows else 'lore')
    if windows:
        with zipfile.ZipFile(archive) as package:
            (name,) = [n for n in package.namelist() if Path(n).name == binary.name]
            binary.write_bytes(package.read(name))
    else:
        with tarfile.open(archive) as package:
            (item,) = [m for m in package if m.isfile() and Path(m.name).name == 'lore']
            binary.write_bytes(package.extractfile(item).read())
        binary.chmod(0o700)
    actual = subprocess.check_output([binary, '--version'], encoding="utf-8").split()[1].split('+')[0]
    if actual != tag[1:]:
        raise ValueError('Lore version mismatch')
    result.update(actual=tag, sha256=digest)
    os.environ['PATH'] = str(directory) + os.pathsep + os.environ['PATH']
