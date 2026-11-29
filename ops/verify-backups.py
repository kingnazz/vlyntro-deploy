#!/usr/bin/env python3
"""Phase 4 acceptance: offsite backups and disaster recovery on disposable infrastructure.

A disposable "Synology" (the Vlyntro backup server image: append-only rest-server, maintenance listener and
registrar), an S3-compatible secondary (moto), a controller and three disposable customer servers on one
Docker daemon. Everything uses synthetic data; nothing outside this run is touched.

Proves: automatic protection at provisioning; scheduled, manual, pre-migration, pre-deploy and pre-restore
recovery points; isolated restore tests with exact row counts; in-place restore; retention by explicit
snapshot IDs with unexpected snapshots reported; secondary copies; failure notifications; controller
self-backup and restore; full recovery onto a new server with credential rotation; and that a compromised
customer server can neither read another customer's backups nor delete its own recovery points.
"""
import base64
import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('phase3', ROOT / 'ops' / 'verify-demo-to-production.py')
phase3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase3)
sh, wait, step, ensure, digest, Run = phase3.sh, phase3.wait, phase3.step, phase3.ensure, phase3.digest, phase3.Run

import agent as agent_module  # noqa: E402
import backup_agent  # noqa: E402
import backup_registrar  # noqa: E402
import backups  # noqa: E402
import executor  # noqa: E402
import instances  # noqa: E402
import lifecycle  # noqa: E402
import package  # noqa: E402
import protocol  # noqa: E402
import recovery  # noqa: E402
import runtime  # noqa: E402
from control import ControlError  # noqa: E402

OP = phase3.OP
SUFFIX = phase3.SUFFIX
RESTIC = 'restic/restic:0.18.1'
NETWORK = f'vlyntro-backup-{SUFFIX}'


