"""Exercise the publish sequence with a fake yc client, including rollout guards."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'publish_function', Path(__file__).resolve().parents[1] / '.github/scripts/publish-function.py'
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    Path('dist').mkdir()
    Path('dist/function.zip').write_bytes(b'checked-artifact')
    for name, value in {
        'GITHUB_ACTIONS': 'true',
        'GITHUB_SHA': 'a' * 40,
        'GITHUB_RUN_ID': '20',
        'GITHUB_STEP_SUMMARY': 'summary',
        'DEPLOY_FOLDER': release.FOLDER,
        'DEPLOY_BUCKET': 'private',
        'DEPLOYER_ID': 'deployer',
    }.items():
        monkeypatch.setenv(name, value)

    def configure(target):
        monkeypatch.setenv('TARGET', target)
        fid, entry, gib, timeout, tag = release.TARGETS[target]
        state = {
            'id': 'before',
            'function_id': fid,
            'entrypoint': entry,
            'runtime': 'python314',
            'execution_timeout': timeout,
            'resources': {'memory': str(gib * 1024**3)},
            'concurrency': '1',
            'log_options': {'folder_id': release.FOLDER},
            'status': 'ACTIVE',
            'tags': ['$latest'],
            'environment': release.expected_environment(
                target, {'SHARED_DIALOGS_ALLOWED_OWNER': 'dialogs:' + 'f' * 64}
            ),
        }
        if tag:
            state['tags'].append(tag)
            state['service_account_id'] = release.RUNTIME_SA
        calls = []

        def fake_yc(*args):
            calls.append(args)
            if args[:4] == ('serverless', 'function', 'version', 'get-by-tag'):
                assert args[5] == fid and args[7] in state['tags']
                return dict(state)
            if args[:3] == ('serverless', 'function', 'list-access-bindings'):
                return [
                    {
                        'role_id': 'functions.functionInvoker',
                        'subject': {'id': release.DIALOGS_INVOKER, 'type': 'serviceAccount'},
                    }
                ]
            if args[:3] == ('storage', 's3api', 'put-object'):
                assert f'github-actions/{release.os.environ["TARGET"]}/' in args[args.index('--key') + 1]
                return {}
            assert args[:4] == ('serverless', 'function', 'version', 'create')
            assert args[args.index('--function-id') + 1] == fid
            published_entry = args[args.index('--entrypoint') + 1]
            assert published_entry == release.TARGETS[release.os.environ['TARGET']][1]
            assert ('--service-account-id' in args) == (bool(tag) or release.os.environ['TARGET'] == 'production-ydb')
            assert ('--tags' in args) == bool(tag)
            state['environment'] = dict(item.split('=', 1) for item in args[args.index('--environment') + 1].split(','))
            state['resources'] = {'memory': str(int(args[args.index('--memory') + 1].removesuffix('GB')) * 1024**3)}
            state['entrypoint'] = published_entry
            if '--service-account-id' in args:
                state['service_account_id'] = args[args.index('--service-account-id') + 1]
            state.update(id='after', description=args[args.index('--description') + 1])
            return {}

        monkeypatch.setattr(release, 'yc', fake_yc)
        return calls, state

    return configure


@pytest.mark.parametrize('target', ['testing', 'api-testing', 'production'])
def test_publish_verified_target_and_retry(pipeline, target):
    calls, state = pipeline(target)
    release.publish()
    release.publish()
    assert sum('create' in call for call in calls) == 1
    assert sum('put-object' in call for call in calls) == 1
    assert state['id'] == 'after'
    assert 'a' * 40 in Path('summary').read_text()


def test_wrong_pilot_configuration_stops_before_upload(pipeline):
    calls, state = pipeline('testing')
    state['environment']['SHARED_DIALOGS_SKILL_ID'] = 'another-skill'
    with pytest.raises(RuntimeError, match='configuration'):
        release.publish()
    assert len(calls) == 1


def test_publish_preserves_explicit_anonymous_allowlist(pipeline):
    _, state = pipeline('testing')
    owner = 'dialogs-application:' + 'b' * 64
    state['environment']['SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER'] = owner
    release.publish()
    assert state['environment']['SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER'] == owner


def test_publish_does_not_enroll_anonymous_applications():
    environment = release.expected_environment('testing', {'SHARED_DIALOGS_ALLOWED_OWNER': 'dialogs:' + 'f' * 64})
    assert 'SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER' not in environment
    with pytest.raises(ValueError, match='anonymous application'):
        release.expected_environment('testing', {**environment, 'SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER': '*all*'})


@pytest.fixture
def prod_rollout(pipeline, monkeypatch):
    calls, state = pipeline('production')
    for key, value in {
        'PROD_DATABASE': '/ru-central1/b1gtsmd34503k985ndgb/' + 'p' * 20,
        'PROD_RUNTIME_SA': 's' * 20,
        'EXPECTED_ACTIVE_VERSION': state['id'],
        'TARGET': 'production-ydb',
        'ROLLOUT_PERCENT': '1',
    }.items():
        monkeypatch.setenv(key, value)
    return calls, state


def test_production_promotes_same_function_in_stages(prod_rollout, monkeypatch):
    calls, state = prod_rollout
    release.publish()
    release.publish()
    assert sum('create' in c for c in calls) == 1
    assert state['function_id'] == release.TARGETS['production'][0]
    assert state['entrypoint'] == 'shared_alice_serverless.handler'
    assert state['environment']['YDB_TABLE_PREFIX'] == 'prod_chess_'
    assert state['environment']['VOICE_YDB_PERCENT'] == '1'
    assert state['environment']['SHARED_DIALOGS_FUNCTION_ID'] == state['function_id']
    monkeypatch.setenv('EXPECTED_ACTIVE_VERSION', state['id'])
    monkeypatch.setenv('GITHUB_RUN_ID', '21')
    monkeypatch.setenv('ROLLOUT_PERCENT', '5')
    release.publish()
    assert state['environment']['VOICE_YDB_PERCENT'] == '5'
    monkeypatch.setenv('ROLLOUT_PERCENT', '1')
    with pytest.raises(ValueError, match='cohort'):
        release.publish()
    monkeypatch.setenv('TARGET', 'production')
    with pytest.raises(RuntimeError, match='configuration'):
        release.publish()


@pytest.mark.parametrize(
    'key,value',
    [
        ('EXPECTED_ACTIVE_VERSION', 'stale'),
        ('PROD_DATABASE', release.YDB['YDB_DATABASE']),
        ('PROD_RUNTIME_SA', release.RUNTIME_SA),
        ('ROLLOUT_PERCENT', '100'),
    ],
)
def test_invalid_production_transition_stops_before_upload(prod_rollout, monkeypatch, key, value):
    calls, _ = prod_rollout
    monkeypatch.setenv(key, value)
    with pytest.raises((ValueError, RuntimeError)):
        release.publish()
    assert not any('put-object' in c or 'create' in c for c in calls)


def test_production_requires_intermediate_stages_before_full_rollout(prod_rollout, monkeypatch):
    calls, state = prod_rollout
    for run, stage in enumerate(('1', '5', '25', '25', '35', '50', '50', '75', '75', '100'), start=20):
        monkeypatch.setenv('EXPECTED_ACTIVE_VERSION', state['id'])
        monkeypatch.setenv('GITHUB_RUN_ID', str(run))
        rejected = {'25': ('50',), '35': ('75', '100'), '50': ('35', '100'), '75': ('50',)}
        for forbidden in rejected.get(state['environment'].get('VOICE_YDB_PERCENT'), ()):
            before = len(calls)
            monkeypatch.setenv('ROLLOUT_PERCENT', forbidden)
            with pytest.raises(ValueError, match='cohort'):
                release.publish()
            assert not any('put-object' in c or 'create' in c for c in calls[before:])
        monkeypatch.setenv('ROLLOUT_PERCENT', stage)
        release.publish()
        assert state['environment']['VOICE_YDB_PERCENT'] == stage


def test_production_refuses_public_function(prod_rollout, monkeypatch):
    original = release.yc

    def public(*args):
        if 'list-access-bindings' in args:
            return [{'role_id': 'functions.functionInvoker', 'subject': {'type': 'system', 'id': 'allUsers'}}]
        return original(*args)

    monkeypatch.setattr(release, 'yc', public)
    with pytest.raises(RuntimeError, match='IAM'):
        release.publish()


def test_closed_draft_bootstrap_uses_production_bundle_and_private_identity(pipeline, monkeypatch):
    calls, test_state = pipeline('testing')
    pilot_owner = test_state['environment']['SHARED_DIALOGS_ALLOWED_OWNER']
    fid = release.TARGETS['closed-ydb'][0]
    sa = 's' * 20
    monkeypatch.setenv('TARGET', 'closed-ydb')
    monkeypatch.setenv('PROD_DATABASE', '/ru-central1/b1gtsmd34503k985ndgb/' + 'p' * 20)
    monkeypatch.setenv('PROD_RUNTIME_SA', sa)
    active = {}
    original = release.yc

    def fake(*args):
        if 'list' in args:
            assert fid in args
            return [active] if active else []
        if 'get-by-tag' in args:
            if args[-1] == 'shared-pilot':
                assert test_state['function_id'] in args
                return test_state
            assert fid in args
            return active
        if 'create' in args:
            assert fid in args and sa in args
            env = dict(x.split('=', 1) for x in args[args.index('--environment') + 1].split(','))
            assert env['SHARED_DIALOGS_ALLOWED_OWNER'] == pilot_owner
            assert env['SHARED_DIALOGS_SKILL_ID'] == test_state['environment']['SHARED_DIALOGS_SKILL_ID']
            assert env['SHARED_DIALOGS_FUNCTION_ID'] == fid
            assert env['VOICE_CLOSED_PILOT'] == '1' and 'VOICE_YDB_PERCENT' not in env
            assert env['YDB_TABLE_PREFIX'] == 'prod_chess_'
            active.update(
                test_state,
                function_id=fid,
                environment=env,
                resources={'memory': str(8 * 1024**3)},
                service_account_id=sa,
                description=args[args.index('--description') + 1],
                tags=['$latest'],
            )
            return {}
        return original(*args)

    monkeypatch.setattr(release, 'yc', fake)
    release.publish()
    release.publish()
    assert sum('put-object' in call for call in calls) == 1


def test_personal_pilot_cannot_replace_owner_or_skip_a_stage(prod_rollout, monkeypatch):
    _, state = prod_rollout
    owner = 'dialogs:' + 'e' * 64
    monkeypatch.setenv('ROLLOUT_PERCENT', 'owner')
    for invalid in ('', 'dialogs-application:' + 'a' * 64, '*'):
        monkeypatch.setenv('PERSONAL_OWNER', invalid)
        with pytest.raises(ValueError, match='fixed account'):
            release.publish()
    monkeypatch.setenv('PERSONAL_OWNER', owner)
    release.publish()
    assert state['environment']['VOICE_YDB_OWNER'] == owner
    assert state['environment']['VOICE_YDB_PERCENT'] == 'owner'
    monkeypatch.setenv('EXPECTED_ACTIVE_VERSION', state['id'])
    monkeypatch.setenv('GITHUB_RUN_ID', '21')
    monkeypatch.setenv('PERSONAL_OWNER', 'dialogs:' + 'f' * 64)
    with pytest.raises(ValueError, match='fixed account'):
        release.publish()
    monkeypatch.setenv('ROLLOUT_PERCENT', '5')
    with pytest.raises(ValueError, match='stage'):
        release.publish()
    monkeypatch.setenv('ROLLOUT_PERCENT', '1')
    release.publish()
    assert state['environment']['VOICE_YDB_OWNER'] == owner


def test_testing_memory_transition_is_pinned(pipeline):
    calls, state = pipeline('testing')
    state['resources'] = {'memory': str(8 * 1024**3)}
    with pytest.raises(RuntimeError, match='resources'):
        release.publish()
    assert not any('put-object' in c for c in calls)
    state['id'] = 'd4e7d4nc7p7bmm40rvvg'
    release.publish()
    assert state['resources'] == {'memory': str(2 * 1024**3)}
