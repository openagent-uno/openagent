"""Qualify a clean product wheel cohort against its pinned public Core cohort."""
from __future__ import annotations
import argparse
import hashlib
import inspect
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
from urllib.request import urlopen
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
COUPLED_CORE = {'openagent-core', 'openagent-storage-sqlite', 'openagent-gateway', 'openagent-sdk'}


def pinned_external_wheels(config: dict) -> list[tuple[str, str, str]]:
    """Include optional module pins, not only the four coupled Core wheels."""
    dependencies = config['tool']['uv']['constraint-dependencies']
    result, names = [], set()
    for dependency in dependencies:
        if not dependency.startswith('openagent-') or ' @ ' not in dependency:
            continue
        name, url = dependency.split(' @ ', 1)
        location, separator, fragment = url.partition('#sha256=')
        parsed = urlsplit(location)
        if (not separator or not re.fullmatch('[a-f0-9]{64}', fragment)
                or parsed.scheme != 'https' or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or not parsed.path.endswith('.whl') or name in names):
            raise ValueError('Every external package needs one exact HTTPS wheel and SHA256')
        names.add(name)
        result.append((name, location, fragment))
    if not COUPLED_CORE <= names:
        raise ValueError('The coupled public Core cohort is incomplete')
    return result


def _matching_pins(server_pins, cli_pins, names):
    def selected(pins):
        return {name: (url, digest) for name, url, digest in pins if name in names}

    pins = selected(server_pins)
    if pins.keys() != names or pins != selected(cli_pins):
        raise ValueError(f'Server and CLI must use identical wheels and hashes for {sorted(names)}')
    return pins


def _stable_wheel(pins, name, repository, tag_prefix='v'):
    """Verify the repository, release channel and wheel filename together."""
    url = pins[name][0].removesuffix('?download=1')
    tag = Path(urlsplit(url).path).parent.name
    version = tag.removeprefix(tag_prefix)
    filename = f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
    expected = f'https://github.com/openagent-uno/{repository}/releases/download/{tag_prefix}{version}/{filename}'
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version) or url != expected:
        raise ValueError(f'{name} must come from its stable release')
    return version


def verify_stable_core(server_pins, cli_pins) -> None:
    pins = _matching_pins(server_pins, cli_pins, COUPLED_CORE)
    if len({_stable_wheel(pins, name, 'openagent-core') for name in pins}) != 1:
        raise ValueError('The coupled Core wheels must share one stable version')


def verify_stable_host_tools(server_pins, cli_pins) -> None:
    """Check both entry points before the resolver enforces the exact Shell dependency."""
    pins = _matching_pins(server_pins, cli_pins, {
        'openagent-host-tools', 'openagent-capability-host', 'openagent-shell', 'openagent-execution',
    })
    _stable_wheel(pins, 'openagent-host-tools', 'openagent', 'host-tools-python-v')
    for name in ('openagent-shell', 'openagent-execution'):
        _stable_wheel(pins, name, 'openagent-tools')


def verify_installed_host_protocol() -> None:
    """Check the installed remote transport without starting a device session."""
    from openagent_capability_host import CapabilityHost
    from openagent_capability_host.stdio import serve
    from openagent_shell.server import ShellServer

    for component in (CapabilityHost, ShellServer):
        inspect.signature(component.activity).bind(None)
    inspect.signature(serve).bind(None, None, None)
    inspect.signature(CapabilityHost.call).bind(
        None, "filesystem", "read", {}, principal="reader", ceiling="read", control_epoch=1,
    )