class Hooks(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        Hooks.received.append((self.headers.get('Vlyntro-Signature', ''), body))
        self.send_response(204)
        self.end_headers()


def images(run):
    built = phase3.prepare_images(run)
    ensure(RESTIC)
    built['restic'] = digest(RESTIC)
    base = os.environ.get('BACKUP_SERVER_BASE')
    network = ['--network', os.environ['BUILD_NETWORK']] if os.environ.get('BUILD_NETWORK') else []
    sh('docker', 'build', '-q', *network, *(['--build-arg', f'BASE={base}'] if base else []), '-f', str(ROOT / 'ops/synology/Dockerfile'),
       '-t', f'vlyntro-backup-server:{SUFFIX}', str(ROOT))
    run.cleanup.append(lambda: sh('docker', 'image', 'rm', f'vlyntro-backup-server:{SUFFIX}', check=False))
    return built


def restic_binary(base):
    container = sh('docker', 'create', RESTIC)
    target = base / 'restic'
    sh('docker', 'cp', '-q', f'{container}:/usr/bin/restic', str(target))
    sh('docker', 'rm', container)
    os.environ['RESTIC_BINARY'] = str(target)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def start_secondary(run, base):
    moto = os.environ.get('MOTO_SERVER') or shutil.which('moto_server')
    if not moto:
        raise AssertionError('moto_server is required for the S3-compatible secondary (pip install "moto[server]")')
    port = free_port()
    process = subprocess.Popen([moto, '-H', '127.0.0.1', '-p', str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run.cleanup.append(process.terminate)
    wait('S3-compatible secondary', lambda: subprocess.run(['curl', '-s', '--noproxy', '*', f'http://127.0.0.1:{port}/'],
                                                           capture_output=True).returncode == 0, 30)
    return f's3:http://127.0.0.1:{port}/vlyntro-secondary'


def restic_as(credentials, args, mounts=(), check=False):
    """Run restic in a container with a server's credentials, as a compromised server could."""
    folder = Path(tempfile.mkdtemp())
    (folder / 'repository').write_text(credentials['repository'])
    (folder / 'password').write_text(credentials['password'])
    command = ['docker', 'run', '--rm', '--network', NETWORK, '-v', f'{folder}:/run/creds:ro', *mounts, RESTIC,
               '--repository-file', '/run/creds/repository', '--password-file', '/run/creds/password', '--no-cache', *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    shutil.rmtree(folder)
    if check and result.returncode:
        raise AssertionError(result.stderr[-400:])
    return result


def curl_status(*args):
    output = sh('docker', 'run', '--rm', '--network', NETWORK, 'curlimages/curl:8.11.1', '-s', '-o', '/dev/null', '-w', '%{http_code}',
                *args, check=False)
    return int(output or 0)


def psql(project, statement):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=db')
    return sh('docker', 'exec', container, 'psql', '-U', 'crm', '-d', 'crm', '-A', '-t', '-c', statement)


def web_exec(project, *command):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=web')
    return sh('docker', 'exec', '-u', '0', container, *command)


def database_names(project, pattern):
    return sorted(filter(None, psql(project, f"SELECT datname FROM pg_database WHERE datname LIKE '{pattern}'").split()))


def count_in(project, database):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=db')
    return int(sh('docker', 'exec', container, 'psql', '-U', 'crm', '-d', database, '-A', '-t', '-c', 'SELECT count(*) FROM customers'))


def uncertain_commit(service, queue, job_done, instance_status, data_point, rows_before):
    """Release blocker: a database rename that PostgreSQL committed while psql reported failure.

    The agent's own psql calls run unchanged against the real database; only the SQL text gains a trailing statement
    that makes psql fail (or time out) after COMMIT, which is exactly what a dropped exec session or a client timeout
    does. Each case first proves on the real server that the rename did commit.
    """
    real = backup_agent.psql
    swap = lambda sql: 'RENAME TO' in sql and '_restore_' in sql
    swap_back = lambda sql: 'RENAME TO' in sql and '_failed' in sql
    restore = lambda project, server: queue('backup-restore', server=server, project=project, snapshot=data_point if project == 'crm-alpha'
                                            else backups.recovery_points(service, server, project)[0]['snapshot'],
                                            confirmation=f'RESTORE {project}@{server}')

    step('Uncertain commit A: the swap commits on real PostgreSQL, then psql exits with an error')
    seen = {}

    def exit_after_commit(packages, project, database, sql, name='postgres', timeout=300):
        if swap(sql) and project == 'crm-alpha' and 'error' not in seen:
            seen['previous'], seen['staging'] = (re.search(r'RENAME TO "(crm_pre_[a-f0-9]+)"', sql).group(1),
                                                 re.search(r'"(crm_restore_[a-f0-9]+)" RENAME', sql).group(1))
            try:
                real(packages, project, database, sql + 'SELECT 1/0;\n', name, timeout)
            except ControlError as error:
                seen['error'] = str(error)
                seen['after'] = database_names('crm-alpha', 'crm%')
                raise
            raise AssertionError('psql should have failed after the commit')
        return real(packages, project, database, sql, name, timeout)
    with patch.object(backup_agent, 'psql', exit_after_commit):
        failed = job_done(restore('crm-alpha', 'alpha-vps'))
    assert seen['previous'] in seen['after'] and seen['staging'] not in seen['after'], ('the rename must really have committed', seen)
    assert failed['status'] == 'failed' and 'rolled back' in failed['detail'], failed
    wait('application back after the rollback', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
    assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before, 'the live database must be the original again'
    assert web_exec('crm-alpha', 'cat', '/srv/documents/amendment-002.txt') == 'amendment'
    assert instance_status('crm-alpha') == 'active'
    assert not [name for name in database_names('crm-alpha', 'crm%') if '_restore_' in name or '_failed' in name], 'no stray databases'
    print(f'   psql failed ({seen["error"]}) after PostgreSQL had committed the swap (databases then: {", ".join(seen["after"])}); '
          f'Deploy read pg_database, renamed back and proved {rows_before} rows; the CRM stays live')

    step('Uncertain commit B: the rollback rename commits, then the client times out')
    timed = {}

    def time_out_after_commit(packages, project, database, sql, name='postgres', timeout=300):
        if swap_back(sql) and project == 'crm-alpha' and 'error' not in timed:
            timed['previous'] = re.search(r'"(crm_pre_[a-f0-9]+)" RENAME TO "crm"', sql).group(1)
            try:
                real(packages, project, database, sql + 'SELECT pg_sleep(30);\n', name, 10)
            except ControlError as error:
                timed['error'] = str(error)
                timed['after'] = database_names('crm-alpha', 'crm%')
                raise
            raise AssertionError('psql should have timed out after the commit')
        return real(packages, project, database, sql, name, timeout)
    with patch.object(backup_agent, 'psql', time_out_after_commit), patch.object(backup_agent, 'outbound_suppressed', return_value=False):
        failed = job_done(restore('crm-alpha', 'alpha-vps'))
    assert timed['previous'] not in timed['after'] and 'crm' in timed['after'], ('the rollback rename must really have committed', timed)
    assert failed['status'] == 'failed' and 'rolled back' in failed['detail'], failed
    wait('application back after the rollback', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
    assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before
    assert instance_status('crm-alpha') == 'active'
    print(f'   the rollback’s rename committed and the client timed out ({timed["error"]}); judged from pg_database it was '
          'reported as rolled back, not as an unknown outcome')

    step('Uncertain commit C: the swap commits and the database cannot be read afterwards')
    psql('crm-beta', "INSERT INTO customers (name, email) SELECT 'After the point ' || n, 'a' || n || '@beta.example' "
                     "FROM generate_series(1, 3) AS n")
    beta_before = int(psql('crm-beta', 'SELECT count(*) FROM customers'))
    db_container = sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=crm-beta', '--filter',
                      'label=com.docker.compose.service=db')
    lost = {}

    def lose_the_database(packages, project, database, sql, name='postgres', timeout=300):
        if swap(sql) and project == 'crm-beta' and 'stopped' not in lost:
            try:
                real(packages, project, database, sql + 'SELECT 1/0;\n', name, timeout)
            except ControlError:
                lost['stopped'] = True
                sh('docker', 'stop', '--time', '5', db_container)  # Nothing can read pg_database now.
                raise
        return real(packages, project, database, sql, name, timeout)
    with patch.object(backup_agent, 'psql', lose_the_database):
        review = job_done(queue('backup-restore', server='beta-vps', project='crm-beta',
                                snapshot=backups.recovery_points(service, 'beta-vps', 'crm-beta')[-1]['snapshot'],
                                confirmation='RESTORE crm-beta@beta-vps'))
    assert review['status'] == 'needs review' and 'may or may not have committed' in review['detail'], review
    assert not sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=crm-beta', '--filter',
                  'label=com.docker.compose.service=web'), 'the application stays stopped'
    sh('docker', 'start', db_container)
    wait('beta database back', lambda: sh('docker', 'exec', db_container, 'psql', '-U', 'crm', '-d', 'crm', '-A', '-t', '-c', 'SELECT 1',
                                          check=False) == '1', 60)
    kept = database_names('crm-beta', 'crm%')
    previous = next(name for name in kept if name.startswith('crm_pre_'))
    assert count_in('crm-beta', previous) == beta_before, 'the previous data is kept untouched'
    assert count_in('crm-beta', 'crm') < beta_before, 'the restored copy is the one under the live name'
    service.store.acknowledge(review['id'], OP)
    # The operator's clean-up after review; on a shared CI daemon a kept copy would otherwise outlive the run.
    kept_volumes = sh('docker', 'volume', 'ls', '-q', '--filter', 'label=vlyntro.restore-of=crm-beta').split()
    assert any('-restore-' in name for name in kept_volumes), ('the staged copy is kept for review', kept_volumes)
    sh('docker', 'volume', 'rm', '-f', *kept_volumes)
    print(f'   needs review with the CRM stopped; both copies kept ({", ".join(kept)}); the previous database still holds '
          f'its {beta_before} rows for the operator to choose from')


def admin_sql(project, statement):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=db')
    return sh('docker', 'exec', container, 'psql', '-X', '-U', 'crm', '-d', 'postgres', '-A', '-t', '-v', 'ON_ERROR_STOP=1', '-c', statement)


def psql_db(project, database, statement):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=db')
    return sh('docker', 'exec', container, 'psql', '-U', 'crm', '-d', database, '-A', '-t', '-c', statement)


def running_services(project):
    return sorted(sh('docker', 'ps', '--filter', f'label=com.docker.compose.project={project}', '--format',
                     '{{.Label "com.docker.compose.service"}}').split())


def fail_closed_rollback(service, queue, job_done, instance_status, data_point, rows_before, agents, restart_agent):
    """Codex review: a rollback that cannot prove the original data is back must never start the application.

    Every case runs a real restore of crm-alpha against real PostgreSQL and real Docker volumes; only the failure
    is injected. The application must stay stopped, both database copies and the recovery volumes must remain, the
    project must stay blocked (also after an agent restart), and instances.start must never run before verification.
    """
    packages = lambda: agents['alpha-vps'].agent.policy()['packages']
    real_copy, real_start, real_gate, real_psql = backup_agent.copy_volume, instances.start, recovery.gate, backup_agent.psql
    events = []

    def record_start(section, project, manifest, wait=180):
        events.append(('start', project))
        return real_start(section, project, manifest, wait)

    def record_gate(target, checks):
        verified = real_gate(target, checks)  # Raises when evidence is missing or wrong; only passes are recorded.
        events.append(('verified', target))
        return verified

    def swap_fails(packages_, source, target):
        """The trigger: copying a restored volume into place fails, after the database swap committed."""
        if '-restore-' in source:
            raise ControlError('injected: copying the restored volume into place failed')
        return real_copy(packages_, source, target)

    def restore(extra):
        events.clear()
        with patch.object(instances, 'start', record_start), patch.object(recovery, 'gate', record_gate), \
                patch.multiple(backup_agent, **extra):
            return job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                                  confirmation='RESTORE crm-alpha@alpha-vps'))

    def assert_blocked(job, message):
        assert job['status'] == 'needs review' and message in job['detail'], job
        assert not [e for e in events if e[0] == 'start'], ('instances.start must not run', events)
        assert running_services('crm-alpha') == ['db'], ('only the database may run', running_services('crm-alpha'))
        state = instances.recovery_state(packages(), 'crm-alpha')
        assert state and state['phase'] == 'blocked', state
        assert sh('docker', 'volume', 'ls', '-q', '--filter', 'label=vlyntro.restore-of=crm-alpha'), 'recovery volumes kept'
        return state

    def operator_recover(job, state):
        """What the runbook asks of an operator: find the original database by identity, put the original volumes back,
        verify, clear the block, acknowledge the job and go live again."""
        volumes_ = state['volumes']
        expected = state.get('baseline')
        if expected is None:
            # Blocked before the original was measured (a lost stop response): the record's phase shows the swap never
            # began, so the operator confirms the data by hand; here, against the counts this test knows.
            assert state.get('cause') and 'baseline' not in state, state
            assert psql_db('crm-alpha', 'crm', 'SELECT count(*) FROM customers') == rows_before
            (instances.project_dir(packages(), 'crm-alpha') / recovery.MARKER).unlink()
            try:
                service.store.acknowledge(job['id'], OP)
            except ControlError:
                pass
            relive = secrets.token_hex(16)
            service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'go-live', {}, 'Go live after review', relive)
            assert job_done(relive)['status'] == 'succeeded'
            wait('crm-alpha back', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
            return
        names = dict(line.split('|') for line in admin_sql('crm-alpha', 'SELECT oid, datname FROM pg_database').splitlines())
        original = names[expected['original_oid']]
        if original != 'crm':
            admin_sql('crm-alpha', "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('crm', "
                                   f"'{original}') AND pid <> pg_backend_pid()")
            admin_sql('crm-alpha', f'ALTER DATABASE "crm" RENAME TO "crm_review_{job["id"][:8]}"')
            admin_sql('crm-alpha', f'ALTER DATABASE "{original}" RENAME TO "crm"')
        manifest = instances.load(packages(), 'crm-alpha')[1]
        for volume, live in volumes_['live'].items():
            if backup_agent.volume_digest(packages(), live) != expected['digests'][volume]:
                real_copy(packages(), volumes_['previous'][volume], live)
        current = dict(line.split('|') for line in admin_sql('crm-alpha', 'SELECT datname, oid FROM pg_database').splitlines())
        assert current['crm'] == expected['original_oid'], 'the original database is back under its name'
        assert backup_agent.table_counts(packages(), 'crm-alpha', manifest['database'], 'crm') == expected['counts']
        assert all(backup_agent.volume_digest(packages(), live) == expected['digests'][volume] for volume, live in volumes_['live'].items())
        (instances.project_dir(packages(), 'crm-alpha') / recovery.MARKER).unlink()
        try:
            service.store.acknowledge(job['id'], OP)
        except ControlError:
            pass  # Already acknowledged.
        relive = secrets.token_hex(16)
        service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'go-live', {}, 'Go live after review', relive)
        assert job_done(relive)['status'] == 'succeeded'
        wait('crm-alpha back', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
        assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before
        for name in admin_sql('crm-alpha', "SELECT datname FROM pg_database WHERE datname LIKE 'crm\\_review\\_%' "
                                           "OR datname LIKE 'crm\\_failed\\_%' OR datname LIKE 'crm\\_restore\\_%'").split():
            admin_sql('crm-alpha', f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        stale = [name for name in sh('docker', 'volume', 'ls', '-q', '--filter', 'label=vlyntro.restore-of=crm-alpha').split()
                 if '-restore-' in name]
        if stale:
            sh('docker', 'volume', 'rm', '-f', *stale)

    step('Lost responses 0 (Codex): the application stop takes effect, its response is lost')

    def stop_lost(section, project, *args, **options):
        result = real_compose(section, project, *args, **options)
        if args[0] == 'stop' and project == 'crm-alpha' and not lost.get('stop'):
            lost['stop'] = True
            raise ControlError('injected: the stop completed but its response was lost')
        return result
    lost, real_compose = {}, instances.compose
    events.clear()
    with patch.object(instances, 'compose', stop_lost), patch.object(instances, 'start', record_start):
        job = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                             confirmation='RESTORE crm-alpha@alpha-vps'))
    assert job['status'] == 'needs review' and 'no verified record of the original state' in job['detail'], job
    assert 'Confirmed stopped: web, worker' in job['detail'], job['detail']
    assert not [e for e in events if e[0] == 'start'], events
    assert running_services('crm-alpha') == ['db'], running_services('crm-alpha')
    env = (instances.project_dir(packages(), 'crm-alpha') / 'app.env').read_text()
    assert "VLYNTRO_OUTBOUND='disabled'" in env, 'the configuration left on disk keeps outbound delivery off'
    state = instances.recovery_state(packages(), 'crm-alpha')
    assert state['phase'] == 'blocked' and 'baseline' not in state, state
    print('   the stop completed and its response was lost: nothing started, outbound off on disk, "Confirmed stopped: web, '
          'worker", blocked (no verified baseline existed)')
    operator_recover(job, state)

    step('Lost responses: copying the restored volume in, the restored start, rendering')

    def lost_after(function, when):
        def wrapper(*args, **kwargs):
            result = function(*args, **kwargs)
            if when(*args) and not lost.get(function.__name__):
                lost[function.__name__] = True
                raise ControlError(f'injected: {function.__name__} completed but its response was lost')
            return result
        return wrapper
    for label, extra in (('copy of the restored volume into place', {'copy_volume': lost_after(real_copy, lambda p, src, dst: '-restore-' in src)}),
                         ('the restored application start', {'start': None}),
                         ('rendering the staged configuration', {'render': None})):
        lost.clear()
        events.clear()
        start_patch = (patch.object(instances, 'start', lost_after(record_start, lambda *a: True)) if label.startswith('the restored')
                       else patch.object(instances, 'start', record_start))
        render_patch = (patch.object(instances, 'render_files', lost_after(instances.render_files, lambda *a: a[4].get('activation') == 'staged'))
                        if label.startswith('rendering') else patch.object(instances, 'render_files', instances.render_files))
        with start_patch, render_patch, patch.object(recovery, 'gate', record_gate), \
                (patch.object(backup_agent, 'copy_volume', extra['copy_volume']) if 'copy_volume' in extra else contextlib.nullcontext()):
            job = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                                 confirmation='RESTORE crm-alpha@alpha-vps'))
        assert job['status'] == 'failed' and 'rolled back' in job['detail'], (label, job)
        assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before, label
        assert instance_status('crm-alpha') == 'active' and instances.recovery_state(packages(), 'crm-alpha') is None, label
        print(f'   {label}: it happened, the response was lost; Deploy observed the result, rolled back, verified the '
              f'original ({rows_before} rows) through the gate and started it')

    step('Fail-closed rollback 1: the rename back is aborted by PostgreSQL')

    def abort_rename_back(packages_, project, database, sql, name='postgres', timeout=300):
        if 'RENAME TO' in sql and '_failed_' in sql:
            sql = sql.replace('BEGIN;\n', 'BEGIN;\nSELECT 1/0;\n', 1)  # A real error inside the transaction: it aborts.
        return real_psql(packages_, project, database, sql, name, timeout)
    job = restore({'copy_volume': swap_fails, 'psql': abort_rename_back})
    state = assert_blocked(job, 'renaming the original database back did not happen')
    live_rows, previous = int(psql('crm-alpha', 'SELECT count(*) FROM customers')), state['databases']['previous']
    kept_rows = count_in('crm-alpha', previous)
    assert live_rows != int(rows_before) and kept_rows == int(rows_before), (live_rows, kept_rows, rows_before)
    # The controller-level review is acknowledged now: from here only the agent's own persisted block protects the CRM.
    service.store.acknowledge(job['id'], OP)
    print(f'   PostgreSQL aborted the rename back; the restored database ({live_rows} customer rows) stays under the live name '
          f'and the original ({kept_rows} customer rows) under {previous}; nothing started; blocked')

    step('Fail-closed rollback 6: the block survives an agent restart')
    restart_agent('alpha-vps')
    attempt = job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))
    assert attempt['status'] == 'needs review' and 'blocked for recovery' in attempt['detail'], attempt
    service.store.acknowledge(attempt['id'], OP)
    resumed = secrets.token_hex(16)
    service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'resume', {}, 'Resume attempt while blocked', resumed)
    refused = job_done(resumed)
    assert refused['status'] == 'needs review' and 'blocked for recovery' in refused['detail'], refused
    service.store.acknowledge(resumed, OP)
    assert running_services('crm-alpha') == ['db'], running_services('crm-alpha')
    print('   a restarted agent refused a backup and a resume of the blocked project; only the database runs')
    operator_recover(job, state)

    step('Fail-closed rollback 2: the database under the original name is not the original')

    def impostor(packages_, project, database, sql, name='postgres', timeout=300):
        if 'RENAME TO' in sql and '_failed_' in sql:
            previous_ = re.search(r'"(crm_pre_[a-f0-9]+)" RENAME TO "crm"', sql).group(1)
            # Same name, same rows, different database: a copy made from the original.
            real_psql(packages_, project, database, f'ALTER DATABASE "{previous_}" RENAME TO "{previous_}_moved";\n'
                                                    f'CREATE DATABASE "{previous_}" TEMPLATE "{previous_}_moved";\n', name, timeout)
        return real_psql(packages_, project, database, sql, name, timeout)
    job = restore({'copy_volume': swap_fails, 'psql': impostor})
    state = assert_blocked(job, 'is not the original')
    assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before, 'same row counts: only identity tells them apart'
    assert not [e for e in events if e == ('verified', 'the original data')], ('the gate never passed', events)
    print(f'   a copy of the original with the same name and the same {rows_before} rows was refused by identity; nothing started')
    operator_recover(job, state)

    step('Fail-closed rollback 3: copying a volume back fails')

    def swap_partial(packages_, source, target):
        """The trigger for a copy back: the restored volume is partly copied into place (the live volume changed),
        then the copy fails."""
        if '-restore-' in source:
            backup_agent.helper(packages_, [(target, '/v', 'rw')], 'echo partly-copied > /v/partial.txt')
            raise ControlError('injected: copying the restored volume into place failed part way')
        return real_copy(packages_, source, target)

    def copy_back_fails(packages_, source, target):
        if '-pre-' in source:
            raise ControlError('injected: copying the original volume back failed')
        return swap_partial(packages_, source, target)
    job = restore({'copy_volume': copy_back_fails})
    state = assert_blocked(job, 'copying the documents volume back failed')
    print('   the volume copy back failed; the database was left as it was, nothing started; blocked')
    operator_recover(job, state)

    step('Fail-closed rollback 4: a volume comes back with different bytes')

    def copy_back_corrupt(packages_, source, target):
        result = swap_partial(packages_, source, target)
        if '-pre-' in source:
            backup_agent.helper(packages_, [(target, '/v', 'rw')], 'echo tampered > /v/unexpected.txt')
        return result
    job = restore({'copy_volume': copy_back_corrupt})
    state = assert_blocked(job, 'documents volume differs from before the restore')
    print('   the checksum of the copied-back volume did not match; nothing started; blocked')
    operator_recover(job, state)

    step('Fail-closed rollback 5: the restart after a verified rollback only partly succeeds')

    def partial_start(section, project, manifest, wait=180):
        events.append(('start', project))
        instances.compose(section, project, 'up', '--detach', '--no-build', '--pull', 'never', 'db', 'web', timeout=180)
        raise ControlError('injected: the worker did not start')
    events.clear()
    with patch.object(instances, 'start', partial_start), patch.object(recovery, 'gate', record_gate), \
            patch.object(backup_agent, 'copy_volume', swap_fails):
        job = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                             confirmation='RESTORE crm-alpha@alpha-vps'))
    assert job['status'] == 'needs review' and 'restarting the application failed after the data was verified' in job['detail'], job
    assert events[-1] == ('start', 'crm-alpha') and events[:-1] and all(e == ('verified', 'the original data') for e in events[:-1]), \
        ('the gate passed, and was re-checked, strictly before the one start', events)
    assert running_services('crm-alpha') == ['db'], ('the partly started web service was stopped again', running_services('crm-alpha'))
    state = instances.recovery_state(packages(), 'crm-alpha')
    assert state['phase'] == 'blocked' and psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before
    print('   identity, rows and checksums were verified before the start; web came up, the worker failed, and web was '
          'stopped again; blocked with the original data in place')
    operator_recover(job, state)
    assert instance_status('crm-alpha') == 'active'
    print(f'   after each case the operator procedure (identify the original by its OID, verify, clear, go live) brought '
          f'crm-alpha back with its {rows_before} customer rows')


