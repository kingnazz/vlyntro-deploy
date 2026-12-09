"""Phase 8: what a reviewed repository application needs besides its web process.

A repository declares it in ``vlyntro.json`` in its application directory. Deploy reads that file from GitHub at the exact
reviewed commit, next to ``package.json``, so it is bound to the same evidence as the image. The approved release workflow
is not involved and does not change, so approved repositories do not drift.

The file can only ask for things Deploy already knows how to run safely:

- ``database``: PostgreSQL, by major version. Deploy chooses the pinned image, the database name, the user and a
  generated password. The application receives ``DATABASE_URL``; the database is never published on a port.
- ``migrate``: the command that migrates the schema, run from the application's own image as an explicit, limited,
  one-off step before the new release starts. Required with a database.
- ``worker``: a background process from the same image, read-only and limited, started only once the release is live.
- ``volumes``: named data volumes mounted under ``/data``. They are backed up with the database and never removed by
  an update.
- ``env``: the names of runtime settings the operator supplies after deployment. Values never come from the repository.

Anything else is refused with a reason.
"""
import json
import re

import package
import runtime
from control import ControlError

SCHEMA = 'vlyntro.app/v1'
FILE = 'vlyntro.json'
MAX_BYTES = 16 * 1024
MAX_ARGS = 32
MAX_ENV = 40
VOLUME_PATH = re.compile(r'/data(?:/[A-Za-z0-9_][A-Za-z0-9._-]{0,63}){0,4}')
LABEL = re.compile(r'[^<>&\x00-\x1f]{1,80}')
ARG = re.compile(r'[^{}\x00-\x1f]{1,512}')
BUILD_TIME = ('NEXT_PUBLIC_', 'VITE_')
TOP = {'schema', 'database', 'migrate', 'worker', 'volumes', 'env'}
# Profiles that run a server process of their own (repositories.FRAMEWORKS). A static site has none.
SERVER_FRAMEWORKS = ('nextjs', 'node')


def fail(message):
    raise ControlError(f'{FILE}: {message}')


def command(value, field):
    if not (isinstance(value, list) and 0 < len(value) <= MAX_ARGS and all(isinstance(item, str) and ARG.fullmatch(item)
                                                                         for item in value)):
        fail(f'{field}.command must be a list of 1-{MAX_ARGS} arguments without braces or control characters, '
             'for example ["node", "scripts/migrate.js"]')
    return list(value)