def qualify(wheels: Path) -> None:
    manifest = json.loads((wheels/'manifest.json').read_text())
    sha = subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    assert manifest['repository_commit'] == sha and not manifest['dirty_snapshot']
    version = json.loads((ROOT/'packaging/workspace.json').read_text())['product_version']
    expected = {name: version for name in ('openagent-framework', 'openagent-cli', 'openagent-mcp',
        'openagent-identity', 'openagent-dashboards', 'openagent-support-integration', 'openagent-client-transport')}
    config_version = tomllib.loads((ROOT/'packages/product-config/pyproject.toml').read_text())['project']['version']
    expected['openagent-product-config'] = config_version
    assert len(manifest['wheels']) == len(expected)
    assert {row['name']: row['version'] for row in manifest['wheels']} == expected
    for row in manifest['wheels']:
        filename = row['file']
        assert Path(filename).name == filename and filename.endswith('.whl')
        path = wheels/filename
        assert not path.is_symlink() and path.is_file()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == row['sha256']
    config = tomllib.loads((ROOT/'apps/server/pyproject.toml').read_text())
    # The source manifest is pinned by the maintained installer/pyproject cohort.
    # Direct URL wheel hashes are checked before installing any candidate.
    with tempfile.TemporaryDirectory(prefix='core-cohort-') as temporary:
        core = Path(temporary)
        paths = []
        source_pins = pinned_external_wheels(config)
        upstream = manifest.get('upstream')
        if upstream is not None:
            resolved = {row['name']: (row['name'], row['url'], row['sha256']) for row in upstream['wheels']}
            if set(resolved) | set(upstream['compatible_pins']) != {name for name, _, _ in source_pins}:
                raise ValueError('Build resolution does not cover the external wheel closure')
            source_pins = [resolved.get(name, (name, location, digest)) for name, location, digest in source_pins]
        if re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
            cli = tomllib.loads((ROOT/'apps/cli/pyproject.toml').read_text())
            cli_pins = pinned_external_wheels(cli)
            verify_stable_core(source_pins, cli_pins)
            verify_stable_host_tools(source_pins, cli_pins)
        for name, location, digest in source_pins:
            with urlopen(location,timeout=120) as response:
                payload = response.read((64 << 20) + 1)
            assert len(payload) <= 64 << 20 and hashlib.sha256(payload).hexdigest() == digest, name
            target = core/urlsplit(location).path.rsplit('/',1)[-1]
            target.write_bytes(payload)
            paths.append(str(target))
        paths.extend(str(wheels/row['file']) for row in manifest['wheels'])
        # A bootstrap can contain an older artifact with the same version.
        # Qualify the selected bytes, never pip's already-installed shortcut.
        subprocess.run([sys.executable,'-m','pip','install','--force-reinstall','--no-deps',*paths],check=True)
        subprocess.run([sys.executable,'-m','pip','install','--upgrade',*paths],check=True)
    subprocess.run([sys.executable,'-m','pip','check'],check=True)
    import importlib
    import importlib.metadata
    for module in ['openagent_server', 'openagent_cli', 'openagent_mcp', 'openagent_client_transport']:
        assert importlib.import_module(module).__version__ == version, module
    assert importlib.metadata.version('openagent-product-config') == config_version
    verify_installed_host_protocol()
    subprocess.run([sys.executable,'-m','pytest','tests','-q'],cwd=ROOT,check=True)
    # These deterministic product suites use the server's test registry.
    import asyncio
    import importlib
    sys.path.insert(0, str(ROOT/'apps/server'))
    importlib.import_module('scripts.tests.test_custom_views')
    importlib.import_module('scripts.tests.test_operational_api')
    importlib.import_module('scripts.tests.test_artifacts')
    from scripts.tests._framework import TESTS
    async def check_registered_suites():
        for category_name, minimum in [('custom_views', 20), ('operational_api', 25), ('artifacts', 8)]:
            checks = [(name, fn) for category, name, fn in TESTS if category == category_name]
            assert len(checks) >= minimum, category_name
            for name, fn in checks:
                await fn(None)
                print(category_name + ': ' + name, flush=True)
    asyncio.run(check_registered_suites())
    # Installed packages, rather than source PYTHONPATH, own the public imports.
    import openagent_dashboards.repository as repository
    assert str(ROOT) not in str(Path(repository.__file__).resolve())
    manifest['qualification'] = 'remote-installed-product-tests-passed'
    (wheels/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheels',type=Path,required=True)
    qualify(parser.parse_args().wheels.resolve())