def development_copy(service, request, customers, base):
    """Phase 5: a development copy from the latest recovery point, on the same server, without production secrets."""
    step('Development copy of a live CRM from its latest recovery point')
    latest = backups.recovery_points(service, 'alpha-vps', 'crm-alpha')[0]
    expected = int(json.loads(latest['manifest'] or '{}').get('rows') or 0) or None
    made = request('app-clone', instance=customers['crm-alpha'], slug='alpha-copy')
    status = lambda: request('app', instance=made['instance'])['app']['status']
    wait('development copy provisioned', lambda: status() in ('active', 'failed'), 600, 2)
    assert status() == 'active', request('app', instance=made['instance'])
    rows = int(psql('dev-alpha-copy', 'SELECT count(*) FROM customers'))
    source_rows = int(psql('crm-alpha', 'SELECT count(*) FROM customers'))
    assert rows == source_rows and (expected is None or rows <= expected), (rows, source_rows, expected)
    copy_dir = base / 'alpha-vps' / 'projects' / 'dev-alpha-copy'
    assert not (copy_dir / 'supplied.json').exists(), 'production-supplied values are never copied'
    assert 'OUTBOUND_TEST_URL' not in (copy_dir / 'app.env').read_text()
    web = sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=dev-alpha-copy', '--filter',
             'label=com.docker.compose.service=web')
    env = json.loads(sh('docker', 'inspect', '--format', '{{json .Config.Env}}', web))
    assert 'VLYNTRO_OUTBOUND=disabled' in env, 'outbound delivery is off in a development copy'
    egress = subprocess.run(['docker', 'exec', web, 'python3', '-c', "import urllib.request;urllib.request.urlopen('http://1.1.1.1',timeout=4)"],
                            capture_output=True)
    assert egress.returncode != 0, 'a development copy has no internet egress'
    with service.store.connection() as db:
        assert not db.execute("SELECT 1 FROM jobs WHERE action='backup-adopt' AND project LIKE '%dev-alpha-copy%'").fetchone()
        assert db.execute("SELECT server, status FROM backup_repositories WHERE project='crm-alpha'").fetchone()[:] == ('alpha-vps', 'active')
        assert not db.execute("SELECT 1 FROM backup_repositories WHERE project='dev-alpha-copy'").fetchone()
    print(f'   dev-alpha-copy runs beside crm-alpha with its {rows} customer rows from recovery point {latest["snapshot"][:8]}; '
          'no production secrets, outbound off, no egress; crm-alpha keeps its own backups')


