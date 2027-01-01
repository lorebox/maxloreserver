import tempfile
import json
from unittest.mock import patch
from pathlib import Path
import unittest
import release as r


class Release(unittest.TestCase):
    def test_gates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tag = 'v0.16.1-maxloreserver.1'
            for platform in r.TARGETS:
                dest = root/platform
                dest.mkdir()
                name = f'maxloreserver-v0.16.1.1-{platform}' + ('.zip' if platform.startswith('win') else '.tar.gz')
                path = dest/name
                path.write_bytes(b'tested')
                r.record(dest, platform, 'sha', dict.fromkeys(r.CHECKS, 'passed'), path,
                         dict(actual='v0.16.1',selected='v0.16.1',requested='v0.16.1',sha256='a'*64))
            data = r.collect(root, 'sha', tag)
            self.assertEqual(data['status'],'passed')
            self.assertEqual(r.collect(root,'sha','v0.16.1-maxloreserver.2')['status'],'failed')
            self.assertEqual(r.collect(root,'other',tag)['status'],'failed')
            path.write_bytes(b'altered')
            self.assertEqual(r.collect(root,'sha',tag)['status'],'failed')
            (dest/'result.json').unlink()
            self.assertEqual(r.collect(root,'sha',tag)['status'],'failed')

    def test_published_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root/'linux-amd64'
            folder.mkdir()
            archive = folder/'sample.tar.gz'
            archive.write_bytes(b'tested')
            tag = 'v0.16.1-maxloreserver.1'
            url = 'https://github.com/org/app/releases/download/'+tag+'/'
            report = dict(status='passed', tag=tag, assets=[dict(target=folder.name,
                          name=archive.name,sha256=r.digest(archive))])
            endpoint = 'https://api.github.com/repos/org/app/releases/1'
            def command(*args):
                if args[0]=='release':
                    return json.dumps(dict(tagName=tag,apiUrl=endpoint,isDraft=False,
                                      isPrerelease=False,assets=[{'name':archive.name},{'name':'SHA256SUMS'}]))
                self.assertEqual(args,('api',endpoint))
                assets = [dict(name=p.name,digest='sha256:'+r.digest(p),browser_download_url=url+p.name)
                          for p in (archive,root/'SHA256SUMS')]
                return json.dumps(dict(draft=False,prerelease=False,html_url='release',assets=assets))
            def download(link,dest):
                dest.write_bytes((archive if link.endswith('.gz') else root/'SHA256SUMS').read_bytes())
            with patch.dict(r.os.environ,GITHUB_REPOSITORY='org/app'), patch.object(r,'gh',command), patch('urllib.request.urlretrieve',download):
                r.publish(root,report)
                self.assertEqual(report['assets'][0]['url'],url+archive.name)

    def test_untagged_results_never_write_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp)
            for status in ('passed', 'failed'):
                with self.subTest(status=status), self.assertRaises(ValueError):
                    r.report_to(dest, dict(tag=None, status=status, commit='sha', runUrl='run', assets=[]))
            self.assertEqual(list(dest.iterdir()), [])

    def test_latest(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp)
            stable = dict(version='v0.16.1.10',tag='v0.16.1-maxloreserver.10',status='passed',
                          commit='sha',runUrl='run',releaseUrl='url',assets=[])
            r.report_to(dest,stable)
            saved = (dest/'latest.json').read_bytes()
            r.report_to(dest,dict(stable,status='failed'))
            self.assertTrue((dest/'runs'/(stable['tag']+'.json')).is_file())
            self.assertEqual(saved,(dest/'latest.json').read_bytes())
            r.report_to(dest,dict(stable,version='v0.16.1.9',tag='v0.16.1-maxloreserver.9'))
            self.assertEqual(saved,(dest/'latest.json').read_bytes())
            with self.assertRaises(ValueError):
                r.report_to(dest,dict(stable,commit='other'))

    def test_order(self):
        self.assertGreater(r.version('v0.16.1-maxloreserver.10'),r.version('v0.16.1-maxloreserver.2'))
        with self.assertRaises(ValueError):
            r.version('private')


if __name__ == '__main__':
    unittest.main()
