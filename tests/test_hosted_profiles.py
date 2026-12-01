"""Tests for operator-pinned hosted profiles and offline source staging."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest


def _config(**overrides):
    return {
        'github_repository_id': '12345678901234567890',
        'commit_sha': 'a' * 40,
        'bundle_sha256': 'b' * 64,
        'engine': 'terraform',
        'target_dir': '.',
        'test_directory': 'tests',
        'operators': ['MUT-RES-002'],
        'limits': {
            'budget_seconds': 14400, 'max_mutants': 256,
            'timeout_seconds': 300, 'init_timeout_seconds': 1,
        },
        **overrides,
    }


def test_parse_profile_preserves_the_exact_nested_schema():
    from tfmutate.hosted_profiles import RepoProfile, parse_profile

    config = _config(engine='tofu', target_dir='infra/root', test_directory='.')
    profile = parse_profile('repo-infra-v1', config)
    assert isinstance(profile, RepoProfile)
    assert profile.preset == 'repo-infra-v1'
    assert profile.github_repository_id == '12345678901234567890'
    assert profile.commit_sha == 'a' * 40
    assert profile.bundle_sha256 == 'b' * 64
    assert profile.engine == 'tofu'
    assert profile.target_dir == 'infra/root'
    assert profile.test_directory == '.'
    assert profile.operators == ('MUT-RES-002',)
    assert profile.budget_seconds == 14400
    assert profile.max_mutants == 256
    assert profile.timeout_seconds == 300
    assert profile.init_timeout_seconds == 1
    assert profile.to_config() == config
    profile.to_config()['operators'].clear()
    assert profile.to_config() == config
    with pytest.raises(FrozenInstanceError):
        setattr(profile, 'engine', 'terraform')


@pytest.mark.parametrize('preset', ['baseline', 'repo-', 'repo-UPPER', 'repo-x\n', 'repo-' + 'x' * 45])
def test_parse_rejects_invalid_preset_ids(preset):
    from tfmutate.hosted_profiles import parse_profile

    with pytest.raises(ValueError):
        parse_profile(preset, _config())


@pytest.mark.parametrize(('field', 'invalid'), [
    ('github_repository_id', 12345), ('github_repository_id', '01'), ('github_repository_id', '0'),
    ('github_repository_id', '１２３'), ('github_repository_id', '1' * 21),
    ('commit_sha', 'A' * 40), ('commit_sha', 'a' * 39), ('commit_sha', 'HEAD'),
    ('bundle_sha256', 'B' * 64), ('bundle_sha256', 'b' * 63),
    ('engine', 'terraform test'), ('engine', []),
    ('target_dir', '/infra'), ('target_dir', './infra'), ('target_dir', 'a/../b'),
    ('target_dir', 'a//b'), ('target_dir', 'a/'), ('target_dir', 'a/.GIT'),
    ('test_directory', '../tests'), ('test_directory', 'a\\b'), ('test_directory', ''),
    ('test_directory', 'a\x00b'), ('test_directory', 'private\nvalue'),
    ('operators', []), ('operators', ['MUT-RES-002', 'MUT-RES-002']),
    ('operators', ['MUT-NOT-REAL']), ('operators', [['MUT-RES-002']]),
    ('operators', ('MUT-RES-002',)),
    ('host_path', '/private/unpublished-value'),
])
def test_parse_rejects_unsafe_or_unknown_profile_fields(field, invalid):
    from tfmutate.hosted_profiles import parse_profile

    with pytest.raises(ValueError) as raised:
        parse_profile('repo-infra', _config(**{field: invalid}))
    assert 'private' not in str(raised.value)


@pytest.mark.parametrize(('field', 'invalid'), [
    ('budget_seconds', True), ('budget_seconds', 0), ('budget_seconds', 14401),
    ('max_mutants', 257), ('max_mutants', 1.0), ('timeout_seconds', '20'),
    ('timeout_seconds', 301), ('init_timeout_seconds', 301), ('init_attempts', 1),
])
def test_parse_rejects_invalid_limits(field, invalid):
    from tfmutate.hosted_profiles import parse_profile

    config = _config()
    config['limits'][field] = invalid
    with pytest.raises(ValueError):
        parse_profile('repo-infra', config)


@pytest.mark.parametrize('field', list(_config()))
def test_parse_requires_every_field(field):
    from tfmutate.hosted_profiles import parse_profile

    config = _config()
    del config[field]
    with pytest.raises(ValueError):
        parse_profile('repo-infra', config)


def test_parse_requires_each_limit():
    from tfmutate.hosted_profiles import parse_profile

    with pytest.raises(ValueError):
        parse_profile('repo-infra', _config(limits={'budget_seconds': 1, 'max_mutants': 1}))


def _manifest(**overrides):
    return {'version': 1, 'team_id': 'team-example', 'profiles': {'repo-infra': _config()}, **overrides}


@pytest.fixture
def mounts(tmp_path):
    # Apple's /var and /tmp are symlink aliases for their canonical private paths.
    base = tmp_path.resolve()
    profile_file, bundle_dir = base / 'profiles.json', base / 'bundles'
    bundle_dir.mkdir()
    profile_file.write_text(json.dumps(_manifest()), encoding='utf-8')
    # Load checks mount entries; the offline Git fixture below exercises content validation.
    (bundle_dir / ('b' * 64 + '.bundle')).write_bytes(b'not used by the loader')
    return profile_file, bundle_dir


def test_load_profiles_binds_the_team_and_matches_the_profile(mounts):
    from tfmutate.hosted_profiles import load_profiles

    profiles = load_profiles(*mounts, 'team-example')
    assert list(profiles) == ['repo-infra']
    assert profiles['repo-infra'].to_config() == _config()


@pytest.mark.parametrize('team', ['other-team', 'Team-example', 'team-example\n', '', 'a' * 65])
def test_load_profiles_rejects_wrong_or_invalid_team(mounts, team):
    from tfmutate.hosted_profiles import load_profiles

    with pytest.raises(ValueError) as raised:
        load_profiles(*mounts, team)
    assert 'team-example' not in str(raised.value)


@pytest.mark.parametrize('document', [
    _manifest(version=True), _manifest(version=2), _manifest(extra='private-operator-value'),
    _manifest(profiles={}), _manifest(profiles=[]), [],
    _manifest(profiles={f'repo-{i}': _config() for i in range(33)}),
])
def test_load_rejects_invalid_manifest_shape(mounts, document):
    from tfmutate.hosted_profiles import load_profiles

    mounts[0].write_text(json.dumps(document), encoding='utf-8')
    with pytest.raises(ValueError) as raised:
        load_profiles(*mounts, 'team-example')
    assert 'private-operator-value' not in str(raised.value)


@pytest.mark.parametrize(('old', 'new'), [
    ('"version": 1', '"version": 1, "version": 1'),
    ('"repo-infra": {', '"repo-infra": {}, "repo-infra": {'),
    ('"engine": ', '"engine": "tofu", "engine": '),
    ('"budget_seconds": ', '"budget_seconds": 1, "budget_seconds": '),
])
def test_load_rejects_duplicates_at_every_json_level(mounts, old, new):
    from tfmutate.hosted_profiles import load_profiles

    mounts[0].write_text(json.dumps(_manifest()).replace(old, new), encoding='utf-8')
    with pytest.raises(ValueError):
        load_profiles(*mounts, 'team-example')


@pytest.mark.parametrize('data', [b'\xff', b'[{', b'[' * 1500 + b']' * 1500, b' ' * (256 * 1024)])
def test_load_rejects_unreadable_or_oversized_manifest(mounts, data):
    from tfmutate.hosted_profiles import load_profiles

    mounts[0].write_bytes(data)
    with pytest.raises(ValueError):
        load_profiles(*mounts, 'team-example')


@pytest.mark.parametrize('entry', ['profile', 'bundle', 'bundle_dir', 'parent'])
def test_load_will_not_follow_symlinked_mount_entries(mounts, entry):
    from tfmutate.hosted_profiles import load_profiles

    profile_file, bundle_dir = mounts
    bundle = bundle_dir / ('b' * 64 + '.bundle')
    if entry == 'parent':
        alias = profile_file.parent / 'mount-alias'
        alias.symlink_to(profile_file.parent, target_is_directory=True)
        profile_file = alias / profile_file.name
    else:
        path = {'profile': profile_file, 'bundle': bundle, 'bundle_dir': bundle_dir}[entry]
        underlying = path.with_name(path.name + '.original')
        path.rename(underlying)
        path.symlink_to(underlying, target_is_directory=(entry == 'bundle_dir'))
    with pytest.raises((ValueError, OSError)) as raised:
        load_profiles(profile_file, bundle_dir, 'team-example')
    assert str(profile_file.parent) not in str(raised.value)


@pytest.mark.parametrize('entry', ['profile', 'bundle'])
def test_load_rejects_named_pipes_without_reading_them(mounts, entry):
    from tfmutate.hosted_profiles import load_profiles

    profile_file, bundle_dir = mounts
    path = profile_file if entry == 'profile' else bundle_dir / ('b' * 64 + '.bundle')
    path.unlink()
    os.mkfifo(path)
    with pytest.raises((ValueError, OSError)):
        load_profiles(*mounts, 'team-example')


def test_load_rejects_missing_bundle(mounts):
    from tfmutate.hosted_profiles import load_profiles

    (mounts[1] / ('b' * 64 + '.bundle')).unlink()
    with pytest.raises((ValueError, OSError)):
        load_profiles(*mounts, 'team-example')


@pytest.mark.parametrize('which', [0, 1])
def test_load_rejects_relative_mounts(mounts, which):
    from tfmutate.hosted_profiles import load_profiles

    paths = list(mounts)
    paths[which] = Path(paths[which].name)
    with pytest.raises(ValueError):
        load_profiles(*paths, 'team-example')


_GIT_PATH = '/usr/bin:/bin'
_NATIVE_GIT = (['/usr/bin/arch', '-arm64', '/usr/bin/git']
               if sys.platform == 'darwin' and platform.machine() == 'arm64' else ['git'])
_MAIN = 'resource "terraform_data" "sample" { count = 2 }\n'
_PLAN = 'run "safe" { command = plan }\n'


def _git(repo, *args):
    return subprocess.run(
        _NATIVE_GIT + ['-c', 'core.hooksPath=/dev/null', '-c', 'core.protectHFS=true',
                       '-c', 'user.name=Oasis Fixture', '-c', 'user.email=fixture@example.invalid', *args],
        cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
        env={'PATH': _GIT_PATH, 'HOME': str(repo), 'LC_ALL': 'C', 'GIT_ALLOW_PROTOCOL': '',
             'GIT_ATTR_NOSYSTEM': '1', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
             'GIT_TERMINAL_PROMPT': '0'},
    ).stdout.strip()


@pytest.fixture
def source(tmp_path):
    base = tmp_path.resolve()
    origin, bundle_dir, workspace = (base / part for part in ('origin', 'bundles', 'execution'))
    for directory in (origin, bundle_dir, workspace):
        directory.mkdir(mode=0o700)
    _git(origin, 'init', '--quiet', '--template=', '--initial-branch=fixture', '--object-format=sha1')
    (origin / 'infra').mkdir()
    (origin / 'infra/main.tf').write_text(_MAIN, encoding='utf-8')
    (origin / 'infra/fixture.tftest.hcl').write_text(_PLAN, encoding='utf-8')
    _git(origin, 'add', '--', '.')
    _git(origin, 'commit', '--quiet', '-m', 'Reviewed provider-free fixture')
    commit = _git(origin, 'rev-parse', 'HEAD').decode('ascii')
    return origin, bundle_dir, workspace, commit


def _publish(bundle_dir, data):
    digest = hashlib.sha256(data).hexdigest()
    (bundle_dir / f'{digest}.bundle').write_bytes(data)
    return digest


def _bundle(origin, bundle_dir, *, revision='HEAD', version=2):
    path = bundle_dir / 'operator.bundle'
    _git(origin, 'bundle', 'create', f'--version={version}', str(path), revision)
    result = _publish(bundle_dir, path.read_bytes())
    path.unlink()
    return result


def _stage(source, digest=None, env=None, **config):
    from tfmutate.hosted_profiles import parse_profile, stage_profile

    origin, bundle_dir, workspace, commit = source
    kwargs = {'target_dir': 'infra', 'commit_sha': commit, 'bundle_sha256': digest or _bundle(origin, bundle_dir)}
    profile = parse_profile('repo-fixture', _config(**(kwargs | config)))
    return stage_profile(profile, bundle_dir, workspace, {'PATH': _GIT_PATH} if env is None else env)


@pytest.mark.parametrize('version', [2, 3])
def test_stage_checks_out_the_pinned_commit_not_the_bundle_tip(source, version):
    origin, bundle_dir, workspace, commit = source
    (origin / 'infra/main.tf').write_text(_MAIN.replace('2', '3'), encoding='utf-8')
    _git(origin, 'commit', '--quiet', '-am', 'A later local revision')
    digest = _bundle(origin, bundle_dir, version=version)
    bundle = bundle_dir / f'{digest}.bundle'
    original = bundle.read_bytes()

    target = _stage(source, digest)

    assert target == workspace / 'source/infra'
    assert (target / 'main.tf').read_bytes() == _MAIN.encode()
    assert _git(target, 'rev-parse', 'HEAD') == commit.encode()
    assert _git(target, 'status', '--porcelain') == b''
    assert _git(target, 'remote') == b''
    assert _git(target, 'for-each-ref') == b''
    assert not (workspace / 'source/.git/hooks').exists()
    assert [path.name for path in workspace.iterdir()] == ['source']
    assert bundle.read_bytes() == original


def test_stage_ignores_git_location_and_config_in_environment(source, monkeypatch):
    origin, _, workspace, commit = source
    monkeypatch.setenv('GIT_CONFIG_PARAMETERS', 'invalid-synthetic-host-config')
    monkeypatch.setenv('GIT_DIR', str(origin / '.git'))
    target = _stage(source, env={
        'PATH': _GIT_PATH, 'GIT_DIR': str(origin / '.git'), 'GIT_WORK_TREE': str(origin),
        'GIT_CONFIG_PARAMETERS': 'invalid-supplied-config', 'HOME': str(origin),
        'GIT_TEMPLATE_DIR': str(origin),
    })

    assert _git(target, 'rev-parse', '--show-toplevel').decode() == str(workspace / 'source')
    assert _git(target, 'rev-parse', 'HEAD').decode() == commit
    assert (_git(origin, 'status', '--porcelain'), _git(origin, 'rev-parse', 'HEAD').decode()) == (b'', commit)


@pytest.mark.parametrize('issue', ['missing', 'bad-digest', 'wrong-commit', 'missing-target', 'truncated', 'trailing', 'incremental'])
def test_stage_rejects_invalid_pinned_bundles(source, issue):
    origin, bundle_dir, workspace, commit = source
    digest = _bundle(origin, bundle_dir)
    bundle = bundle_dir / f'{digest}.bundle'
    config = {}
    if issue == 'missing':
        bundle.unlink()
    elif issue == 'bad-digest':
        bundle.write_bytes(bundle.read_bytes() + b'changed after manifest was approved')
    elif issue == 'wrong-commit':
        config['commit_sha'] = 'f' * 40
    elif issue == 'missing-target':
        config['target_dir'] = 'infra/missing'
    elif issue == 'truncated':
        digest = _publish(bundle_dir, bundle.read_bytes()[:-8])
    elif issue == 'trailing':
        digest = _publish(bundle_dir, bundle.read_bytes() + b'trailing data')
    else:
        (origin / 'infra/main.tf').write_text(_MAIN.replace('2', '3'), encoding='utf-8')
        _git(origin, 'commit', '--quiet', '-am', 'An incremental local bundle')
        digest = _bundle(origin, bundle_dir, revision=f'{commit}..HEAD')
        config['commit_sha'] = _git(origin, 'rev-parse', 'HEAD').decode()

    with pytest.raises((ValueError, OSError)) as raised:
        _stage(source, digest, **config)
    assert str(origin) not in str(raised.value)
    assert str(bundle_dir) not in str(raised.value)
    assert not list(workspace.iterdir())


@pytest.mark.parametrize('entry', ['bundle', 'bundle-dir', 'workspace', 'open-workspace'])
def test_stage_checks_mounts_and_private_workspace_again(source, entry):
    origin, bundle_dir, workspace, commit = source
    digest = _bundle(origin, bundle_dir)
    if entry == 'open-workspace':
        workspace.chmod(0o755)
    else:
        bundle = bundle_dir / f'{digest}.bundle'
        path = {'bundle': bundle, 'bundle-dir': bundle_dir, 'workspace': workspace}[entry]
        original = path.with_name(path.name + '.original')
        path.rename(original)
        path.symlink_to(original, target_is_directory=(entry != 'bundle'))

    with pytest.raises((ValueError, OSError)):
        _stage((origin, bundle_dir, workspace, commit), digest)
    assert not (workspace / 'source').exists()


def test_stage_does_not_reuse_or_remove_a_preexisting_source(source):
    _, _, workspace, _ = source
    occupied = workspace / 'source'
    occupied.mkdir()
    sentinel = occupied / 'keep.txt'
    sentinel.write_text('owned by the caller', encoding='utf-8')

    with pytest.raises((ValueError, OSError)):
        _stage(source)
    assert sentinel.read_text(encoding='utf-8') == 'owned by the caller'


@pytest.mark.parametrize('issue', ['symlink', 'submodule', 'attributes', 'cache', 'strange-name', 'exec-file', 'file-size'])
def test_stage_stops_unsafe_committed_trees_before_checkout(source, issue, monkeypatch):
    origin, bundle_dir, workspace, commit = source
    if issue == 'submodule':
        _git(origin, 'update-index', '--add', '--cacheinfo', f'160000,{commit},infra/submodule')
    elif issue == 'symlink':
        (origin / 'infra/link.tf').symlink_to('main.tf')
    else:
        file = origin / {
            'attributes': 'infra/.gitattributes', 'cache': 'infra/.terraform/cache',
            'strange-name': 'infra/space in name', 'exec-file': 'infra/executable.txt',
            'file-size': 'infra/oversized.txt',
        }[issue]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b'x' * (1024 * 1024 + 1) if issue == 'file-size' else b'local fixture')
        if issue == 'exec-file':
            file.chmod(0o755)
    if issue != 'submodule':
        _git(origin, 'add', '--', '.')
    _git(origin, 'commit', '--quiet', '-m', 'Out-of-policy local tree fixture')
    digest = _bundle(origin, bundle_dir)
    pinned = _git(origin, 'rev-parse', 'HEAD').decode()

    invocations = []
    popen = subprocess.Popen

    def observe(argv, *args, **kwargs):
        invocations.append(argv)
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', observe)
    with pytest.raises(ValueError):
        _stage((origin, bundle_dir, workspace, pinned), digest)
    assert invocations and all('checkout' not in argv for argv in invocations)
    assert not list(workspace.iterdir())


def _reviewed_revision(source, files):
    origin, bundle_dir, workspace, _ = source
    for name, text in files.items():
        path = origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    _git(origin, 'add', '--', '.')
    _git(origin, 'commit', '--quiet', '-m', 'Local policy fixture')
    return origin, bundle_dir, workspace, _git(origin, 'rev-parse', 'HEAD').decode()


def test_stage_allows_in_repo_module_dependencies_for_explicit_plans(source):
    source = _reviewed_revision(source, {
        'infra/main.tf': '''# backend "remote" { ... } is just a comment
terraform { required_version = ">= 1.7" }
module "local_child" { source = "../modules/child" }
output "child_count" { value = module.local_child.total }
''',
        'modules/child/main.tf': _MAIN + 'output "total" { value = length(terraform_data.sample) }\n',
        'infra/fixture.tftest.hcl': '''run "fixture_plan" {
  command = plan
  assert {
    condition     = output.child_count == 2
    error_message = "expected two, not a remote module or provisioner"
  }
}
''',
    })
    target = _stage(source)
    assert target == source[2] / 'source' / 'infra'
    assert (target.parent / 'modules/child/main.tf').is_file()


@pytest.mark.parametrize(('name', 'text'), [
    pytest.param('extra.tf', 'terraform { backend "local" {} }\n', id='backend'),
    pytest.param('extra.tf', 'terraform { cloud { organization = "ignored" } }\n', id='cloud'),
    pytest.param('extra.tf', 'terraform {\n required_providers {\n example = { source = "test/example" }\n }\n}\n', id='registry-provider'),
    pytest.param('extra.tf', 'provider "example" {}\n', id='explicit-provider'),
    pytest.param('extra.tf', 'resource "example_widget" "demo" {}\n', id='implicit-provider'),
    pytest.param('extra.tf', 'data "external" "demo" {}\n', id='external-data'),
    pytest.param('extra.tf', 'data "terraform_remote_state" "demo" {}\n', id='remote-state'),
    pytest.param('extra.tf', 'module "demo" { source = "example/test/demo" }\n', id='registry-module'),
    pytest.param('extra.tf', 'module "demo" { source = "./../../outside" }\n', id='escaping-module'),
    pytest.param('extra.tf', 'module "demo" { source = "./missing" }\n', id='missing-module'),
    pytest.param('extra.tf', 'module "demo" { source = var.source_path }\n', id='nonliteral-module'),
    pytest.param('extra.tf', 'module "demo" { source = "./../infra" }\n', id='module-cycle'),
    pytest.param('extra.tf', 'resource "terraform_data" "demo" {\n provisioner "local-exec" { command = "true" }\n}\n', id='provisioner'),
    pytest.param('extra.tf', 'locals { note = file("benign.txt") }\n', id='filesystem-function'),
    pytest.param('extra.tf', 'locals { note = "${file("benign.txt")}" }\n', id='function-in-template'),
    pytest.param('extra.tf', 'locals { note = <<HERE\n${file("benign.txt")}\nHERE\n}\n', id='opaque-heredoc'),
    pytest.param('extra.tf', 'locals { note = "$${literal ${file("benign.txt")}}" }\n', id='opaque-escaped-template'),
    pytest.param('extra.tf', 'locals { note = provider::example::probe() }\n', id='qualified-function'),
    pytest.param('extra.tf', 'locals { note = text-not-hcl( }\n', id='invalid-hcl'),
    pytest.param('extra.tf.json', '{}\n', id='json-configuration'),
    pytest.param('override.tofu', 'locals { note = "local" }\n', id='tofu-override'),
    pytest.param('bad.tfvars.json', '{}\n', id='json-variables'),
    pytest.param('terraform.tfvars', 'sample = file("benign.txt")\n', id='autoloaded-variables'),
    pytest.param('tests/extra.tftest.json', '{}\n', id='json-test'),
    pytest.param('extra.tofutest.hcl', _PLAN, id='alternate-test-format'),
    pytest.param('extra.tftest.hcl', 'run "secret" {}\n', id='default-apply'),
    pytest.param('extra.tftest.hcl', 'run "secret" { command = apply }\n', id='explicit-apply'),
    pytest.param('extra.tftest.hcl', 'run "secret" {\n command = apply\n command = plan\n}\n', id='duplicate-command'),
    pytest.param('extra.tftest.hcl', 'run "secret" { command = "plan" }\n', id='not-a-plan-keyword'),
    pytest.param('extra.tftest.hcl', 'mock_provider "example" {}\n', id='mock-provider'),
    pytest.param('extra.tftest.hcl', 'run "demo" {\n command = plan\n module { source = "./." }\n}\n', id='test-alternative'),
])
def test_stage_rejects_unreviewed_configuration_and_test_forms(source, name, text):
    source = _reviewed_revision(source, {'infra/' + name: text})
    with pytest.raises(ValueError) as raised:
        _stage(source, engine='tofu')
    assert name not in str(raised.value)
    assert 'secret' not in str(raised.value)
    assert not list(source[2].iterdir())


def test_stage_checks_hcl_outside_the_selected_target(source):
    source = _reviewed_revision(source, {'another-module/main.tf': 'provider "example" {}\n'})
    with pytest.raises(ValueError):
        _stage(source)
