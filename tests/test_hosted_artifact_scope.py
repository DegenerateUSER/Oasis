import hashlib
import json
from shutil import copyfile

import pytest

from tfmutate.remote_worker import RemoteWorker, WorkerError
from test_hosted_remote_worker import PRESET, _git, _replace_config, _settle, provision as provision


def test_hosted_result_is_verified_when_all_targets_exactly_fill_cap(provision):
    options, config, _, _ = provision(count=1)
    config['profiles'][PRESET]['limits']['max_mutants'] = 1
    _replace_config(options['profile_file'], config)

    worker = RemoteWorker(**options)
    try:
        job_id = worker.start('b' * 32, PRESET)['job_id']
        settled = _settle(worker, job_id)
        assert settled['state'] == 'completed', settled
        assert worker.result(job_id)['summary']['overall']['killed_assert'] == 1
    finally:
        worker.close()


def test_hosted_result_withholds_completion_when_cap_skips_a_module(provision):
    options, config, source, _ = provision(count=1)
    second = source / 'second'
    (second / 'tests').mkdir(parents=True)
    copyfile(source / 'main.tf', second / 'main.tf')
    copyfile(source / 'tests/suite.tftest.hcl', second / 'tests/suite.tftest.hcl')
    _git(source, 'add', '--', 'second')
    _git(source, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
         'commit', '--quiet', '-m', 'Add a second reviewed module')
    bundles = options['bundle_dir']
    bundles.chmod(0o700)
    bundle = bundles / 'second.bundle'
    _git(source, 'bundle', 'create', str(bundle), 'refs/heads/approved')
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    bundle.rename(bundles / (digest + '.bundle')).chmod(0o444)
    bundles.chmod(0o555)
    profile = config['profiles'][PRESET]
    profile.update(bundle_sha256=digest, commit_sha=_git(source, 'rev-parse', 'HEAD'))
    profile['limits']['max_mutants'] = 1
    _replace_config(options['profile_file'], config)

    worker = RemoteWorker(**options)
    try:
        run = worker.start('a' * 32, PRESET)
        settled = _settle(worker, run['job_id'])
        manifest, = options['state_dir'].glob('**/artifacts/results.manifest.json')
        assert [module['status'] for module in json.loads(manifest.read_bytes())['modules']] == [
            'completed', 'limit_reached'
        ]
        assert (settled['state'], settled.get('fault_code')) == ('failed', 'artifact_unverified')
        with pytest.raises(WorkerError, match='artifact_unverified'):
            worker.result(run['job_id'])
    finally:
        worker.close()
