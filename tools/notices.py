"""Collect dependency notices for the native distribution."""
from pathlib import Path
import json
import subprocess


def collect(root, project, target=None):
    host = target or next(line.split()[1] for line in subprocess.check_output(
        ['rustc','-vV'],encoding="utf-8").splitlines() if line.startswith('host:'))
    metadata = json.loads(subprocess.check_output(
        ['cargo','metadata','--manifest-path',str(project/'Cargo.toml'),'--locked','--format-version','1','--filter-platform',host]))
    notices = [(root/'THIRD_PARTY_NOTICES.md').read_text(encoding='utf8')]
    selected = {node['id'] for node in metadata['resolve']['nodes']}
    for item in sorted(metadata['packages'],key=lambda p:(p['name'],p['version'])):
        if not item['source'] or item['id'] not in selected:
            continue
        directory = Path(item['manifest_path']).parent
        name = item['name']
        license_id = item['license']
        if item['source'].startswith('git+https://github.com/EpicGames/lore.git?'):
            license_id = license_id or 'MIT (Lore)'
        if not license_id:
            raise ValueError(name)
        notices.append(f"## {name} {item['version']} — {license_id}")
        if item['source'].startswith('registry+'):
            notices.append(f"https://crates.io/api/v1/crates/{name}/{item['version']}/download")
            texts = [p for p in sorted(directory.iterdir()) if p.is_file()
                     and p.name.upper().startswith(('LICENSE','NOTICE','COPYING','COPYRIGHT'))]
            if not texts and 'Apache-2.0' not in license_id and name not in {
                    'governor','rs-consul','valuable','tonic-prost','tonic-prost-build'}:
                raise ValueError(f'Review missing license for {name}')
            for text in texts:
                notices.append(text.read_text(encoding='utf8'))
    result = '\n\n'.join(notices)
    if any(p['name']=='option-ext' and p['id'] in selected for p in metadata['packages']):
        if 'Mozilla Public License Version 2.0' not in result or 'Exhibit B' not in result:
            raise ValueError('Missing MPL text')
    return result
