"""Round-trip a synthetic Compose project on an isolated CI Docker daemon."""
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import executor
import runtime


def local_daemon():
    # Only a local daemon: the system socket, or the runner's own rootless socket. Never a remote context.
    host = os.environ.get('DOCKER_HOST', 'unix:///var/run/docker.sock')
    if not host.startswith('unix://'):
        sys.exit(f'Run this rehearsal against a local Docker daemon, not {host}.')
    return host


DOCKER = ['docker', '--host', local_daemon()]
runtime.DOCKER_SOCKET = DOCKER[2]  # The executor under test uses the same daemon.
PG = 'postgres:17-alpine'
UTILS = 'busybox:1.37'
OPERATOR = 'ci-operator@example.test'


def docker(*args, **options):
    return subprocess.run([*DOCKER, *args], check=True, stdout=subprocess.PIPE,
                          timeout=180, **options).stdout


def ensure_image(image):
    if subprocess.run([*DOCKER, 'image', 'inspect', image], capture_output=True).returncode:
        docker('pull', image)


def database_ready(target):
    # Ask over TCP: the image's init server listens only on the Unix socket and answers ready
    # before POSTGRES_DB exists. Only the final server, started after init, opens TCP.
    for _ in range(45):
        if subprocess.run([*DOCKER, 'exec', target, 'pg_isready', '-h', '127.0.0.1', '-U', 'fixture', '-d', 'fixture'],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return
        time.sleep(1)
    raise AssertionError('PostgreSQL fixture did not become ready')


def run(path):
    suffix = secrets.token_hex(5)
    project = 'deploy-ci-' + suffix
    target = project + '-recovery'
    volume = project + '_uploads'
    scratch_volume = target + '-uploads'
    composefile = path / 'compose.yaml'
    compose = lambda *args: docker(*runtime.command_prefix(project, [str(composefile)]), *args)
    for image in (PG, UTILS):
        ensure_image(image)
    _, image = docker('image', 'inspect', '--format', '{{index .RepoDigests 0}}', UTILS).decode().strip().split('@')
    digest = f'busybox@{image}'
    composefile.write_text(f'''
services:
  app:
    image: {digest}
    command: ["sh", "-c", "echo fixture-ready; exec sleep 3600"]
    restart: unless-stopped
    volumes:
      - uploads:/uploads
  db:
    image: {PG}
    environment:
      POSTGRES_USER: fixture
      POSTGRES_PASSWORD: ci-fixture-only
      POSTGRES_DB: fixture
    volumes:
      - db:/var/lib/postgresql/data
networks:
  default:
    internal: true
volumes:
  uploads:
  db:
''')
    try:
        compose('up', '--detach', '--pull', 'never')
        app_id = runtime.container_id(project, 'app')
        db_id = runtime.container_id(project, 'db')
        database_ready(db_id)
        docker('exec', db_id, 'psql', '-v', 'ON_ERROR_STOP=1', '-U', 'fixture', '-d', 'fixture',
               '-c', "CREATE TABLE recovery_probe(value text NOT NULL); INSERT INTO recovery_probe VALUES ('verified');")
        docker('exec', app_id, 'sh', '-c', "printf 'persistent-fixture' > /uploads/sentinel.txt")
        assert project in runtime.projects(), 'Compose project was not discovered'

        backup_root = path / 'backups'
        backup_root.mkdir()
        resolved = runtime.configuration(project, [str(composefile)])
        rule = {'service': 'app', 'environment': 'development', 'actions': list(executor.ACTIONS),
                'files': [str(composefile)], 'compose_sha256': hashlib.sha256(resolved).hexdigest(),
                'database_service': 'db', 'volumes': [volume], 'archive_image': digest, 'logs': True}
        policy = path / 'policy.json'
        policy.write_text(json.dumps({'projects': {project: rule}}))
        state = executor.Store(path / 'executor.db')
        access = SimpleNamespace(identity=lambda assertion: assertion if assertion == OPERATOR else None,
                                 operators={OPERATOR})
        worker = executor.Executor(state, access, policy, backup_root, operations=True)

        def request(route, **fields):
            return worker.handle({'assertion': OPERATOR, 'route': route, **fields})

        def operation(action, wanted='succeeded'):
            draft = request('review', project=project, action=action)
            request('confirm', id=draft['id'], confirmation=f'{action.upper()} {project}')
            assert worker.run_job()
            job = next(row for row in state.overview()['jobs'] if row['id'] == draft['id'])
            assert job['status'] == wanted, (action, job)
            return job['id']

        assert 'fixture-ready' in request('logs', project=project)
        operation('backup', 'failed')
        operation('stop')
        assert runtime.inspect_container(app_id)[0] == 'exited'
        backup = operation('backup')
        operation('start')
        assert runtime.inspect_container(app_id)[0] == 'running'
        operation('restart')
        operation('redeploy')
        app_id = runtime.container_id(project, 'app')
        archived = operation('archive')
        assert runtime.inspect_container(app_id)[0] == 'exited'
        operation('restore')
        assert runtime.inspect_container(app_id)[0] == 'running'
        assert runtime.container_id(project, 'db') == db_id
        assert not state.overview()['archives']
        assert backup != archived
        print('Docker discovery, logs, start, stop, restart, redeploy, backup, archive and restore passed.', flush=True)

        package = backup_root / archived
        runtime.prove_archive(backup_root, {'backup': archived, 'project': project})
        docker('run', '--detach', '--name', target, '--network', 'none', '--pull', 'never',
               '--tmpfs', '/var/lib/postgresql/data:rw,size=128m', '--env', 'POSTGRES_USER=fixture',
               '--env', 'POSTGRES_PASSWORD=ci-fixture-only', '--env', 'POSTGRES_DB=fixture', PG)
        database_ready(target)
        with (package / 'database.dump').open('rb') as dump:
            docker('exec', '-i', target, 'pg_restore', '--exit-on-error', '--no-owner',
                   '-U', 'fixture', '-d', 'fixture', stdin=dump)
        result = docker('exec', target, 'psql', '-At', '-U', 'fixture', '-d', 'fixture',
                        '-c', 'SELECT value FROM recovery_probe')
        assert result.strip() == b'verified'

        archive = package / f'volume-{volume}.tar'
        with tarfile.open(archive, 'r:') as stream:
            for member in stream:
                assert not member.name.startswith('/') and '..' not in member.name.split('/')
                assert member.isdir() or member.isfile()
        docker('volume', 'create', scratch_volume)
        mount = f'type=volume,src={scratch_volume},dst=/restore,volume-nocopy'
        with archive.open('rb') as stream:
            docker('run', '--rm', '-i', '--network', 'none', '--pull', 'never',
                   '--mount', mount, digest, 'tar', '-C', '/restore', '-xf', '-', stdin=stream)
        actual = docker('run', '--rm', '--network', 'none', '--pull', 'never',
                        '--mount', mount + ',readonly', digest, 'cat', '/restore/sentinel.txt')
        assert actual == b'persistent-fixture'
        print('Restored and verified the PostgreSQL row and persistent file in separate isolated targets.', flush=True)
    finally:
        subprocess.run([*DOCKER, 'container', 'rm', '--force', target], capture_output=True, timeout=30)
        subprocess.run([*DOCKER, 'volume', 'rm', scratch_volume], capture_output=True, timeout=30)
        compose('down', '--volumes', '--timeout', '2')


if __name__ == '__main__':
    hosted = os.getenv('GITHUB_ACTIONS') == 'true' and os.getenv('VLYNTRO_RUNNER_ENVIRONMENT') == 'github-hosted'
    if not hosted and os.getenv('VLYNTRO_DISPOSABLE_DOCKER') != '1':
        sys.exit('Run this rehearsal on a disposable Docker daemon: a GitHub-hosted runner, or set '
                 'VLYNTRO_DISPOSABLE_DOCKER=1 (the Mac Studio worker sets it).')
    with tempfile.TemporaryDirectory() as directory:
        run(Path(directory).resolve())
