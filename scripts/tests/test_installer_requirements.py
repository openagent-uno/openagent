"""The verified wheelhouse, including Core, must select the installed versions."""
import io
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
import zipfile

SCRIPT = Path(__file__).resolve().parents[2] / 'docs/site/public/install.sh'

class InstallerRequirementsTests(unittest.TestCase):
    def test_server_and_cli_use_verified_component_versions(self):
        self._verify_fixture(SCRIPT.read_text())

    def test_product_manifest_can_supply_its_independent_configuration_wheel(self):
        source = SCRIPT.read_text()
        match = re.search(r'releases = (\(.*?\n\))', source, re.S)
        releases = __import__('ast').literal_eval(match.group(1))
        releases = tuple(row for row in releases if row[-1] != 'config')
        replacement = 'releases = (\n' + ''.join('    '+repr(row)+',\n' for row in releases) + ')'
        source = source[:match.start()] + replacement + source[match.end():]
        self._verify_fixture(source)

    def _verify_fixture(self, source):
        code = re.search(r'"\$PYTHON" - "\$WHEELHOUSE"(?: "\$PRODUCT")? <<\x27PY\x27\n(.*?)\nPY', source, re.S).group(1)
        # Build a complete fixture for every configured release. No network/pip.
        releases = __import__('ast').literal_eval(re.search(r'releases = (\(.*?\n\))', code, re.S).group(1))
        releases = (*releases, ('openagent-uno/openagent-core', 'fixture-modules', 'manifest.json', '0'*64, 'modules'))
        for product in ('server', 'cli'):
            with self.subTest(product=product), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory)
                payloads = {}; replaced=[]
                # The server wheel owns the independently pinned connector SDK.
                # Keep this fixture on that public lock contract too.
                sdk_name = 'openagent_connectors-0.1.9-py3-none-any.whl'
                sdk = io.BytesIO()
                with zipfile.ZipFile(sdk, 'w') as archive:
                    archive.writestr('openagent_connectors-0.1.9.dist-info/METADATA',
                                     'Name: openagent-connectors\nVersion: 0.1.9\n')
                sdk_bytes = sdk.getvalue()
                sdk_receipt = {'sha256': hashlib.sha256(sdk_bytes).hexdigest(), 'bytes': len(sdk_bytes)}
                sdk_manifest = json.dumps({'version': '0.1.9', 'source_commit': 'a'*40,
                    'dirty_snapshot': False, 'files': {sdk_name: sdk_receipt}}).encode()
                sdk_base = 'https://github.com/openagent-uno/openagent-tools/releases/download/connector-fixture/'
                payloads[sdk_base + sdk_name] = sdk_bytes
                payloads[sdk_base + 'manifest.json'] = sdk_manifest
                payloads['https://api.github.com/repos/openagent-uno/openagent-tools/releases/tags/connector-fixture'] = json.dumps({'assets': [
                    {'name': sdk_name, 'browser_download_url': sdk_base + sdk_name},
                    {'name': 'manifest.json', 'browser_download_url': sdk_base + 'manifest.json'},
                ]}).encode()
                sdk_lock = {'version': '0.1.9', 'source_repository': 'openagent-uno/openagent-tools',
                    'source_ref': 'connector-fixture', 'source_commit': 'a'*40,
                    'manifest_sha256': hashlib.sha256(sdk_manifest).hexdigest(),
                    'assets': {sdk_name: sdk_receipt}}
                for index, (repo, tag, manifest_name, _, selection) in enumerate(releases):
                    if selection == 'installation-files':
                        names = []
                    elif selection.startswith('only:'):
                        prefixes = selection[5:].split(',')
                        names = [(prefix.replace('_', '-'), '1.0.0b10' if prefix == 'openagent_device_tools'
                                  else '6.1.0b8' if prefix in {'openagent_core','openagent_gateway','openagent_sdk','openagent_storage_sqlite'}
                                  else '1.0.0b3' if prefix == 'openagent_capability_host' else '1.1.0b3') for prefix in prefixes]
                    elif selection in ('kernel', 'modules') and tag != 'fixture-modules':
                        # One immutable release may supply both selections;
                        # its manifest/asset bytes must not change per consumer.
                        names = [('openagent-core','6.1.0b8'), ('openagent-modules','1.1.0b3')]
                    elif selection == 'modules':
                        names = [('openagent-core','6.1.0b7'), ('openagent-modules','1.1.0b3')]
                    elif selection == 'capability-host':
                        names = [('openagent-core','6.1.0b7'), ('openagent-capability-host','1.0.0b3')]
                    elif selection == 'tools-base':
                        names = [('openagent-device-tools','1.0.0b8'), ('openagent-tool-protocol','1.0.0b2')]
                    elif selection == 'config':
                        names = [('openagent-framework','7.2.0b1'), ('openagent-product-config','1.1.0b20')]
                    elif tag.startswith('device-tools-'):
                        names = [('openagent-device-tools','1.0.0b10')]
                    elif repo == 'openagent-uno/openagent' and re.fullmatch(r'v\d+\.\d+\.\d+(?:-beta\.\d+)?', tag):
                        names = [('openagent-framework','7.2.0b9'),('openagent-cli','7.2.0b9')]
                        if not any(row[-1] == 'config' for row in releases):
                            names.append(('openagent-product-config','1.1.0b20'))
                    elif repo.endswith('openagent-core'):
                        names = [('openagent-core','6.1.0b8')]
                    else:
                        names = [('fixture-'+str(index),'1.0.0')]
                    rows=[];assets=[]
                    for name, version in names:
                        filename=name.replace('-','_')+'-'+version+'-py3-none-any.whl'
                        buf=io.BytesIO()
                        metadata = zipfile.ZipInfo(name.replace('-','_')+'-'+version+'.dist-info/METADATA', date_time=(1980,1,1,0,0,0))
                        with zipfile.ZipFile(buf,'w') as archive:
                            archive.writestr(metadata,'Name: '+name+'\nVersion: '+version+'\n'+('Requires-Dist: openagent-modules==1.1.0b3\n' if name == 'openagent-framework' else ''))
                            if name == 'openagent-framework':
                                archive.writestr('openagent_server/connectors.lock.json', json.dumps(sdk_lock))
                        data=buf.getvalue();url='https://github.com/'+repo+'/releases/download/'+tag+'/'+filename
                        payloads[url]=data;rows.append({'file':filename,'sha256':hashlib.sha256(data).hexdigest()});assets.append({'name':filename,'browser_download_url':url})
                    contents = {'artifacts' if manifest_name == 'upstream-ownership-manifest.json' else 'wheels': rows}
                    if selection == 'installation-files':
                        helpers = contents['installation_files'] = {}
                        for helper in ('acquire-host-tools.py', 'host-tools.lock.json'):
                            payload = b'# fixture' if helper.endswith('.py') else b'{}'
                            url = f'https://github.com/{repo}/releases/download/{tag}/{helper}'
                            payloads[url] = payload
                            assets.append({'name': helper, 'browser_download_url': url})
                            helpers[helper] = {'sha256': hashlib.sha256(payload).hexdigest()}
                    manifest = json.dumps(contents).encode()
                    replaced.append((repo, tag, manifest_name, hashlib.sha256(manifest).hexdigest(), selection))
                    url='https://github.com/'+repo+'/releases/download/'+tag+'/'+manifest_name;payloads[url]=manifest;assets.append({'name':manifest_name,'browser_download_url':url})
                    payloads['https://api.github.com/repos/'+repo+'/releases/tags/'+tag]=json.dumps({'assets':assets}).encode()
                fixture_code=re.sub(r'releases = \(.*?\n\)', 'releases = '+repr(tuple(replaced)), code, count=1, flags=re.S)
                def fetch(request, **kwargs):return io.BytesIO(payloads[request.full_url])
                with patch('sys.argv',['installer',str(destination),product]),patch('urllib.request.urlopen',fetch):
                    exec(compile(fixture_code,'installer-fixture','exec'),{'__name__':'__main__'})
                self.assertFalse((destination/'openagent_device_tools-1.0.0b8-py3-none-any.whl').exists())
                self.assertTrue((destination/'openagent_device_tools-1.0.0b10-py3-none-any.whl').exists())
                if any(row[-1] == 'installation-files' for row in releases):
                    self.assertEqual((destination/'acquire-host-tools.py').read_bytes(), b'# fixture')
                    self.assertEqual((destination/'host-tools.lock.json').read_bytes(), b'{}')
                self.assertEqual((destination/sdk_name).read_bytes(), sdk_bytes)
                expected=['openagent-framework[discord,slack,whatsapp]==7.2.0b9','openagent-core[engine,providers,subscriptions]==6.1.0b8'] if product=='server' else ['openagent-cli==7.2.0b9']
                self.assertEqual((destination/'install-requirements.txt').read_text().splitlines(),expected)
                constraints = (destination/'first-party-constraints.txt').read_text().splitlines()
                self.assertEqual(sum(line.startswith('openagent-product-config @ ') for line in constraints), 1)
        self.assertNotRegex(source,r'DIST="openagent-(?:framework|cli).*==')
        self.assertNotIn("--pre --constraint", source)
        self.assertIn('--requirement "$WHEELHOUSE/install-requirements.txt"',source)

if __name__ == '__main__':unittest.main()
