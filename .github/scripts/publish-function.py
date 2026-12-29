"""Publish the verified artifact from the current Actions run to an existing function."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

ROLLOUT_STAGES = ('owner', '1', '5', '25', '35', '50', '75', '100')

# Function ID, entrypoint, memory (GiB), timeout and named tag.
TARGETS = {
    'testing': ('d4e8q2rnrsp61kcn3n2c', 'shared_alice_serverless.handler', 2, '5s', 'shared-pilot'),
    'api-testing': ('d4ejp5195b9ehust1eed', 'app_serverless.handler', 1, '30s', 'api-testing'),
    'closed-ydb': ('d4etgre1sg7vl07cddal', 'shared_alice_serverless.handler', 8, '5s', None),
    'production-ydb': ('d4enqm5nkmh02evh4rv8', 'shared_alice_serverless.handler', 8, '5s', None),
    'production': ('d4enqm5nkmh02evh4rv8', 'alice_serverless.handler', 8, '5s', None),
}
FOLDER = 'b1gft06jh7u3p9509dqb'
DIALOGS_INVOKER = 'aje6r5oub07391a4qt99'
RUNTIME_SA = 'aje3s4fcje2i3312p0tq'
YDB = {
    'CHESS_STORAGE': 'ydb',
    'YDB_ENDPOINT': 'grpcs://ydb.serverless.yandexcloud.net:2135',
    'YDB_DATABASE': '/ru-central1/b1gtsmd34503k985ndgb/etnkf4jq5020ksn7e0go',
    'YDB_TABLE_PREFIX': 'test_chess_',
    'YDB_METADATA_CREDENTIALS': '1',
}


def yc(*args):
    value = subprocess.check_output(['yc', *args, '--folder-id', FOLDER, '--format', 'json'], text=True)
    return json.loads(value) if value.strip() else None


def expected_environment(target, current):
    if target == 'production':
        return {'DEBUG': 'True', 'COUNT': '1'}
    if target in ('production-ydb', 'closed-ydb'):
        database = os.environ.get('PROD_DATABASE', '')
        sa = os.environ.get('PROD_RUNTIME_SA', '')
        if database == YDB['YDB_DATABASE'] or not re.fullmatch(
            r'/ru-central1/b1gtsmd34503k985ndgb/[a-z0-9]{20}', database
        ):
            raise ValueError('Set a dedicated production database in the chess cloud')
        if not re.fullmatch(r'[a-z0-9]{20}', sa) or sa in {RUNTIME_SA, DIALOGS_INVOKER, os.environ.get('DEPLOYER_ID')}:
            raise ValueError('Set a dedicated production runtime service account')
        environment = {
            'DEBUG': 'False',
            'COUNT': '1',
            'LOG_LEVEL': 'WARNING',
            'CHESS_STORAGE': 'ydb',
            'YDB_ENDPOINT': YDB['YDB_ENDPOINT'],
            'YDB_DATABASE': database,
            'YDB_TABLE_PREFIX': 'prod_chess_',
            'YDB_METADATA_CREDENTIALS': '1',
            'SHARED_GAMES_ENABLED': 'true',
            'SHARED_ALICE_AUTH': 'dialogs_iam',
            'SHARED_DIALOGS_FUNCTION_ID': TARGETS[target][0],
            'SHARED_DIALOGS_SKILL_ID': '2310188c-c404-4342-8bbe-d397f25d9de2',
        }
        if target == 'closed-ydb':
            pilot = expected_environment('testing', current)
            environment.update(
                SHARED_DIALOGS_SKILL_ID=pilot['SHARED_DIALOGS_SKILL_ID'],
                SHARED_DIALOGS_ALLOWED_OWNER=pilot['SHARED_DIALOGS_ALLOWED_OWNER'],
                VOICE_CLOSED_PILOT='1',
            )
        else:
            percent = os.environ.get('ROLLOUT_PERCENT', '')
            # Once enrolled, the pilot account stays enrolled through later percentage stages.
            owner = current.get('VOICE_YDB_OWNER')
            if percent == 'owner':
                requested = os.environ.get('PERSONAL_OWNER', '')
                if not re.fullmatch(r'dialogs:[0-9a-f]{64}', requested) or (owner and owner != requested):
                    raise ValueError('Personal rollout requires one fixed account for this skill')
                owner = requested
            if owner:
                environment['VOICE_YDB_OWNER'] = owner
            if percent not in ROLLOUT_STAGES:
                raise ValueError('Invalid production rollout percentage')
            environment['VOICE_YDB_PERCENT'] = percent
        return environment
    if target == 'api-testing':
        return YDB
    # Enrollment is managed on the private pilot. Never print or widen the allowlist.
    owner = current.get('SHARED_DIALOGS_ALLOWED_OWNER', '')
    if not re.fullmatch(r'dialogs:[0-9a-f]{64}', owner):
        raise ValueError('Missing or invalid tester allowlist on the current testing version')
    environment = {
        **YDB,
        'DEBUG': 'True',
        'COUNT': '1',
        'LOG_LEVEL': 'WARNING',
        'SHARED_GAMES_ENABLED': 'true',
        'SHARED_ALICE_AUTH': 'dialogs_iam',
        'SHARED_DIALOGS_ALLOWED_OWNER': owner,
        'SHARED_DIALOGS_SKILL_ID': '462df9a1-7fb1-41d4-8082-810aad12ce69',
        'SHARED_DIALOGS_FUNCTION_ID': TARGETS['testing'][0],
    }
    # Отдельный допуск анонимного приложения сохраняется только если уже задан.
    application = current.get('SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER')
    if application is not None:
        if not re.fullmatch(r'dialogs-application:[0-9a-f]{64}', application):
            raise ValueError('Invalid anonymous application allowlist')
        environment['SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER'] = application
    return environment


def publish():
    target = os.environ['TARGET']
    fid, entry, memory, timeout, tag = TARGETS[target]
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('DEPLOY_FOLDER') != FOLDER:
        raise ValueError('Publication requires GitHub Actions and the configured folder')
    bundle = Path('dist/function.zip')
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    sha = os.environ['GITHUB_SHA']
    run_id = os.environ['GITHUB_RUN_ID']
    desc = f'GitHub Actions {run_id} commit {sha} zip-sha256 {digest}'
    bucket = os.environ['DEPLOY_BUCKET']
    key = f'github-actions/{target}/{sha}/{digest}.zip'

    def active(active_tag):
        return yc('serverless', 'function', 'version', 'get-by-tag', '--function-id', fid, '--tag', active_tag)

    if target == 'closed-ydb':
        # Only this dedicated resource can be bootstrapped without an existing version.
        versions = yc('serverless', 'function', 'version', 'list', '--function-id', fid, '--limit', '1')
        current = active('$latest') if versions else {}
        pilot = yc(
            'serverless',
            'function',
            'version',
            'get-by-tag',
            '--function-id',
            TARGETS['testing'][0],
            '--tag',
            'shared-pilot',
        )
        source_environment = pilot['environment']
    else:
        current = active('$latest')
        source_environment = current.get('environment', {})
    sa = RUNTIME_SA if target != 'production' else None
    environment = expected_environment(target, source_environment)
    if target in ('production-ydb', 'closed-ydb'):
        sa = os.environ['PROD_RUNTIME_SA']
    expected = {
        'function_id': fid,
        'entrypoint': entry,
        'runtime': 'python314',
        'execution_timeout': timeout,
        'resources': {'memory': str(memory * 1024**3)},
        'concurrency': '1',
        'environment': environment,
        'service_account_id': sa,
        'log_options': {'folder_id': FOLDER},
        'status': 'ACTIVE',
    }

    def verify(version, config=expected):
        mismatches = [name for name, value in config.items() if version.get(name) != value]
        if mismatches or (tag and tag not in version.get('tags', [])):
            raise RuntimeError(f'Unexpected {target} version configuration: {mismatches} (also check tags)')

    if target in ('production-ydb', 'closed-ydb'):
        bindings = yc('serverless', 'function', 'list-access-bindings', '--id', fid)
        if [(b['role_id'], b['subject']) for b in bindings] != [
            ('functions.functionInvoker', {'id': DIALOGS_INVOKER, 'type': 'serviceAccount'})
        ]:
            raise RuntimeError('Unexpected production function IAM bindings')
    if target == 'production-ydb':
        # A retry after successful publication can verify the exact same immutable version.
        if current.get('description') != desc and current['id'] != os.environ.get('EXPECTED_ACTIVE_VERSION'):
            raise RuntimeError('Active production version changed; review it before dispatch')
        stages = ROLLOUT_STAGES
        new = environment['VOICE_YDB_PERCENT']
        if current['entrypoint'] == TARGETS['production'][1]:
            verify(
                current,
                {
                    **expected,
                    'entrypoint': TARGETS['production'][1],
                    'service_account_id': None,
                    'environment': expected_environment('production', {}),
                },
            )
            if new not in ('owner', '1'):
                raise ValueError('Start production rollout at 1 percent or with one account')
        else:
            old = current.get('environment', {}).get('VOICE_YDB_PERCENT')
            if old not in stages or stages.index(new) - stages.index(old) not in (0, 1):
                raise ValueError('Keep the current cohort or advance one stage')
            verify(current, {**expected, 'environment': {**environment, 'VOICE_YDB_PERCENT': old}})
    elif target == 'testing' and current.get('id') == 'd4e7d4nc7p7bmm40rvvg':
        # Разовый переход 8 → 2 ГиБ только для этой версии теста. Новую версию проверяем строго.
        verify(current, {**expected, 'resources': {'memory': str(8 * 1024**3)}})
    elif current:
        verify(current)
    if current.get('description') != desc:
        acl = ['--grant-full-control', f'id="{os.environ["DEPLOYER_ID"]}"']
        if sa:
            acl += ['--grant-read', f'id="{sa}"']
        yc('storage', 's3api', 'put-object', '--bucket', bucket, '--key', key, '--body', str(bundle.resolve()), *acl)
        flags = ['--service-account-id', sa] if sa else []
        if tag:
            flags += ['--tags', tag]
        yc(
            'serverless',
            'function',
            'version',
            'create',
            '--function-id',
            fid,
            '--runtime',
            'python314',
            '--entrypoint',
            entry,
            '--memory',
            f'{memory}GB',
            '--execution-timeout',
            timeout,
            '--concurrency',
            '1',
            '--log-folder-id',
            FOLDER,
            '--environment',
            ','.join(f'{k}={v}' for k, v in environment.items()),
            '--package-bucket-name',
            bucket,
            '--package-object-name',
            key,
            '--package-sha256',
            digest,
            '--description',
            desc,
            *flags,
        )
    published = active('$latest')
    verify(published)
    if published.get('description') != desc or (tag and active(tag)['id'] != published['id']):
        raise RuntimeError('Published version or active tag does not match this run')
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as summary:
        summary.write(
            f'**{target}** · `{entry}`\n\nCommit `{sha}` · ZIP SHA-256 `{digest}`\n\n'
            f'Active version `{published["id"]}` · tags `{", ".join(published["tags"])}`\n'
        )


if __name__ == '__main__':
    publish()