def main(base):
    runtime.DOCKER_SOCKET = 'unix://' + phase3.docker_socket()
    phase3.trace_docker()
    phase3.sweep_previous_runs()
    run = Run(base)
    try:
        scenario(run, base)
    finally:
        run.close()


def scenario(run, base):
    step('Disposable infrastructure: backup server, S3-compatible secondary, controller and three servers')
    built = images(run)
    restic_binary(base)
    ensure('curlimages/curl:8.11.1')
    secondary = start_secondary(run, base)
    sh('docker', 'network', 'create', NETWORK)
    run.cleanup.append(lambda: sh('docker', 'network', 'rm', NETWORK, check=False))
    access = SimpleNamespace(identity=lambda value: value if value == OP else None, operators={OP})
    state = base / 'controller'
    state.mkdir()
    service = executor.build(state, access, None, state / 'backups', operations=False, local=False)
    nas = base / 'nas'
    for folder in ('config', 'data', 'trust'):
        (nas / folder).mkdir(parents=True)
    (nas / 'trust' / 'controller.pub').write_text(service.fleet.identity.sign_public)
    nas_name = f'vlyntro-nas-{SUFFIX}'
    sh('docker', 'run', '-d', '--name', nas_name, '--network', NETWORK, '-v', f'{nas / "config"}:/config', '-v', f'{nas / "data"}:/data',
       '-v', f'{nas / "trust"}:/trust:ro',
       '--read-only', '--tmpfs', '/tmp', '--cap-drop', 'ALL', '--cap-add', 'CHOWN', '--cap-add', 'DAC_OVERRIDE', '--cap-add', 'FOWNER',
       '--security-opt', 'no-new-privileges', f'vlyntro-backup-server:{SUFFIX}')
    run.cleanup.append(lambda: sh('docker', 'rm', '-f', '-v', nas_name, check=False))
    nas_ip = phase3.container_ip(nas_name)
    wait('backup server', lambda: curl_status(f'http://{nas_ip}:8000/') == 401, 60)
    socket_dir = base / 'run'
    socket_dir.mkdir()
    agent_socket = socket_dir / 'agent.sock'
    server = executor.serve(agent_socket, executor.AgentRequestHandler, service)
    stop = threading.Event()
    threads = [threading.Thread(target=server.serve_forever, daemon=True),
               threading.Thread(target=service.work, args=(stop,), kwargs={'tick_every': 3}, daemon=True)]
    for thread in threads:
        thread.start()
    run.cleanup.append(lambda: (stop.set(), server.shutdown(), server.server_close()))
    request = lambda route, **fields: service.handle({'route': route, 'assertion': OP, **fields})
    hooks = ThreadingHTTPServer(('127.0.0.1', 0), Hooks)
    threading.Thread(target=hooks.serve_forever, daemon=True).start()
    run.cleanup.append(hooks.shutdown)

    request('backup-settings', servers_url=f'http://{nas_ip}:8000', maintenance_url=f'http://{nas_ip}:8001',
            registrar_url=f'http://{nas_ip}:8002', restic_image=built['restic'], network=NETWORK,
            webhook_url=f'http://127.0.0.1:{hooks.server_port}/hooks', secondary=secondary,
            secondary_access_key='synthetic-key', secondary_secret_key='synthetic-secret')
    assert backups.configured(service)
    print(f'   backup server {nas_ip}: append-only :8000, maintenance :8001, registrar :8002; secondary on moto S3')

    agents = {}

    def add_server(host, label):
        root = base / host
        (root / 'projects').mkdir(parents=True)
        request('register', host=host, label=label, environment='production', provider='Disposable', location='Test')
        code = request('enroll-code', server=host)
        policy = root / 'policy.json'
        policy.write_text(json.dumps({'server': host, 'operations': True, 'projects': {}, 'packages': {
            'root': str(root / 'projects'), 'registries': [f'{phase3.REGISTRY}/'], 'archive_image': built['busybox'],
            'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'teardown', 'transfer-out', 'transfer-in',
                        'dns-check', 'logs', 'resources', 'backup-offsite', 'restore-test', 'restore-offsite'], 'max_projects': 5,
            'prefixes': ['demo-', 'crm-', 'dev-']},
            'backup': {'restic_image': built['restic'], 'endpoints': [f'http://{nas_ip}:8000'], 'network': NETWORK}}))
        policy.chmod(0o644)
        (root / 'work').mkdir()
        agent = agent_module.Agent(agent_module.State(root / 'state'), policy, agent_module.UnixTransport(str(agent_socket)),
                                   check_owner=False, work_dir=root / 'work')
        agent.enroll(host, code['code'], code['controller_fingerprint'])
        halt = threading.Event()
        threading.Thread(target=agent.run, args=(halt,), kwargs={'telemetry_every': 3, 'poll_every': 1}, daemon=True).start()
        run.cleanup.append(lambda: [instances.teardown_files(agent, agent.policy()['packages'], project, True, strict=False)
                                    for project in list(agent.packages.load())])
        run.cleanup.append(halt.set)
        agents[host] = SimpleNamespace(agent=agent, halt=halt, root=root)
        wait(f'{host} reporting', lambda: service.fleet.capabilities(host).get('backup'), 60)

    for host, label in (('alpha-vps', 'Alpha production'), ('beta-vps', 'Beta production'), ('alpha-spare', 'Alpha replacement')):
        add_server(host, label)
    print('   three servers enrolled; each agent policy pins the backup server')

    step('Provision two customer CRMs; Deploy protects each automatically')
    request('template-register', manifest=phase3.manifest_text(built))
    manifest = lifecycle.template(service, 'reference-crm')
    customers = {}

    def provision(company, host, project):
        customer = request('customer-create', company=company, email=f'owner@{project}.example')
        instance = package.check_instance(manifest, {'profile': 'production', 'project': project, 'activation': 'staged',
                                                     'branding': {'company': company}, 'modules': [], 'hostnames': {}})
        job, instance_id = secrets.token_hex(16), secrets.token_hex(8)
        login = {'email': f'owner@{project}.example', 'password': secrets.token_urlsafe(18), 'gate_user': 'owner'}
        sealed = lifecycle.seal_for(lifecycle.box_key(service, host), login, job, 'login')
        with service.store.connection(write=True) as db:
            db.execute("INSERT INTO instances VALUES (?,?,?,?,'production',?,?,'provisioning','{}',?,0,?,?,?,'')",
                       (instance_id, customer, host, project, manifest['name'], manifest['version'],
                        json.dumps({'branding': {'company': company}, 'modules': []}), int(time.time()), int(time.time()), job))
        service.store.enqueue(OP, host, project, 'provision', {'manifest': manifest, 'instance': instance, 'login': sealed,
                                                                 'gate': False, 'sample_data': False}, 'Provision', job)
        customers[project] = instance_id
        return instance_id

    provision('Alpha Glazing', 'alpha-vps', 'crm-alpha')
    provision('Beta Roofing', 'beta-vps', 'crm-beta')
    for host, project in (('alpha-vps', 'crm-alpha'), ('beta-vps', 'crm-beta')):
        wait(f'{project} protected and backed up', lambda: backups.recovery_points(service, host, project), 360, 2)
    repositories = {project: backups.repository_row(service, host, project)
                    for host, project in (('alpha-vps', 'crm-alpha'), ('beta-vps', 'crm-beta'))}
    assert repositories['crm-alpha']['user'] != repositories['crm-beta']['user']
    print('   each CRM has its own NAS account, repository and password; first scheduled recovery points taken')

    step('Customer data, a manual recovery point and an isolated restore test')
    psql('crm-alpha', "INSERT INTO customers (name, email) SELECT 'Synthetic ' || n, 'c' || n || '@alpha.example' "
                      "FROM generate_series(1, 25) AS n")
    web_exec('crm-alpha', 'sh', '-c', "printf 'signed contract (synthetic)' > /srv/documents/contract-001.txt")
    alpha_rows = int(psql('crm-alpha', 'SELECT count(*) FROM customers'))

    def queue(route, **fields):
        return wait(route, lambda: _try(route, **fields), 300, 2)

    def _try(route, **fields):
        try:
            return request(route, **fields) or True
        except ControlError as error:
            if any(word in str(error) for word in ('running', 'active', 'yet')):
                return None
            raise

    def job_row(job_id):
        with service.store.connection() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return dict(row) if row and row['status'] in ('succeeded', 'failed', 'needs review') else None

    def job_done(job_id, timeout=600):
        return wait(f'job {job_id[:8]}', lambda: job_row(job_id), timeout, 2)

    def instance_status(project):
        with service.store.connection() as db:
            return db.execute("SELECT status FROM instances WHERE server='alpha-vps' AND project=? "
                              "AND status NOT IN ('replaced', 'retired', 'deleted')", (project,)).fetchone()[0]

    manual = job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))
    assert manual['status'] == 'succeeded', manual
    points = backups.recovery_points(service, 'alpha-vps', 'crm-alpha')
    data_point = points[0]['snapshot']
    test = job_done(queue('backup-test', server='alpha-vps', project='crm-alpha', snapshot=data_point))
    assert test['status'] == 'succeeded', test
    with service.store.connection() as db:
        verdict = dict(db.execute('SELECT * FROM restore_tests WHERE job=?', (test['id'],)).fetchone())
    checks = json.loads(verdict['checks'])
    assert verdict['status'] == 'passed' and all(item['ok'] for item in checks), checks
    assert any(c['check'] == 'volume restored and verified' and c['detail'] == 'documents' for c in checks), checks
    print(f'   restore test passed in {verdict["seconds"]} s: ' + '; '.join(f'{c["check"]} ({c["detail"]})' for c in checks))

    step('A compromised customer server cannot reach other backups or delete its own')
    alpha = agents['alpha-vps'].agent
    probe_job = secrets.token_hex(16)
    sealed = backups.agent_credentials(service, repositories['crm-alpha'], 'alpha-vps', probe_job)
    stolen = instances.opened(alpha, sealed, {'job': probe_job, 'purpose': 'repository'})
    beta_user, alpha_user = repositories['crm-beta']['user'], repositories['crm-alpha']['user']
    other = {'repository': stolen['repository'].replace(f'/{alpha_user}/repo', f'/{beta_user}/repo'), 'password': stolen['password']}
    assert restic_as(other, ['snapshots']).returncode != 0, 'Alpha read Beta’s repository'
    forget = restic_as(stolen, ['forget', data_point])
    assert data_point in restic_as(stolen, ['snapshots', '--json'], check=True).stdout, 'Append-only allowed a forget'
    rest_user, rest_password = stolen['repository'].split('://', 1)[1].split('@', 1)[0].split(':', 1)
    snapshot_url = f'http://{nas_ip}:8000/{alpha_user}/repo/snapshots/{data_point}'
    assert curl_status('-u', f'{rest_user}:{rest_password}', '-X', 'DELETE', snapshot_url) == 403
    assert curl_status('-u', f'{rest_user}:{rest_password}', '-X', 'POST', '--data-binary', 'x', snapshot_url) == 403
    assert curl_status('-u', f'{rest_user}:{rest_password}', f'http://{nas_ip}:8001/{alpha_user}/repo/config') == 401
    forged = backup_registrar.sign_request(alpha.identity, 'ensure-user', {'user': beta_user, 'password': 'x' * 43})
    status = sh('curl', '-s', '--noproxy', '*', '-o', '/dev/null', '-w', '%{http_code}', '-H', 'Content-Type: application/json',
                '-d', json.dumps(forged), f'http://{nas_ip}:8002/v1/registrar', check=False)
    assert status == '403', status
    planted = restic_as(stolen, ['backup', '/etc/hostname', '--host', 'crm-alpha', '--json', '--quiet'], check=True)
    planted_id = json.loads(planted.stdout.strip().splitlines()[-1])['snapshot_id']
    print('   with Alpha’s own credentials: Beta’s repository 401; forget refused (' + forget.stderr.strip().splitlines()[-1][:60]
          + '); DELETE and overwrite 403; maintenance 401; forged registrar request 403')

    step('Recovery points before migrations and deployments')
    export = service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'job', {'name': 'export', 'scopes': ['configuration']}, 'Export')
    assert job_done(export)['status'] == 'succeeded'
    golive_job = secrets.token_hex(16)
    supplied = lifecycle.seal_for(lifecycle.box_key(service, 'alpha-vps'), {'OUTBOUND_TEST_URL': 'http://outbound.invalid/'},
                                  golive_job, 'supplied')
    service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'go-live', {'supplied': supplied}, 'Go live', golive_job)
    assert job_done(golive_job)['status'] == 'succeeded'
    origins = [p['origin'] for p in backups.recovery_points(service, 'alpha-vps', 'crm-alpha')]
    assert 'pre-migration' in origins and 'pre-deploy' in origins, origins
    print('   export took a pre-migration point and go-live a pre-deploy point first:', ', '.join(origins))

    step('Restore in place from a chosen recovery point')
    psql('crm-alpha', "DELETE FROM customers WHERE name LIKE 'Synthetic %'")
    web_exec('crm-alpha', 'rm', '-f', '/srv/documents/contract-001.txt')
    restored = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                              confirmation='RESTORE crm-alpha@alpha-vps'))
    assert restored['status'] == 'succeeded', restored
    wait('application back', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
    assert int(psql('crm-alpha', 'SELECT count(*) FROM customers')) == alpha_rows
    assert web_exec('crm-alpha', 'cat', '/srv/documents/contract-001.txt') == 'signed contract (synthetic)'
    assert 'pre-restore' in [p['origin'] for p in backups.recovery_points(service, 'alpha-vps', 'crm-alpha')]
    assert instance_status('crm-alpha') == 'staged', 'A restored production CRM comes back staged'
    env = json.loads(sh('docker', 'inspect', '--format', '{{json .Config.Env}}', sh('docker', 'ps', '-q', '--filter',
                     'label=com.docker.compose.project=crm-alpha', '--filter', 'label=com.docker.compose.service=web')))
    assert 'VLYNTRO_OUTBOUND=disabled' in env, 'Outbound delivery must be off after a restore'
    assert not sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=crm-alpha', '--filter',
                  'label=com.docker.compose.service=worker'), 'Singletons stay stopped until go-live'
    assert psql('crm-alpha', "SELECT count(*) FROM pg_database WHERE datname LIKE 'crm\\_pre\\_%'") == '1', 'The previous data is kept'
    print(f'   {alpha_rows} customer rows and the document are back, verified before the swap; a pre-restore point was taken '
          'first; the CRM is staged with outbound off and the previous database is kept')
    relive = secrets.token_hex(16)  # Going live again is the operator's separate, approved step.
    service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'go-live', {}, 'Go live after the restore', relive)
    live = job_done(relive)
    assert live['status'] == 'succeeded' and instance_status('crm-alpha') == 'active', live

    # A swap that fails on real Docker and PostgreSQL must put back exactly what was there.
    psql('crm-alpha', "DELETE FROM customers WHERE id = (SELECT min(id) FROM customers)")
    # Not in the recovery point: a restore that was not rolled back would delete it (restic --delete).
    web_exec('crm-alpha', 'sh', '-c', 'echo amendment > /srv/documents/amendment-002.txt')
    rows_before = psql('crm-alpha', 'SELECT count(*) FROM customers')
    with patch.object(backup_agent, 'outbound_suppressed', return_value=False):
        failed = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                                confirmation='RESTORE crm-alpha@alpha-vps'))
    assert failed['status'] == 'failed' and 'rolled back' in failed['detail'], failed
    wait('application back after the rollback', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
    assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before
    assert web_exec('crm-alpha', 'cat', '/srv/documents/amendment-002.txt') == 'amendment'
    assert web_exec('crm-alpha', 'cat', '/srv/documents/contract-001.txt') == 'signed contract (synthetic)'
    assert instance_status('crm-alpha') == 'active', 'A rolled-back restore keeps the instance live'
    assert not sh('docker', 'volume', 'ls', '-q', '--filter', 'name=-restore-'), 'No staged copies are left'
    print(f'   a restore failing after the swap rolled back on real Docker and PostgreSQL: {rows_before} rows and a document added '
          'after the recovery point are exactly as before, and the CRM stays live')

    uncertain_commit(service, queue, job_done, instance_status, data_point, rows_before)

    def restart_agent(host):
        """Stop the agent's loop and start a new Agent on the same state directory, as a service restart would."""
        old = agents[host]
        old.halt.set()
        time.sleep(4)  # One poll interval: the old loop finishes the command it holds, if any.
        fresh = agent_module.Agent(agent_module.State(old.root / 'state'), old.root / 'policy.json',
                                   agent_module.UnixTransport(str(agent_socket)), check_owner=False, work_dir=old.root / 'work')
        halt = threading.Event()
        threading.Thread(target=fresh.run, args=(halt,), kwargs={'telemetry_every': 3, 'poll_every': 1}, daemon=True).start()
        run.cleanup.append(halt.set)
        agents[host] = SimpleNamespace(agent=fresh, halt=halt, root=old.root)
        return fresh
    fail_closed_rollback(service, queue, job_done, instance_status, data_point, rows_before, agents, restart_agent)
    development_copy(service, request, customers, base)

    step('Retention by explicit IDs, unexpected snapshots, secondary copy')
    request('backup-policy', server='alpha-vps', project='crm-alpha', keep_last=1, keep_daily=1, keep_weekly=0, keep_monthly=0,
            every_hours=24, verify_days=7)
    maintenance = service.store.enqueue('system:test', 'controller', 'backup:alpha-vps:crm-alpha', 'backup-maintenance',
                                        {'server': 'alpha-vps', 'project': 'crm-alpha'}, 'Retention')
    outcome = json.loads(job_done(maintenance)['result'] or '{}')
    assert outcome.get('forgotten', 0) >= 1 and outcome.get('unexpected') == 1, outcome
    listed = restic_as(stolen, ['snapshots', '--json'], check=True).stdout
    assert planted_id in listed, 'An unexpected snapshot must never be removed automatically'
    present = len(json.loads(listed))
    assert outcome.get('copied') == present, (outcome, present)  # Same set on the secondary, removals included.
    print(f'   kept {outcome["kept"]}, removed {outcome["forgotten"]}, 1 unexpected snapshot reported and kept; '
          f'{outcome["copied"]} recovery points on the S3 secondary')

    step('Failure notifications')
    backups.registrar(service, 'disable-user', user=alpha_user)
    failed = job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))
    assert failed['status'] == 'failed', failed
    wait('webhook', lambda: any(b'backup-failed' in body for _, body in Hooks.received), 60)
    header, body = next((h, b) for h, b in Hooks.received if b'backup-failed' in b)
    stamp, mac = (part.split('=', 1)[1] for part in header.split(','))
    secret = backups.notification_settings(service)['webhook_secret']
    assert hmac.compare_digest(mac, hmac.new(secret.encode(), f'{stamp}.'.encode() + body, hashlib.sha256).hexdigest())
    rotate = service.store.enqueue('system:test', 'controller', 'backup:alpha-vps:crm-alpha', 'backup-rotate',
                                   {'server': 'alpha-vps', 'project': 'crm-alpha'}, 'Rotate')
    assert job_done(rotate)['status'] == 'succeeded'
    assert job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))['status'] == 'succeeded'
    print('   a failed backup sent a signed critical webhook; rotating the NAS account restored backups')

    step('Controller self-backup and disaster recovery of the controller')
    controller_job = job_done(queue('controller-backup-now'))
    assert controller_job['status'] == 'succeeded', controller_job
    revealed = request('controller-backup-reveal')
    (base / 'dr').mkdir()
    (base / 'dr' / 'repository').write_text(revealed['repository'])
    (base / 'dr' / 'password').write_text(revealed['password'])
    recovered_state = base / 'recovered-controller'
    result = subprocess.run([sys.executable, str(ROOT / 'backups.py'), 'restore-controller', '--repository-file',
                             str(base / 'dr' / 'repository'), '--password-file', str(base / 'dr' / 'password'),
                             '--target', str(recovered_state)], capture_output=True, text=True, timeout=300,
                            env={**os.environ, 'PYTHONPATH': str(ROOT)})
    assert result.returncode == 0 and 'chain verified' in result.stdout, result.stdout + result.stderr
    restored_identity = protocol.Identity.load(json.loads((recovered_state / 'controller-identity.json').read_text()))
    assert restored_identity.sign_public == service.fleet.identity.sign_public
    print('   ' + result.stdout.strip())

    step('Lose Alpha’s server and recover the CRM onto a newly provisioned one')
    before = int(psql('crm-alpha', 'SELECT count(*) FROM customers'))
    late_job = secrets.token_hex(16)  # What the lost server would hold from its most recent job.
    late = instances.opened(alpha, backups.agent_credentials(service, backups.repository_row(service, 'alpha-vps', 'crm-alpha'),
                                                             'alpha-vps', late_job), {'job': late_job, 'purpose': 'repository'})
    assert restic_as(late, ['snapshots']).returncode == 0
    final_point = backups.recovery_points(service, 'alpha-vps', 'crm-alpha')[0]['snapshot']
    instances.teardown_files(alpha, alpha.policy()['packages'], 'crm-alpha', volumes=True)
    fenced_from = int(time.time())  # Alpha's agent stays online and polling throughout, like a compromised server.
    recovery = request('backup-recover', instance=customers['crm-alpha'], target='alpha-spare', snapshot=final_point,
                       confirmation='RECOVER crm-alpha@alpha-spare')
    finished = job_done(recovery['job'], 900)
    assert finished['status'] == 'succeeded', finished
    wait('repository follows the instance', lambda: (backups.repository_row(service, 'alpha-spare', 'crm-alpha') or {}).get('rotated'), 120, 2)
    assert int(psql('crm-alpha', 'SELECT count(*) FROM customers')) == before
    assert web_exec('crm-alpha', 'cat', '/srv/documents/contract-001.txt') == 'signed contract (synthetic)'
    assert restic_as(late, ['snapshots']).returncode != 0, 'Credentials captured on the lost server still work'
    after = job_done(queue('backup-now', server='alpha-spare', project='crm-alpha'))
    assert after['status'] == 'succeeded', after
    refused = job_done(backups.enqueue(service, 'alpha-vps', 'crm-alpha', 'backup-offsite', {'kind': 'manual'}, 'After recovery'))
    assert refused['status'] == 'failed', refused  # Refused by policy or by the fence; never dispatched either way.
    with service.store.connection() as db:
        assert backups.fenced(db, 'alpha-vps', 'crm-alpha') == 'alpha-spare', 'The old server stays fenced'
        sent = db.execute('SELECT count(*) FROM commands WHERE server=? AND project=? AND created >= ?',
                          ('alpha-vps', 'crm-alpha', fenced_from)).fetchone()[0]
    assert sent == 0, f'{sent} command(s) for crm-alpha reached the fenced server'
    agents['alpha-vps'].halt.set()
    print(f'   {before} customer rows and the document recovered on alpha-spare (staged, outbound off); the online old '
          'server was fenced first: no command reached it and its NAS password no longer works; backups continue from the new server')

    step('Storage monitoring and the audit trail')
    usage = backups.refresh_usage(service, force=True)
    sizes = usage['repositories']
    assert sizes.get(alpha_user, 0) > 0 and sizes.get(beta_user, 0) > 0
    overview = request('backups')
    assert overview['configured'] and len(overview['repositories']) == 2 and overview['controller']['latest']
    assert service.store.verify_journal()[1] is None
    print(f'   NAS {usage["free"] // 2 ** 30} GiB free; repositories: '
          + ', '.join(f'{user} {size // 1024} KiB' for user, size in sizes.items()) + '; journal chain verified')
    print('\nPhase 4 backup and disaster recovery acceptance passed.')


if __name__ == '__main__':
    phase3.disposable_host()
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory).resolve())
