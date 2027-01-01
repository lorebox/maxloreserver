"""Collect verified native packages and publish a stable manifest."""
from pathlib import Path
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib

TARGETS = ('linux-amd64','linux-arm64','darwin-arm64','windows-amd64')
CHECKS = ('build','test','package','runtime','load','client','push')


def version(tag):
    match = re.fullmatch(r'v(\d+)\.(\d+)\.(\d+)-maxloreserver\.([1-9]\d*)',tag or '')
    if not match:
        raise ValueError(tag)
    return tuple(map(int,match.groups()))


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def save(path, data):
    path.parent.mkdir(exist_ok=True,parents=True)
    path.write_text(json.dumps(data,indent=2)+'\n',encoding='utf-8')


def record(folder, target, sha, checks, archive, evidence=None):
    result = dict(target=target,commit=sha,checks=checks,evidence=evidence or {})
    if archive and archive.is_file():
        result.update(name=archive.name,size=archive.stat().st_size,sha256=digest(archive))
    save(folder/'result.json',result)


def check_client(evidence):
    requested = evidence.get('requested','')
    actual = evidence.get('actual','')
    if (not all(re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+',v) for v in (requested,actual))
            or actual!=evidence.get('selected')
            or not re.fullmatch('[0-9a-f]{64}',evidence.get('sha256',''))
            or (actual!=requested and evidence.get('reason')!='requested asset unavailable')):
        raise ValueError('Missing or invalid client evidence')


def collect(root, sha, tag):
    rows = []
    expected = 'v'+'.'.join(map(str,version(tag)))
    for target in TARGETS:
        directory = root/target
        row = dict(target=target,checks={},status='failed')
        try:
            data = json.loads((directory/'result.json').read_bytes())
            if data['target'] != target or data['commit'] != sha:
                raise ValueError('Unexpected build identity')
            row['checks'] = data['checks']
            row['evidence'] = data['evidence']
            ext = '.zip' if target.startswith('windows') else '.tar.gz'
            name = data['name']
            if (not re.fullmatch(r'maxloreserver-v[0-9a-z.\-]+-'+target+re.escape(ext),name)
                    or name != f'maxloreserver-{expected}-{target}{ext}'):
                raise ValueError('Unexpected archive name')
            path = directory/name
            if (not path.is_file() or path.is_symlink() or not path.stat().st_size
                    or digest(path) != data['sha256'] or path.stat().st_size != data['size']):
                raise ValueError('Archive mismatch')
            if all(data['checks'].get(key)=='passed' for key in CHECKS):
                check_client(row['evidence'])
                system, arch = target.split('-')
                row.update(status='passed',os=system,arch=arch,name=name,
                           sha256=data['sha256'],size=data['size'])
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            print(target,exc,file=sys.stderr)
        if row['status']=='failed':
            row['reason'] = next((k for k,v in row['checks'].items() if v=='failed'),
                                 'Missing or invalid result or package')
        rows.append(row)
    status = 'passed' if all(row['status']=='passed' for row in rows) else 'failed'
    return dict(schemaVersion=1,commit=sha,tag=tag,version=expected,status=status,assets=rows)


def gh(*args):
    return subprocess.check_output(['gh',*args],encoding="utf-8").strip()


def publish(root, report):
    tag = report['tag']
    repo = os.environ['GITHUB_REPOSITORY']
    if report['status'] != 'passed' or not tag:
        raise ValueError('Unverified release')
    # An existing draft may be resumed. Never overwrite an existing asset.
    view = ['release','view',tag,'--json','assets,isDraft,isPrerelease,tagName,url,apiUrl']
    try:
        state = json.loads(gh(*view))
    except subprocess.CalledProcessError:
        gh('release','create',tag,'--verify-tag','--draft','--title',tag,'--generate-notes')
        state = json.loads(gh(*view))
    if state['isPrerelease'] or state['tagName'] != tag:
        raise ValueError('Wrong release')
    paths = [root/a['target']/a['name'] for a in report['assets']]
    sums = root/'SHA256SUMS'
    sums.write_text(''.join(f"{a['sha256']}  {a['name']}\n" for a in report['assets']),encoding='ascii',newline='\n')
    paths.append(sums)
    existing = {a['name'] for a in state['assets']}
    if existing - {p.name for p in paths}:
        raise ValueError('Unexpected assets')
    for path in paths:
        if path.name not in existing:
            if not state['isDraft']:
                raise ValueError('Incomplete published release')
            gh('release','upload',tag,str(path))
    endpoint = state['apiUrl']
    assets = {a['name']:a for a in json.loads(gh('api',endpoint))['assets']}
    for path in paths:
        if assets[path.name].get('digest') != 'sha256:'+digest(path):
            raise ValueError('Uploaded digest mismatch')
    if state['isDraft']:
        gh('release','edit',tag,'--draft=false')
    live = json.loads(gh('api',endpoint))
    if live['draft'] or live['prerelease']:
        raise ValueError('Release unavailable')
    assets = {a['name']:a for a in live['assets']}
    report['releaseUrl'] = live['html_url']
    import tempfile
    import urllib.request
    with tempfile.TemporaryDirectory() as tmp:
        for path in paths:
            url = assets[path.name]['browser_download_url']
            if not url.startswith(f'https://github.com/{repo}/releases/download/{tag}/'):
                raise ValueError(url)
            target = Path(tmp)/path.name
            urllib.request.urlretrieve(url,target)
            if digest(target) != digest(path):
                raise ValueError('Public download mismatch')
            for item in report['assets']:
                if item['name'] == path.name:
                    item['url'] = url


def report_to(folder, report):
    version(report['tag'])
    latest = folder/'latest.json'
    if report['status']=='passed':
        history = folder/'history'/(report['version']+'.json')
        if history.exists():
            prior = json.loads(history.read_bytes())
            if prior['commit'] != report['commit'] or prior['assets'] != report['assets']:
                raise ValueError('Conflicting release history')
            report = prior
        save(history,report)
        if not latest.exists() or version(json.loads(latest.read_bytes())['tag']) < version(report['tag']):
            save(latest,report)
    else:
        save(folder/'runs'/(report['tag']+'.json'),report)
    lines = ['# Platform verification','',f"Source: `{report['commit']}` · [Run]({report['runUrl']})",'',
             '| Target | '+' | '.join(CHECKS)+' |','| --- |'+' --- |'*len(CHECKS)]
    for row in report['assets']:
        lines.append('| '+row['target']+' | '+' | '.join(row['checks'].get(k,'missing') for k in CHECKS)+' |')
    if latest.exists():
        lines.extend(['','[Latest release]('+json.loads(latest.read_bytes())['releaseUrl']+')'])
    (folder/'README.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')


if __name__ == '__main__':
    from datetime import datetime, timezone
    root, dest = map(Path,sys.argv[1:3])
    if os.environ.get('GITHUB_EVENT_NAME') != 'push' or os.environ.get('GITHUB_REF_TYPE') != 'tag':
        sys.exit('Release reports require a tag push')
    tag = os.environ['GITHUB_REF_NAME']
    report = collect(root,os.environ['GITHUB_SHA'],tag)
    report.update(runUrl=f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
                  verifiedAt=datetime.now(timezone.utc).isoformat(),
                  lore=tomllib.loads(Path('Cargo.toml').read_text(encoding="utf-8"))['package']['metadata']['lore']['tag'])
    if os.environ.get('MATRIX_RESULT') != 'success':
        report['status']='failed'
        report['reason']='Matrix failed'
    if report['status']=='passed':
        try:
            publish(root,report)
        except Exception:
            report['status']='failed'
            report['reason']='Publication failed'
            report_to(dest,report)
            raise
    report_to(dest,report)
    sys.exit(report['status']!='passed')
