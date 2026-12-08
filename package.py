"""Portable application packages: manifest validation and agent-side Compose rendering.

A package is a CRM's deployable contract, kept in the application's own
repository (``vlyntro-package.json``) and published by its CI with image
digests. It never names a server, provider or domain: those belong to the
instance Deploy creates from it. The agent renders Compose from the manifest
with fixed security defaults, so a manifest cannot request privileged
containers, host mounts, host networking, extra capabilities or the Docker
socket. See docs/phase-3/package-contract.md.
"""
import hashlib
import json
import re
import secrets

import runtime
from control import ControlError

SCHEMA = 'vlyntro.package/v1'
SLUG = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?')
REPOSITORY_PACKAGE = re.compile(r'repo-[0-9a-f]{24}')
KEY = re.compile(r'[a-z][a-z0-9_-]{0,31}')
ENV_NAME = re.compile(r'[A-Z][A-Z0-9_]{0,63}')
PATH = re.compile(r'/[A-Za-z0-9._/-]{0,200}')
HOSTNAME = re.compile(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
DIGEST_IMAGE = runtime.PINNED_IMAGE
PROFILES = ('demo', 'production')
CATEGORIES = ('crm', 'website', 'app')
# Scale applied to a package's default limits; the operator can still set exact limits under Resources.
SIZES = {'small': 0.5, 'standard': 1.0, 'large': 2.0}
DATA_CLASSES = ('customer', 'configuration', 'cache')
JOBS = ('migrate', 'seed-demo', 'create-login', 'export', 'import', 'verify')
# Phase 8: the PostgreSQL images a reviewed repository application may run. Deploy chooses and pins them; a repository
# only names a major version in vlyntro.json, so its build can never choose the database image.
POSTGRES = {
    '16': 'postgres:16-alpine@sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf',
    '17': 'postgres:17-alpine@sha256:cc4e2396139bef278ab10859a6c70354cdf388d845381a01ca0aadce12f104c0',
}
REVIEWED_DATABASE = {'name': 'app', 'user': 'app'}
# Per-size defaults for a repository application's database and its one-off migration container.
DATABASE_LIMITS = {'cpus': 0.5, 'cpu_shares': None, 'mem_limit': 512 * 1024 ** 2, 'mem_reservation': None, 'pids_limit': 256}
JOB_LIMITS = {'cpus': 0.5, 'mem_limit': 512 * 1024 ** 2, 'pids_limit': 256}
DATA_ROOT = '/data'
MAX_REVIEWED_VOLUMES = 4
GENERATORS = {'hex32': lambda: secrets.token_hex(32), 'hex16': lambda: secrets.token_hex(16),
              'base64-32': lambda: secrets.token_urlsafe(32), 'password': lambda: secrets.token_urlsafe(18)}
PLACEHOLDER = re.compile(r'\{([a-z][a-z0-9_.]*)\}')
FIXED_PLACEHOLDERS = {'url', 'hostname', 'profile', 'project', 'outbound', 'modules',
                      'db.url', 'db.password', 'db.user', 'db.name', 'db.host'}
LOGIN_PLACEHOLDERS = {'login.email', 'login.password'}
# Placeholders that may appear in a job's argv: never secrets, which travel only in its environment.
ARGV_PLACEHOLDERS = {'url', 'hostname', 'profile', 'project', 'modules', 'login.email'}
SAFE_VALUE = re.compile(r"[^'\n\r\x00]{0,2048}")
LIMIT_FIELDS = ('cpus', 'cpu_shares', 'mem_limit', 'mem_reservation', 'pids_limit')


def fail(message):
    raise ControlError('Package manifest: ' + message)


def check(condition, message):
    if not condition:
        fail(message)


def argv(value, field):
    check(value is None or (isinstance(value, list) and 0 < len(value) <= 32
                            and all(isinstance(item, str) and 0 < len(item) <= 512 and '\x00' not in item for item in value)),
          f'{field} must be a list of argument strings (no shell)')
    return value


def limits(value, field):
    import resources
    check(isinstance(value, dict) and not set(value) - set(LIMIT_FIELDS), f'{field} has unknown limit keys')
    spec = {key: None for key in LIMIT_FIELDS}
    for key, item in value.items():
        spec[key] = resources.parse_memory(item) if key.startswith('mem') else item
    return resources.validate({'x': spec}, ['x'], 64, 1024 ** 4)['x']


def validate(manifest):
    """Return a normalized manifest or raise ControlError. Unknown keys are refused."""
    check(isinstance(manifest, dict), 'must be a JSON object')
    manifest = json.loads(json.dumps(manifest))

    def known(placeholder, base):
        roles = (manifest.get('public') or {}).get('roles') or []
        return (placeholder in base
                or (placeholder.startswith('branding.') and placeholder[9:] in (manifest.get('branding') or {}))
                or (placeholder.startswith('module.') and placeholder[7:] in (manifest.get('modules') or {}))
                or (placeholder.split('.', 1)[0] in ('url', 'hostname') and placeholder.partition('.')[2] in roles))
    allowed = {'schema', 'name', 'title', 'version', 'description', 'source', 'images', 'database', 'services',
               'volumes', 'jobs', 'env', 'branding', 'modules', 'login', 'outbound', 'promotion', 'public', 'category'}
    check(not set(manifest) - allowed, 'unknown top-level keys: ' + ', '.join(sorted(set(manifest) - allowed)))
    check(manifest.get('schema') == SCHEMA, f'schema must be "{SCHEMA}"')
    check(manifest.get('category', 'crm') in CATEGORIES, 'category must be crm, website or app')
    check(isinstance(manifest.get('name'), str) and SLUG.fullmatch(manifest['name']), 'name must be a short lowercase slug')
    check(isinstance(manifest.get('version'), str) and re.fullmatch(r'[0-9A-Za-z][0-9A-Za-z.+-]{0,39}', manifest['version']),
          'version is required')
    check(isinstance(manifest.get('title'), str) and 0 < len(manifest['title']) <= 80, 'title is required')
    source = manifest.get('source', {})
    check(isinstance(source, dict) and not set(source) - {'repository', 'revision', 'workflow'}, 'invalid source')
    if 'repository' in source:
        check(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', str(source['repository'])), 'source.repository must be owner/name')
    if 'revision' in source:
        check(re.fullmatch(r'[a-f0-9]{40}', str(source['revision'])), 'source.revision must be a full commit SHA')
    images = manifest.get('images')
    check(isinstance(images, dict) and 0 < len(images) <= 8, 'images are required')
    for key, image in images.items():
        check(KEY.fullmatch(key) and isinstance(image, str) and DIGEST_IMAGE.fullmatch(image),
              f'image {key} must be pinned by sha256 digest (build in CI, never on the server)')

    database = manifest.get('database')
    if database is not None:
        check(isinstance(database, dict) and database.get('engine') == 'postgres', 'only PostgreSQL databases are supported')
        check(DIGEST_IMAGE.fullmatch(str(database.get('image', ''))), 'database.image must be pinned by digest')
        check(re.fullmatch(r'postgres(?::|@)', database['image'].rsplit('/', 1)[-1][:9] + ':') or 'postgres' in database['image'],
              'database.image must be a PostgreSQL image')
        for key in ('name', 'user'):
            check(re.fullmatch(r'[a-z][a-z0-9_]{0,30}', str(database.get(key, ''))), f'database.{key} is required')

    volumes = manifest.get('volumes', {})
    check(isinstance(volumes, dict) and len(volumes) <= 8, 'invalid volumes')
    for key, volume in volumes.items():
        check(KEY.fullmatch(key) and isinstance(volume, dict) and volume.get('class') in DATA_CLASSES,
              f'volume {key} needs a class: {", ".join(DATA_CLASSES)}')

    services = manifest.get('services')
    check(isinstance(services, dict) and 0 < len(services) <= 8, 'at least one service is required')
    public = manifest.get('public')
    check(isinstance(public, dict) and not set(public) - {'service', 'roles', 'primary'}, 'public must name the served service')
    check(public.get('service') in services, 'public.service must be one of the services')
    roles = public.setdefault('roles', ['app'])
    check(isinstance(roles, list) and 0 < len(roles) <= 6 and all(isinstance(r, str) and KEY.fullmatch(r) for r in roles),
          'public.roles lists hostname roles such as app, proposals, invoices')
    public.setdefault('primary', roles[0])
    check(public['primary'] in roles, 'public.primary must be one of the roles')
    service_keys = {'image', 'command', 'port', 'health', 'volumes', 'singleton', 'demo', 'tmpfs',
                    'read_only', 'resources', 'healthcheck'}
    for name, service in services.items():
        check(KEY.fullmatch(name) and name not in ('db', 'vlyntro-transfer') and isinstance(service, dict), f'invalid service name {name}')
        check(not set(service) - service_keys, f'service {name} has unsupported keys: ' + ', '.join(sorted(set(service) - service_keys)))
        check(service.get('image') in images, f'service {name} must reference a key in images')
        argv(service.get('command'), f'service {name} command')
        if name == public['service']:
            check(type(service.get('port')) is int and 1 <= service['port'] <= 65535, f'public service {name} needs a port')
            check(PATH.fullmatch(str(service.get('health', ''))), f'public service {name} needs a health path')
        mounts = service.get('volumes', {})
        check(isinstance(mounts, dict) and all(key in volumes and PATH.fullmatch(str(path)) for key, path in mounts.items()),
              f'service {name} mounts must reference declared volumes at absolute paths')
        check(service.get('demo', 'running') in ('running', 'stopped'), f'service {name}: demo must be running or stopped')
        check(all(isinstance(path, str) and PATH.fullmatch(path) for path in service.get('tmpfs', [])), f'service {name}: invalid tmpfs')
        healthcheck = service.get('healthcheck')
        if healthcheck is not None:
            argv(healthcheck, f'service {name} healthcheck')
            check(healthcheck[0] == 'CMD' or healthcheck == ['NONE'],
                  f'service {name}: healthcheck must be ["CMD", ...] or ["NONE"] to disable an inherited image check')
        resources = service.get('resources', {})
        check(isinstance(resources, dict) and not set(resources) - set(PROFILES), f'service {name}: resources are per profile')
        service['resources'] = {profile: limits(value, f'service {name} resources.{profile}') for profile, value in resources.items()}

    jobs = manifest.get('jobs', {})
    check(isinstance(jobs, dict) and not set(jobs) - set(JOBS), 'jobs may only be ' + ', '.join(JOBS))
    for name, job in jobs.items():
        check(isinstance(job, dict) and not set(job) - {'image', 'command', 'env', 'timeout'}, f'job {name} has unsupported keys')
        check(job.get('image') in images, f'job {name} must reference a key in images')
        argv(job.get('command'), f'job {name} command')
        check(isinstance(job.get('env', {}), dict) and all(ENV_NAME.fullmatch(k) and not runtime.reserved_env(k) and isinstance(v, str) and SAFE_VALUE.fullmatch(v)
                                                          for k, v in job.get('env', {}).items()), f'job {name}: invalid env')
        for value in job.get('env', {}).values():
            for placeholder in PLACEHOLDER.findall(value):
                check(known(placeholder, FIXED_PLACEHOLDERS | LOGIN_PLACEHOLDERS), f'job {name}: unknown placeholder {{{placeholder}}}')
        for value in job.get('command') or []:
            for placeholder in PLACEHOLDER.findall(value):
                check(known(placeholder, ARGV_PLACEHOLDERS), f'job {name}: {{{placeholder}}} is not allowed in arguments; '
                                                             'pass secrets through job env')
        check(type(job.get('timeout', 300)) is int and 10 <= job.get('timeout', 300) <= 3600, f'job {name}: timeout 10-3600 s')
    check('migrate' in jobs or database is None, 'a database package needs a migrate job')

    branding = manifest.get('branding', {})
    check(isinstance(branding, dict) and len(branding) <= 12, 'invalid branding')
    for key, field in branding.items():
        check(KEY.fullmatch(key) and isinstance(field, dict) and field.get('type', 'text') in ('text', 'color', 'url', 'email'),
              f'branding.{key} needs a type of text, color, url or email')
        check(isinstance(field.get('label'), str), f'branding.{key} needs a label')
    modules = manifest.get('modules', {})
    check(isinstance(modules, dict) and len(modules) <= 32 and all(KEY.fullmatch(k) and isinstance(v, dict) and isinstance(v.get('label'), str)
                                                                 for k, v in modules.items()), 'invalid modules')

    env = manifest.get('env', {})
    check(isinstance(env, dict) and len(env) <= 80, 'invalid env')
    for name, entry in env.items():
        check(ENV_NAME.fullmatch(name) and isinstance(entry, dict), f'invalid env name {name}')
        check(not runtime.reserved_env(name), f'{name} is reserved for the host and cannot be set by a package')
        sources = [key for key in ('value', 'generate', 'supply') if key in entry]
        check(len(sources) == 1, f'env {name} needs exactly one of value, generate or supply')
        check(not set(entry) - {'value', 'demo', 'generate', 'supply', 'profiles', 'secret', 'label', 'required'},
              f'env {name}: unsupported keys')
        if 'demo' in entry:
            check('value' in entry and isinstance(entry['demo'], str) and SAFE_VALUE.fullmatch(entry['demo'])
                  and not PLACEHOLDER.search(entry['demo']), f'env {name}: demo must be a literal override of value')
        check(set(entry.get('profiles', PROFILES)) <= set(PROFILES), f'env {name}: unknown profile')
        if 'value' in entry:
            check(isinstance(entry['value'], str) and SAFE_VALUE.fullmatch(entry['value']), f'env {name}: invalid value')
            for placeholder in PLACEHOLDER.findall(entry['value']):
                check(placeholder not in LOGIN_PLACEHOLDERS, f'env {name}: login credentials may only be used by jobs')
                check(known(placeholder, FIXED_PLACEHOLDERS), f'env {name}: unknown placeholder {{{placeholder}}}')
        if 'generate' in entry:
            check(entry['generate'] in GENERATORS, f'env {name}: generate must be one of {", ".join(GENERATORS)}')
        if 'supply' in entry:
            check(entry['supply'] is True and isinstance(entry.get('label'), str), f'env {name}: supplied values need a label')
            # A reviewed GitHub release may also take runtime values while it is staged (demo profile, no egress).
            # Every other package keeps operator-supplied values production-only.
            staged = REPOSITORY_PACKAGE.fullmatch(manifest['name']) and entry.get('profiles') == ['demo', 'production']
            check(entry.get('profiles') == ['production'] or staged, f'env {name}: operator-supplied values are production-only')

    login = manifest.get('login', {'mode': 'gate'})
    check(isinstance(login, dict) and login.get('mode') in ('password', 'gate'), 'login.mode must be password or gate')
    if login['mode'] == 'password':
        check(any('{login.password}' in value for job in jobs.values() for value in job.get('env', {}).values()),
              'password login needs a job (create-login or seed-demo) that receives {login.password}')
    outbound = manifest.get('outbound', {})
    check(isinstance(outbound, dict) and not set(outbound) - {'env', 'disabled', 'live'}, 'invalid outbound')
    if outbound:
        check(ENV_NAME.fullmatch(str(outbound.get('env', ''))), 'outbound.env must name the app’s kill-switch variable')
    promotion = manifest.get('promotion', {'modes': ['clean']})
    check(isinstance(promotion, dict) and set(promotion.get('modes', [])) <= {'clean', 'selective'} and 'clean' in promotion.get('modes', []),
          'promotion.modes must include clean')
    if 'selective' in promotion['modes']:
        check({'export', 'import'} <= set(jobs), 'selective promotion needs export and import jobs')
    return {**manifest, 'volumes': volumes, 'jobs': jobs, 'env': env, 'branding': branding, 'modules': modules,
            'login': login, 'outbound': outbound, 'promotion': promotion, 'public': public}


def digest(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def slugify(text, limit=30):
    slug = re.sub(r'[^a-z0-9]+', '-', str(text).lower()).strip('-')[:limit].strip('-')
    return slug or 'customer'


def check_instance(manifest, instance):
    """Validate the per-instance parameters an operator chose."""
    check(instance.get('profile') in PROFILES, 'unknown profile')
    check(re.fullmatch(r'(?:demo|crm|dev|site|app)-[a-z0-9-]{1,40}', str(instance.get('project', ''))), 'invalid project name')
    check(instance.get('size', 'standard') in SIZES, 'size must be small, standard or large')
    branding = instance.get('branding', {})
    check(isinstance(branding, dict) and not set(branding) - set(manifest['branding']), 'unknown branding field')
    for key, value in branding.items():
        kind = manifest['branding'][key].get('type', 'text')
        check(isinstance(value, str) and len(value) <= 200 and SAFE_VALUE.fullmatch(value) and '{' not in value,
              f'{manifest["branding"][key]["label"]} is too long or contains unsupported characters')
        if kind == 'color':
            check(re.fullmatch(r'#[0-9A-Fa-f]{6}', value), f'{manifest["branding"][key]["label"]} must be a hex colour such as #2A6F4E')
        if kind == 'url' and value:
            check(re.fullmatch(r'https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9._~/%-]*)?', value), f'{manifest["branding"][key]["label"]} must be an https URL')
        if kind == 'email' and value:
            check(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value), f'{manifest["branding"][key]["label"]} must be an email address')
    modules = instance.get('modules', [])
    check(isinstance(modules, list) and set(modules) <= set(manifest['modules']), 'unknown module')
    hostnames = instance.get('hostnames', {})
    check(isinstance(hostnames, dict) and set(hostnames) <= set(manifest['public']['roles']), 'unknown hostname role')
    check(all(isinstance(d, str) and HOSTNAME.fullmatch(d) for d in hostnames.values()), 'hostnames must be lowercase domain names')
    check(len(set(hostnames.values())) == len(hostnames), 'each hostname role needs its own hostname')
    check(instance.get('outbound', 'disabled') in ('disabled', 'live'), 'outbound must be disabled or live')
    check(instance['profile'] == 'production' or instance.get('outbound', 'disabled') == 'disabled',
          'outbound delivery is never enabled for demos')
    check(instance.get('activation', 'active') in ('active', 'staged'), 'invalid activation')
    if 'repository_stage' in instance:
        check(instance['repository_stage'] is True and instance['profile'] == 'demo',
              'repository staging requires the isolated demo profile')
    if 'repository_release' in instance:
        # Phase 7: a reviewed repository release promoted to production. Never gated, never combined with staging.
        check(instance['repository_release'] is True and instance['profile'] == 'production'
              and 'repository_stage' not in instance, 'a repository release runs only on the production profile')
    return instance


def postgres_version(image):
    """The major version of a Deploy-pinned PostgreSQL image, or '' for any other image."""
    return next((version for version, pinned in POSTGRES.items() if pinned == image), '')


def check_reviewed(manifest):
    """The only shapes a reviewed repository release may take, checked by the controller when it reads the release and
    again by the agent before it provisions or updates one: a read-only web process, optionally a read-only background
    worker from the same image, a Deploy-pinned PostgreSQL database with its migration job, and data volumes under /data.
    Everything has CPU, memory and process limits. Nothing is published: the database is on the project's internal network."""
    services, public = manifest['services'], manifest['public']
    check(set(manifest['images']) == {'web'} and 'web' in services and set(services) <= {'web', 'worker'},
          'A repository release runs one image as a web service and, optionally, a worker')
    check(public == {'service': 'web', 'roles': ['app', 'custom'], 'primary': 'app'}, 'A repository release serves its web service')
    check(manifest.get('category') == 'app' and not manifest['branding'] and not manifest['modules'] and not manifest['outbound']
          and manifest['login']['mode'] == 'gate', 'A repository release is a plain application package')
    volumes = manifest['volumes']
    check(len(volumes) <= MAX_REVIEWED_VOLUMES and all(volume == {'class': 'customer'} for volume in volumes.values()),
          f'A repository release may keep at most {MAX_REVIEWED_VOLUMES} customer data volumes')
    for name, service in services.items():
        limits = service.get('resources', {}).get('demo', {})
        check(service.get('image') == 'web' and service.get('read_only') is True and not service.get('tmpfs')
              and all(limits.get(key) for key in ('mem_limit', 'cpus', 'pids_limit')),
              f'The {name} service needs a read-only root and CPU, memory and process limits')
        mounts = service.get('volumes', {})
        check(all(path == DATA_ROOT or path.startswith(DATA_ROOT + '/') for path in mounts.values())
              and len(set(mounts.values())) == len(mounts), f'The {name} service may mount data volumes only under {DATA_ROOT}')
        if name == 'web':
            check(service.get('healthcheck') and service['healthcheck'][0] == 'CMD' and not service.get('singleton'),
                  'The web service needs a health check')
        else:
            check(service.get('healthcheck') == ['NONE'] and service.get('singleton') is True and not service.get('port')
                  and service.get('command'), 'The worker runs its own command once per application and is never served')
    database = manifest.get('database')
    if database is None:
        check(not manifest['jobs'] and 'DATABASE_URL' not in manifest['env'], 'A migration job needs a declared database')
        return manifest
    check(postgres_version(database.get('image')) and {key: database.get(key) for key in REVIEWED_DATABASE} == REVIEWED_DATABASE,
          'The database must be one of the PostgreSQL versions Deploy supports')
    check(set(manifest['jobs']) == {'migrate'} and manifest['jobs']['migrate'].get('image') == 'web'
          and not manifest['jobs']['migrate'].get('env'), 'A database release needs exactly one migration job from its own image')
    check(manifest['env'].get('DATABASE_URL') == {'value': '{db.url}'}, 'The database connection is given as DATABASE_URL')
    return manifest


def compatible(current, updated):
    """What an update of a reviewed repository application may not change: it never drops a database or a data volume,
    and it never changes the PostgreSQL major version (a major upgrade needs a dump and restore, which is not automated)."""
    before, after = current.get('database'), updated.get('database')
    if before:
        check(after is not None, 'This update would remove the application’s database. Keep the database in vlyntro.json.')
        check(postgres_version(after['image']) == postgres_version(before['image']),
              f'PostgreSQL {postgres_version(before["image"])} cannot change to {postgres_version(after["image"])} in an update. '
              'Major upgrades need a dump and restore, which Deploy does not automate.')
    missing = sorted(set(current.get('volumes', {})) - set(updated.get('volumes', {})))
    check(not missing, 'This update would orphan data volumes: ' + ', '.join(missing))
    return updated


def reviewed_build(instance):
    """Repository builds come from the Mac Studio as linux/amd64 images, staged or released."""
    return bool(instance.get('repository_stage') or instance.get('repository_release'))


def substitute(template, values):
    return PLACEHOLDER.sub(lambda match: values.get(match[1], ''), template)


def placeholder_values(manifest, instance, generated, login=None):
    profile = instance['profile']
    database = manifest.get('database')
    values = {'profile': profile, 'project': instance['project'],
              'modules': ','.join(sorted(instance.get('modules', []))),
              'login.email': (login or {}).get('email', ''), 'login.password': (login or {}).get('password', '')}
    hostnames = instance.get('hostnames', {})
    primary = hostnames.get(manifest['public']['primary'], '')
    values.update(url=f'https://{primary}' if primary else '', hostname=primary)
    for role in manifest['public']['roles']:
        values[f'url.{role}'] = f'https://{hostnames[role]}' if hostnames.get(role) else ''
        values[f'hostname.{role}'] = hostnames.get(role, '')
    outbound = instance.get('outbound', 'disabled')
    values['outbound'] = manifest['outbound'].get(outbound, outbound) if manifest['outbound'] else outbound
    if database:
        password = generated.setdefault('__db_password', GENERATORS['hex32']())
        values.update({'db.user': database['user'], 'db.name': database['name'], 'db.host': 'db', 'db.password': password,
                       'db.url': f'postgresql://{database["user"]}:{password}@db:5432/{database["name"]}'})
    values.update({f'branding.{key}': value for key, value in instance.get('branding', {}).items()})
    for key in manifest['modules']:
        values[f'module.{key}'] = 'true' if key in instance.get('modules', []) else 'false'
    return values


def environment(manifest, instance, generated, supplied):
    """Resolve the long-lived app environment. Generated secrets persist across re-renders."""
    profile = instance['profile']
    values = placeholder_values(manifest, instance, generated)
    env = {}
    for name, entry in manifest['env'].items():
        if profile not in entry.get('profiles', PROFILES):
            continue
        if 'value' in entry:
            env[name] = entry['demo'] if profile == 'demo' and 'demo' in entry else substitute(entry['value'], values)
        elif 'generate' in entry:
            env[name] = generated.setdefault(name, GENERATORS[entry['generate']]())
        elif name in supplied:
            env[name] = supplied[name]
    if manifest['outbound']:
        env[manifest['outbound']['env']] = values['outbound']
    for name, value in env.items():
        check(SAFE_VALUE.fullmatch(value), f'value for {name} contains unsupported characters')
    return env


def database_env(manifest, generated):
    database = manifest['database']
    password = generated.setdefault('__db_password', GENERATORS['hex32']())
    # The value may come back from a recovery point; it is only ever a generated hex secret.
    check(isinstance(password, str) and re.fullmatch(r'[0-9a-f]{32,128}', password), 'the stored database password is invalid')
    return {'POSTGRES_USER': database['user'], 'POSTGRES_DB': database['name'], 'POSTGRES_PASSWORD': password}


def job_invocation(manifest, instance, generated, name, login=None):
    """Argv and one-off environment for a job. Login secrets exist only for the run."""
    job = manifest['jobs'][name]
    values = placeholder_values(manifest, instance, generated, login)
    command = [substitute(item, {key: value for key, value in values.items() if key in ARGV_PLACEHOLDERS or key.startswith('branding.')})
               for item in job.get('command') or []]
    env = {key: substitute(value, values) for key, value in job.get('env', {}).items()}
    return command, env, job.get('timeout', 300)


def env_file(env):
    """Compose env file with single-quoted literal values (no interpolation)."""
    for name, value in env.items():
        check(re.fullmatch(r'[A-Z_][A-Z0-9_]{0,63}', name) and isinstance(value, str) and SAFE_VALUE.fullmatch(value),
              f'value for {name} contains unsupported characters')
    return ''.join(f"{name}='{value}'\n" for name, value in sorted(env.items()))


def _service(name, image, command, networks, mounts, *, tmpfs=(), read_only=False, healthcheck=None, scale=None,
             env_files=('app.env',), aliases=None, jobs=False, caps=None, shm=None, platform=None, limits=None):
    out = [f'  {name}:\n', f'    image: "{image}"\n']
    if platform:
        out.append(f'    platform: "{platform}"\n')
    if command:
        out.append(f'    command: {json.dumps(command)}\n')
    out.append('    env_file: [' + ', '.join(f'"{item}"' for item in env_files) + ']\n')
    out.append('    networks:\n')
    for network in networks:
        if network == 'edge' and aliases:
            out.append(f'      edge: {{aliases: {json.dumps(aliases)}}}\n')
        else:
            out.append(f'      {network}: {{}}\n')
    if mounts:
        out.append('    volumes: [' + ', '.join(f'"{volume}:{path}"' for volume, path in mounts) + ']\n')
    if tmpfs:
        out.append('    tmpfs: [' + ', '.join(f'"{path}"' for path in tmpfs) + ']\n')
    if read_only:
        out.append('    read_only: true\n')
    if healthcheck == ['NONE']:
        out.append('    healthcheck: {disable: true}\n')
    elif healthcheck:
        out.append(f'    healthcheck: {{test: {json.dumps(healthcheck)}, interval: 15s, timeout: 5s, retries: 4, start_period: 30s}}\n')
    if scale is not None:
        out.append(f'    scale: {scale}\n')
    if jobs:
        out.append('    profiles: ["jobs"]\n')
    else:
        out.append('    restart: unless-stopped\n')
    out += ['    init: true\n', '    cap_drop: [ALL]\n']
    if caps:
        out.append(f'    cap_add: {json.dumps(caps)}\n')
    if shm:
        out.append(f'    shm_size: "{shm}"\n')
    if limits:
        # A one-off job's own limits: compose.resources.yaml covers long-running services only.
        out += [f'    cpus: {limits["cpus"]:g}\n', f'    mem_limit: {limits["mem_limit"]}\n', f'    pids_limit: {limits["pids_limit"]}\n']
    out.append('    security_opt: ["no-new-privileges:true"]\n')
    return out


def render(manifest, instance, edge_network):
    """Compose project for one instance. Security defaults are fixed and not configurable."""
    profile, project = instance['profile'], instance['project']
    staged = instance.get('activation') == 'staged'
    lines = [f'# Managed by Vlyntro Deploy: {manifest["name"]} {manifest["version"]} ({profile}). Do not edit; changes are overwritten.\n',
             f'name: {project}\n', 'services:\n']
    if manifest.get('database'):
        database = manifest['database']
        lines += _service('db', database['image'], None, ('private',), [('database', '/var/lib/postgresql/data')],
                          healthcheck=['CMD', 'pg_isready', '-U', database['user'], '-d', database['name']],
                          env_files=('db.env',), caps=['CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETGID', 'SETUID'], shm='128m')
    for name, service in manifest['services'].items():
        public = name == manifest['public']['service']
        scale = 0 if (profile == 'demo' and service.get('demo') == 'stopped') or (staged and service.get('singleton')) else None
        lines += _service(name, manifest['images'][service['image']], service.get('command'),
                          ('private', 'edge') if public else ('private',), list(service.get('volumes', {}).items()),
                          tmpfs=service.get('tmpfs', ()), read_only=service.get('read_only', False),
                          healthcheck=service.get('healthcheck'), scale=scale,
                          platform='linux/amd64' if reviewed_build(instance) else None,
                          aliases=[f'{project}-{name}'] if public else None)
    shared = list(dict.fromkeys(mount for service in manifest['services'].values() for mount in service.get('volumes', {}).items()))
    for name, job in manifest['jobs'].items():
        lines += _service(f'job-{name}', manifest['images'][job['image']], None, ('private',),
                          shared + [('vlyntro-transfer', '/vlyntro/transfer')], jobs=True,
                          platform='linux/amd64' if reviewed_build(instance) else None,
                          limits=JOB_LIMITS if reviewed_build(instance) else None)
    lines += ['networks:\n', '  private: {internal: true}\n',
              f'  edge: {{external: true, name: "{edge_network}"}}\n', 'volumes:\n']
    names = (['database'] if manifest.get('database') else []) + list(manifest['volumes']) + ['vlyntro-transfer']
    lines += [f'  {name}: {{}}\n' for name in names]
    # Compose interpolates ${...} from the CLI's environment; nothing here relies on it, so every $ is literal.
    return ''.join(lines).replace('$', '$$')


def upstream(manifest, instance):
    service = manifest['public']['service']
    return f'{instance["project"]}-{service}:{manifest["services"][service]["port"]}'