def parse(raw):
    """The normalized requirements, or ControlError naming the first problem. ``raw`` is the file's bytes."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_BYTES:
        fail(f'must be at most {MAX_BYTES // 1024} KiB')
    try:
        spec = json.loads(raw)
    except ValueError:
        fail('is not valid JSON')
    if not isinstance(spec, dict):
        fail('must be a JSON object')
    unknown = sorted(set(spec) - TOP)
    if unknown:
        fail('unsupported keys: ' + ', '.join(unknown))
    if spec.get('schema') != SCHEMA:
        fail(f'schema must be "{SCHEMA}"')
    out = {'schema': SCHEMA, 'database': None, 'migrate': None, 'worker': None, 'volumes': {}, 'env': {}}

    database = spec.get('database')
    if database is not None:
        if not isinstance(database, dict) or set(database) - {'engine', 'version'} or database.get('engine') != 'postgres':
            fail('database must be {"engine": "postgres", "version": "17"}')
        version = str(database.get('version', ''))
        if version not in package.POSTGRES:
            fail('database.version must be one of ' + ', '.join(sorted(package.POSTGRES)))
        out['database'] = {'engine': 'postgres', 'version': version}

    migrate = spec.get('migrate')
    if migrate is not None:
        if not isinstance(migrate, dict) or set(migrate) - {'command', 'timeout'}:
            fail('migrate must be {"command": [...], "timeout": 600}')
        timeout = migrate.get('timeout', 600)
        if type(timeout) is not int or not 10 <= timeout <= 3600:
            fail('migrate.timeout must be 10-3600 seconds')
        out['migrate'] = {'command': command(migrate.get('command'), 'migrate'), 'timeout': timeout}
    if bool(out['database']) != bool(out['migrate']):
        fail('a database needs a migrate command, and a migrate command needs a database. '
             'Use a command that exits 0 when there is nothing to migrate.')

    worker = spec.get('worker')
    if worker is not None:
        if not isinstance(worker, dict) or set(worker) - {'command'}:
            fail('worker must be {"command": [...]}')
        out['worker'] = {'command': command(worker.get('command'), 'worker')}

    volumes = spec.get('volumes', {})
    if not isinstance(volumes, dict) or len(volumes) > package.MAX_REVIEWED_VOLUMES:
        fail(f'volumes maps up to {package.MAX_REVIEWED_VOLUMES} names to paths under /data')
    paths = set()
    for name, path in volumes.items():
        if not package.KEY.fullmatch(name) or name in ('database', 'vlyntro-transfer'):
            fail(f'volume name {name!r} must be a short lowercase key')
        if not isinstance(path, str) or not VOLUME_PATH.fullmatch(path) or '..' in path.split('/'):
            fail(f'volume {name} must be mounted at /data or below, for example /data/uploads')
        if any(path == other or path.startswith(other + '/') or other.startswith(path + '/') for other in paths):
            fail(f'volume {name} overlaps another volume')
        paths.add(path)
        out['volumes'][name] = path

    env = spec.get('env', {})
    if not isinstance(env, dict) or len(env) > MAX_ENV:
        fail(f'env lists up to {MAX_ENV} runtime setting names')
    for name, entry in env.items():
        if not package.ENV_NAME.fullmatch(name) or runtime.reserved_env(name) or name == 'DATABASE_URL':
            fail(f'{name} cannot be a runtime setting')
        if name.startswith(BUILD_TIME):
            fail(f'{name} is built into the browser bundle; set it in the Mac Studio build, not at runtime')
        if not isinstance(entry, dict) or set(entry) - {'label', 'required', 'secret'}:
            fail(f'env.{name} may have label, required and secret')
        label = entry.get('label', name)
        if not isinstance(label, str) or not LABEL.fullmatch(label):
            fail(f'env.{name}.label must be short plain text')
        if type(entry.get('required', False)) is not bool or type(entry.get('secret', True)) is not bool:
            fail(f'env.{name}: required and secret are true or false')
        out['env'][name] = {'label': label, 'required': entry.get('required', False), 'secret': entry.get('secret', True)}
    return out


def stateful(spec):
    return bool(spec and (spec['database'] or spec['volumes'] or spec['worker']))


def apply(manifest, spec, framework):
    """The release manifest with the declared requirements added, validated as a whole and as a reviewed shape."""
    if not spec:
        return manifest
    if framework not in SERVER_FRAMEWORKS and (stateful(spec) or spec['env']):
        fail('a static site has no server process, so it cannot have a database, worker, volumes or runtime settings')
    out = json.loads(json.dumps(manifest))
    web = out['services']['web']
    for name, entry in spec['env'].items():
        out['env'][name] = {'supply': True, 'label': entry['label'], 'required': entry['required'], 'secret': entry['secret'],
                            'profiles': ['demo', 'production']}
    if spec['volumes']:
        out['volumes'] = {name: {'class': 'customer'} for name in spec['volumes']}
        web['volumes'] = dict(spec['volumes'])
    if spec['worker']:
        out['services']['worker'] = {'image': 'web', 'command': spec['worker']['command'], 'read_only': True,
                                     'singleton': True, 'healthcheck': ['NONE'], 'resources': web['resources'],
                                     **({'volumes': dict(spec['volumes'])} if spec['volumes'] else {})}
    if spec['database']:
        out['database'] = {'engine': 'postgres', 'image': package.POSTGRES[spec['database']['version']],
                           **package.REVIEWED_DATABASE}
        out['env']['DATABASE_URL'] = {'value': '{db.url}'}
        out['jobs'] = {'migrate': {'image': 'web', 'command': spec['migrate']['command'], 'timeout': spec['migrate']['timeout']}}
    try:
        return package.check_reviewed(package.validate(out))
    except ControlError as error:
        fail(str(error))


def summary(manifest):
    """What a reviewed release keeps and runs, for review and promotion pages. Read from the manifest, not the file."""
    database = manifest.get('database')
    return {'database': f'PostgreSQL {package.postgres_version(database["image"])}' if database else '',
            'migrate': ' '.join(manifest['jobs']['migrate']['command']) if 'migrate' in manifest.get('jobs', {}) else '',
            'worker': ' '.join(manifest['services']['worker']['command']) if 'worker' in manifest['services'] else '',
            'volumes': {name: path for name, path in manifest['services']['web'].get('volumes', {}).items()},
            'stateful': bool(database or manifest.get('volumes') or 'worker' in manifest['services'])}
