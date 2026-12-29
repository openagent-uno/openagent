"""Product qualification must adopt the same complete public module cohort."""
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('product_qualification', ROOT/'scripts/qualify_python_product.py')
qualification = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qualification)


def pin(name):
    return name + ' @ https://fixture.invalid/' + name.replace('-', '_') + '-1.0-py3-none-any.whl?download=1#sha256=' + '0'*64


class ProductQualification(unittest.TestCase):
    def config(self, extra=()):
        return {'tool': {'uv': {'constraint-dependencies': [
            *(pin(name) for name in ('openagent-core', 'openagent-storage-sqlite', 'openagent-gateway', 'openagent-sdk')),
            *extra]}}}

    def test_optional_sessions_and_full_profiles_are_not_left_on_the_old_installation(self):
        names = ('openagent-module-sessions', 'openagent-modules', 'openagent-modules-full', 'openagent-tool-protocol')
        selected = qualification.pinned_external_wheels(self.config([pin(name) for name in names]))
        self.assertEqual({name for name, _, _ in selected}, {
            'openagent-core', 'openagent-storage-sqlite', 'openagent-gateway', 'openagent-sdk', *names})

    def test_missing_core_duplicate_and_unhashed_wheels_are_rejected(self):
        for extra in ([pin('openagent-core')], ['openagent-modules @ https://fixture.invalid/modules.whl']):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                qualification.pinned_external_wheels(self.config(extra))
        value = self.config()
        value['tool']['uv']['constraint-dependencies'].pop()
        with self.assertRaises(ValueError):
            qualification.pinned_external_wheels(value)

    def test_plain_http_and_credential_bearing_urls_are_not_release_inputs(self):
        for url in ('http://fixture.invalid/module.whl', 'https://user:credential@fixture.invalid/module.whl'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                qualification.pinned_external_wheels(self.config(['openagent-modules @ '+url+'#sha256='+'0'*64]))

    def test_stable_product_requires_one_stable_core_for_server_and_cli(self):
        def pins(tag='v1.2.0', version='1.2.0'):
            base = f'https://github.com/openagent-uno/openagent-core/releases/download/{tag}'
            return [(name, f"{base}/{name.replace('-', '_')}-{version}-py3-none-any.whl?download=1", '0'*64)
                    for name in sorted(qualification.COUPLED_CORE)]

        stable = pins()
        qualification.verify_stable_core(stable, stable[::-1])
        for invalid in (pins('v1.2.0-beta.3', '1.2.0b3'), pins('v1.2.0-beta.3'),
                        pins(version='1.2.0b3'), stable[:-1], stable[:-1] + pins('v1.2.1', '1.2.1')[-1:]):
            with self.subTest(pins=invalid), self.assertRaises(ValueError):
                qualification.verify_stable_core(invalid, invalid)
        with self.assertRaises(ValueError):
            qualification.verify_stable_core(stable, pins('v1.2.1', '1.2.1'))
        with self.assertRaises(ValueError):
            qualification.verify_stable_core(stable, [(name, url, '1'*64) for name, url, _ in stable])

    def test_mismatched_host_protocol_or_preview_guest_blocks_publication(self):
        def pins(version, shell='1.0.0', execution='1.0.0'):
            root = 'https://github.com/openagent-uno/openagent/releases/download'
            tools = 'https://github.com/openagent-uno/openagent-tools/releases/download'
            url = f'{root}/host-tools-python-v{version}/openagent_host_tools-{version}-py3-none-any.whl'
            return [('openagent-host-tools', url, '0'*64),
                    ('openagent-capability-host', 'https://fixture.invalid/host.whl', '1'*64),
                    ('openagent-shell', f'{tools}/v{shell}/openagent_shell-{shell}-py3-none-any.whl', '2'*64),
                    ('openagent-execution', f'{tools}/v{execution}/openagent_execution-{execution}-py3-none-any.whl', '3'*64)]

        stable = pins('1.0.0')
        qualification.verify_stable_host_tools(stable, stable[::-1])
        for invalid in [stable[:1], pins('1.0.0b1'), pins('1.0.0', shell='1.0.0b5'),
                        pins('1.0.0', execution='1.0.0b5')]:
            with self.assertRaises(ValueError):
                qualification.verify_stable_host_tools(invalid, invalid)
        for i in range(len(stable)):
            other = stable.copy()
            other[i] = (*stable[i][:2], 'f'*64)
            with self.assertRaises(ValueError):
                qualification.verify_stable_host_tools(stable, other)

    def test_stable_checkout_matches_both_entrypoints_with_independently_versioned_modules(self):
        import re
        import tomllib
        server, cli = [tomllib.loads((ROOT/'apps'/app/'pyproject.toml').read_text())
                       for app in ('server', 'cli')]
        if re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', server['project']['version']):
            pins = [qualification.pinned_external_wheels(project) for project in (server, cli)]
            qualification.verify_stable_core(*pins)
            qualification.verify_stable_host_tools(*pins)
            # Ask the resolver to enforce Core's exact optional host requirement.
            requirement, = (d for d in server['project']['dependencies'] if d.startswith('openagent-core['))
            self.assertIn('capabilities', requirement.split('[')[1].split(']')[0].split(','))

    def test_product_config_and_server_follow_the_current_full_module_cohort(self):
        import tomllib
        from urllib.parse import urlsplit
        source = tomllib.loads((ROOT/'apps/server/pyproject.toml').read_text())
        server = source['project']
        config = tomllib.loads((ROOT/'packages/product-config/pyproject.toml').read_text())['project']
        self.assertIn('openagent-product-config=='+config['version'], server['dependencies'])
        pins = {name: url for name, url, _ in qualification.pinned_external_wheels(source)}
        def version(name):
            return Path(urlsplit(pins[name]).path).name.split('-')[1]
        self.assertIn('openagent-modules-full=='+version('openagent-modules-full'), config['dependencies'])
        self.assertIn('openagent-modules=='+version('openagent-modules'), server['dependencies'])
        # A single stale Identity/Support/Transport pin otherwise makes the
        # entire product unsatisfiable despite the server's updated Core pin.
        for component in ('apps/server', 'apps/cli', 'apps/mcp-bridge', 'packages/identity',
                          'packages/dashboards', 'packages/client-transport', 'packages/integrations/support'):
            dependencies = tomllib.loads((ROOT/component/'pyproject.toml').read_text())['project']['dependencies']
            for dependency in dependencies:
                if dependency.startswith(('openagent-core==', 'openagent-core[engine]==', 'openagent-storage-sqlite==')):
                    self.assertEqual(dependency.split('==')[1], version('openagent-core'), component)

    def test_browser_and_channel_wheels_are_public_and_match_all_entrypoints(self):
        import tomllib

        contracts = {}
        for app in ('server', 'cli'):
            root = ROOT / 'apps' / app
            config = tomllib.loads((root / 'pyproject.toml').read_text())
            pins = {name: (url, digest) for name, url, digest in qualification.pinned_external_wheels(config)}
            locked = {package['name']: package for package in tomllib.loads((root / 'uv.lock').read_text())['package']}
            required = ['openagent-device-tools', 'openagent-host-tools', 'openagent-capability-host']
            if app == 'server':
                required.append('openagent-channel-bridges')
            for name in required:
                with self.subTest(app=app, name=name):
                    url, digest = pins[name]
                    self.assertEqual(config['tool']['uv']['sources'][name], {'url': url})
                    self.assertEqual(locked[name]['wheels'], [{'url': url, 'hash': 'sha256:' + digest}])
                    self.assertEqual(contracts.setdefault(name, pins[name]), pins[name])

        # The task runner is installed independently, outside the server lock.
        url, digest = contracts['openagent-device-tools']
        runner = ROOT / 'apps/server/deploy/task-runner'
        for filename in ('browser-session.requirements.txt', 'browser-session.lock.txt'):
            content = (runner / filename).read_text().replace('\\\n', ' ')
            rows = [' '.join(row.split()) for row in content.splitlines() if row.startswith('openagent-device-tools @ ')]
            self.assertEqual(rows, [f'openagent-device-tools @ {url.split("?")[0]} --hash=sha256:{digest}'])
