"""Agent side of packaged instances: render, provision, route, pause, jobs and teardown.

The root-owned agent policy pre-authorizes one class of projects: those the
agent itself renders from a validated package under ``packages.root`` with
an allowed prefix and images from allowed registries. Provisioning therefore
needs no manual server edits, and the controller still cannot ask for
anything a rendered package cannot express.
"""
import base64
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

import package
import resources
import runtime
import vault
from control import ControlError

PACKAGE_ACTIONS = {'provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'upgrade', 'teardown', 'configure', 'health-check'}
BCRYPT = re.compile(r'\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}')
# The gate user is written into the proxy configuration, so it is held to a strict shape on the agent.
GATE_USER = re.compile(r'[a-z0-9][a-z0-9-]{0,31}')
# Behind an access gate, the header that carries the application's own credential past it (see site()).
UPSTREAM_AUTHORIZATION = 'X-Vlyntro-Upstream-Authorization'
EDGE_PREFIX = 'vlyntro-edge-'
# Project names a server's root-owned policy may allow: CRMs, demos, development copies, websites and applications.
PREFIXES = ('demo-', 'crm-', 'dev-', 'site-', 'app-')
JOB_RESULT_LIMIT = 64 * 1024


def check_section(policy):
    """Validate the optional ``packages`` policy section (called from agent.load_policy)."""
    section = policy.get('packages')
    if section is None:
        return
    if not isinstance(section, dict):
        raise ValueError('packages must be an object')
    root = section.get('root', '')
    if not isinstance(root, str) or not root.startswith('/') or root.rstrip('/') in ('', '/etc', '/root', '/var/lib/docker'):
        raise ValueError('packages.root must be a dedicated absolute directory')
    prefixes = section.setdefault('prefixes', ['demo-', 'crm-'])
    if not prefixes or not all(prefix in PREFIXES for prefix in prefixes):
        raise ValueError('packages.prefixes may contain ' + ', '.join(PREFIXES))
    registries = section.get('registries', [])
    import agent
    if not registries or not all(isinstance(item, str) and agent.REGISTRY.fullmatch(item) for item in registries):
        raise ValueError('packages.registries must list allowed image prefixes such as ghcr.io/owner/')
    actions = section.setdefault('actions', [])
    if set(actions) - (agent.KNOWN_ACTIONS | PACKAGE_ACTIONS):
        raise ValueError('packages.actions has an unknown action')
    caddy = section.get('caddy')
    if caddy is not None and (not isinstance(caddy, dict) or not runtime.NAME.fullmatch(str(caddy.get('container', '')))
                              or not str(caddy.get('sites', '')).startswith('/')):
        raise ValueError('packages.caddy needs a container name and an absolute sites directory')
    if 'repository_stage' in section and (type(section['repository_stage']) is not bool or
                                          section['repository_stage'] and caddy is None):
        raise ValueError('packages.repository_stage must be a boolean and requires Caddy')
    if 'repository_release' in section and (type(section['repository_release']) is not bool or
                                            section['repository_release'] and caddy is None):
        raise ValueError('packages.repository_release must be a boolean and requires Caddy')
    if 'archive_image' in section and not runtime.PINNED_IMAGE.fullmatch(section['archive_image']):
        raise ValueError('packages.archive_image must be pinned by digest')
    if 'health_address' in section:
        import ipaddress
        try:
            ipaddress.ip_address(str(section['health_address']))
        except ValueError as error:
            raise ValueError('packages.health_address must be the IP address the proxy listens on') from error
    if type(section.setdefault('max_projects', 25)) is not int or not 1 <= section['max_projects'] <= 200:
        raise ValueError('packages.max_projects must be 1-200')


# Recovery state: kept in recovery.py, the one module that decides whether a project may start during recovery.

def recovery_state(section, project):
    import recovery
    return recovery.read(section, project)


def guard_recovery(section, project, action):
    import recovery
    recovery.guard(section, project, action)


def app_running(section, project, manifest):
    """Application services (not the database) that are still running."""
    label = f'label=com.docker.compose.project={project}'
    return [name for name in manifest['services']
            if runtime.docker('ps', '--quiet', '--filter', label, '--filter', f'label=com.docker.compose.service={name}', timeout=30).strip()]


def stop_application(section, project, manifest):
    """Stop every application service and prove none runs. Raises if that cannot be shown."""
    compose(section, project, 'stop', '--timeout', '20', *manifest['services'], timeout=180)
    running = app_running(section, project, manifest)
    if running:
        raise ControlError('still running after stop: ' + ', '.join(running))


class Registry:
    """Agent-owned record of the projects it rendered, with their approved fingerprints."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / 'packages.json'

    def load(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self, data):
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)


def project_dir(section, project):
    return Path(section['root']) / project


def files(section, project):
    directory = project_dir(section, project)
    return [str(directory / 'compose.yaml'), str(directory / 'compose.resources.yaml')]


def rules(policy, registry):
    """Synthesize local-policy rules for rendered projects."""
    section = policy.get('packages')
    if not section:
        return {}
    out = {}
    for project, entry in registry.load().items():
        directory = project_dir(section, project)
        try:
            manifest = json.loads((directory / 'package.json').read_text())
            instance = json.loads((directory / 'instance.json').read_text())
        except (OSError, ValueError):
            continue
        volumes = [f'{project}_{name}' for name in manifest.get('volumes', {})]
        services = list(manifest['services']) + (['db'] if manifest.get('database') else [])
        rule = {'environment': 'development' if instance['profile'] == 'demo' else 'production',
                'service': manifest['public']['service'], 'services': services, 'files': files(section, project),
                'compose_fingerprint': entry['fingerprint'], 'actions': list(section['actions']),
                'resources_file': files(section, project)[1], 'logs': True, 'volumes': volumes, 'hot_volumes': volumes,
                'singletons': [name for name, service in manifest['services'].items() if service.get('singleton')],
                'budget': 'Client deployments', 'registries': section['registries'], 'release_services': [],
                'package': {'name': manifest['name'], 'version': manifest['version'], 'profile': instance['profile']}}
        if manifest.get('database'):
            rule['database_service'] = 'db'
        if section.get('archive_image'):
            rule['archive_image'] = section['archive_image']
        out[project] = rule
    return out


def write(path, text, mode=0o640):
    path = Path(path)
    temporary = path.with_name(f'.{path.name}.{secrets.token_hex(4)}')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)  # Explicit: the agent's umask is 077, but the proxy must read site files.
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def opened(agent, sealed, context):
    """Decrypt a value the controller sealed to this agent's encryption key."""
    if not sealed:
        return {}
    plain, _ = vault.open_bytes(base64.b64decode(sealed), agent.identity.box, context=context)
    value = json.loads(plain)
    if not isinstance(value, dict):
        raise ControlError('Sealed value has an unexpected shape')
    return value


def ensure_images(manifest, registries, *, platform=''):
    images = list(manifest['images'].values()) + ([manifest['database']['image']] if manifest.get('database') else [])
    for image in images:
        official = re.fullmatch(r'(?:docker\.io/library/)?postgres:[0-9a-z.-]+@sha256:[a-f0-9]{64}', image)
        if not official and not any(image.startswith(prefix) for prefix in registries):
            raise ControlError(f'{image.split("@")[0]} is not from an approved registry')
        try:
            runtime.docker('image', 'inspect', '--format', '{{.Id}}', image)
        except ControlError:
            runtime.mutate('pull', '--quiet', *(['--platform', platform] if platform else []), image, timeout=600)
        if platform and runtime.docker('image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', image).decode().strip() != platform:
            raise ControlError('The release image does not match the required platform')


def compose(section, project, *args, timeout=180, extra_env=None, limit=1024 * 1024):
    return runtime.docker(*runtime.command_prefix(project, files(section, project)), *args,
                          timeout=timeout, extra_env=extra_env, limit=limit)


def edge(section, project, profile, *, repository_stage=False, repository_release=False):
    """A per-project edge network shared only with the managed proxy. Internal (no egress) for demos.
    A production repository release gets egress, but its edge network must still belong to it and the proxy alone."""
    name = EDGE_PREFIX + project
    try:
        runtime.docker('network', 'inspect', '--format', '{{.Internal}}', name)
    except ControlError:
        args = ['network', 'create', '--label', f'vlyntro.project={project}']
        if profile == 'demo':
            args.append('--internal')
        runtime.mutate(*args, name, timeout=30)
    caddy = section.get('caddy')
    if caddy:
        members = runtime.docker('network', 'inspect', '--format', '{{json .Containers}}', name).decode()
        if repository_stage or repository_release:
            names = {member['Name'] for member in (json.loads(members) or {}).values()}
            owner = runtime.docker('network', 'inspect', '--format', '{{index .Labels "vlyntro.project"}}', name).decode().strip()
            if owner != project or (repository_stage and not internal(name)) or names - {caddy['container']}:
                raise ControlError('The staging edge network is not isolated to this project and its proxy' if repository_stage
                                   else 'The release edge network is not isolated to this project and its proxy')
        else:
            names = members
        if caddy['container'] not in names:
            runtime.mutate('network', 'connect', name, caddy['container'], timeout=30)
    return name


def internal(network):
    return runtime.docker('network', 'inspect', '--format', '{{.Internal}}', network).strip() == b'true'


def run_job(section, project, manifest, instance, generated, name, login=None, extra=None):
    if name not in manifest['jobs']:
        return None
    command, env, timeout = package.job_invocation(manifest, instance, generated, name, login)
    env.update(extra or {})
    flags = [item for key in sorted(env) for item in ('-e', key)]
    output = compose(section, project, 'run', '--rm', '--no-deps', '-T', *flags, f'job-{name}', *command,
                     timeout=timeout, extra_env=env, limit=JOB_RESULT_LIMIT * 16)
    lines = [line for line in output.decode('utf-8', 'replace').splitlines() if line.strip()]
    try:
        result = json.loads(lines[-1]) if lines else {}
    except ValueError:
        result = {}
    return result if isinstance(result, dict) and len(json.dumps(result)) <= JOB_RESULT_LIMIT else {}


def hash_gate(section, password):
    caddy = section.get('caddy')
    if not caddy:
        raise ControlError('This server has no managed proxy for access gates')
    value = runtime.docker('exec', '-i', caddy['container'], 'caddy', 'hash-password',
                           input=password.encode() + b'\n', timeout=30).decode().strip().splitlines()[-1]
    if not BCRYPT.fullmatch(value):
        raise ControlError('The proxy did not return a password hash')
    return value


def new_gate(section, login):
    user = str(login.get('gate_user') or 'demo')
    if not GATE_USER.fullmatch(user):
        raise ControlError('The access gate user name is not allowed')
    return {'user': user, 'hash': hash_gate(section, login['password'])}


def saved_gate(directory):
    """The gate in force for this project, kept on the server so resume and route never drop it."""
    path = directory / 'gate.json'
    if not path.exists():
        return None
    gate = json.loads(path.read_text())
    if not (GATE_USER.fullmatch(str(gate.get('user', ''))) and BCRYPT.fullmatch(str(gate.get('hash', '')))):
        raise ControlError('The stored access gate is invalid; rotate the login to replace it')
    return gate


def save_gate(directory, gate):
    if gate:
        write(directory / 'gate.json', json.dumps(gate), 0o600)
    else:
        (directory / 'gate.json').unlink(missing_ok=True)


def site(project, hostnames, upstream, profile, gate=None, paused=False, *, repository_stage=False):
    names = ', '.join(sorted(set(hostnames.values())))
    if not names or not all(package.HOSTNAME.fullmatch(name) for name in hostnames.values()):
        raise ControlError('A route needs at least one valid hostname')
    if gate and not (GATE_USER.fullmatch(gate['user']) and BCRYPT.fullmatch(gate['hash'])):
        raise ControlError('The access gate is invalid')
    lines = [f'# Managed by Vlyntro Deploy for {project}. Do not edit; changes are overwritten.\n', f'{names} {{\n',
             '\tencode zstd gzip\n', '\theader {\n', '\t\tStrict-Transport-Security "max-age=31536000"\n',
             '\t\tX-Content-Type-Options "nosniff"\n', '\t\t-Server\n']
    if profile == 'demo':
        lines.append('\t\tX-Robots-Tag "noindex, nofollow"\n')
    lines.append('\t}\n')
    if gate:
        lines += ['\tbasic_auth {\n', f'\t\t{gate["user"]} {gate["hash"]}\n', '\t}\n']
    if paused:
        lines.append('\trespond "This workspace is paused. Contact Vlyntro to resume it." 503\n')
    elif repository_stage and not gate:
        raise ControlError('Repository staging requires an access gate')
    elif gate:
        # The gate's credentials stop at the proxy: without UPSTREAM_AUTHORIZATION no Authorization header reaches the
        # application at all. Only a request that passed the gate (basic_auth runs before reverse_proxy) may hand the
        # application its own credential, for example a release upload token, in UPSTREAM_AUTHORIZATION; it arrives
        # as Authorization. Caddy puts the reverse_proxy with a matcher before the one without.
        lines += [f'\t@upstream_credential header {UPSTREAM_AUTHORIZATION} *\n',
                  f'\treverse_proxy @upstream_credential {upstream} {{\n',
                  f'\t\theader_up Authorization {{http.request.header.{UPSTREAM_AUTHORIZATION}}}\n',
                  f'\t\theader_up -{UPSTREAM_AUTHORIZATION}\n', '\t}\n',
                  f'\treverse_proxy {upstream} {{\n', '\t\theader_up -Authorization\n', '\t}\n']
    else:
        lines.append(f'\treverse_proxy {upstream}\n')
    lines.append('}\n')
    return ''.join(lines)


def apply_route(section, project, text):
    caddy = section.get('caddy')
    if not caddy:
        raise ControlError('This server has no managed proxy')
    target = Path(caddy['sites']) / f'{project}.caddy'
    previous = target.read_text() if target.exists() else None
    if text is None:
        target.unlink(missing_ok=True)
    else:
        write(target, text, 0o644)
    container = caddy['container']
    try:
        runtime.docker('exec', container, 'caddy', 'validate', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile',
                       timeout=60)
    except ControlError as error:
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            write(target, previous, 0o644)
        raise ControlError('The proxy rejected the route; the previous route was kept') from error
    runtime.mutate('exec', container, 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile', timeout=60)


def load(section, project):
    directory = project_dir(section, project)
    manifest = package.validate(json.loads((directory / 'package.json').read_text()))
    instance = json.loads((directory / 'instance.json').read_text())
    generated = json.loads((directory / 'generated.json').read_text())
    return directory, manifest, instance, generated


def render_files(agent, section, project, manifest, instance, generated, supplied=None):
    """supplied=None keeps the production values saved at go-live; a dict replaces them."""
    directory = project_dir(section, project)
    stored = directory / 'supplied.json'
    if supplied is None:
        supplied = json.loads(stored.read_text()) if stored.exists() else {}
    elif supplied:
        write(stored, json.dumps(supplied), 0o600)  # Same exposure as app.env, which already holds them.
    env = package.environment(manifest, instance, generated, supplied)
    write(directory / 'generated.json', json.dumps(generated), 0o600)
    write(directory / 'app.env', package.env_file(env), 0o600)
    if manifest.get('database'):
        write(directory / 'db.env', package.env_file(package.database_env(manifest, generated)), 0o600)
    write(directory / 'package.json', json.dumps(manifest, indent=1, sort_keys=True))
    write(directory / 'instance.json', json.dumps({key: value for key, value in instance.items() if key != 'supplied'},
                                                  indent=1, sort_keys=True))
    write(directory / 'compose.yaml', package.render(manifest, instance, EDGE_PREFIX + project))
    overrides = directory / 'compose.resources.yaml'
    scale = package.SIZES.get(instance.get('size', 'standard'), 1.0)
    defaults = {name: scaled(profile_limits(service, instance), scale) for name, service in manifest['services'].items()}
    if manifest.get('database') and package.reviewed_build(instance):
        defaults['db'] = scaled(dict(package.DATABASE_LIMITS), scale)
    defaults = {name: {key: spec.get(key) for key in resources.FIELDS} for name, spec in defaults.items() if spec}
    if not overrides.exists():
        write(overrides, resources.render(defaults))
    elif package.reviewed_build(instance):
        # An update that adds a worker or a database must not run it unlimited: keep the operator's limits for the
        # services that have them and add the package defaults for the rest.
        current = resources.parse_rendered(overrides.read_text())
        missing = {name: spec for name, spec in defaults.items() if name not in current}
        if missing:
            write(overrides, resources.render({**current, **missing}))


def profile_limits(service, instance):
    """The package's limits for this profile. A production repository release that declares only its staging
    limits runs with those, scaled by the chosen size: a release never runs without CPU, memory and process limits."""
    limits = service.get('resources', {})
    if instance.get('repository_release') and not limits.get('production'):
        return limits.get('demo')
    return limits.get(instance['profile'])


def scaled(spec, scale):
    """A package's default limits for the chosen size. Never below 64 MiB of memory or 0.05 CPU."""
    if not spec or scale == 1.0:
        return spec
    out = dict(spec)
    if out.get('mem_limit'):
        out['mem_limit'] = max(64 * 1024 ** 2, int(out['mem_limit'] * scale) // (1024 ** 2) * 1024 ** 2)
    if out.get('mem_reservation'):
        out['mem_reservation'] = min(out.get('mem_limit') or out['mem_reservation'], int(out['mem_reservation'] * scale) // (1024 ** 2) * 1024 ** 2)
    if out.get('cpus'):
        out['cpus'] = max(0.05, round(out['cpus'] * scale, 2))
    return out


def fingerprint(section, project, manifest):
    raw = runtime.configuration(project, files(section, project))
    return runtime.managed_fingerprint(raw, {'release_services': []})


def remember(agent, project, manifest, instance, fingerprint_value):
    data = agent.packages.load()
    data[project] = {'fingerprint': fingerprint_value, 'profile': instance['profile'],
                     'package': f'{manifest["name"]}@{manifest["version"]}', 'digest': package.digest(manifest),
                     'updated': int(time.time())}
    agent.packages.save(data)


STATE = '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'


def start(section, project, manifest, wait=180):
    """Start every service, then wait until each container runs and, where it has a healthcheck, is healthy.

    This is the rule `compose up --wait` applies, checked through the Engine instead: Compose 2.x as packaged by
    Ubuntu 24.04 fails `--wait` for a service whose inherited healthcheck is disabled ("has no healthcheck
    configured"), so a server's Compose version must not decide whether a deployment succeeds.
    """
    compose(section, project, 'up', '--detach', '--no-build', '--pull', 'never', '--remove-orphans', timeout=wait + 60)
    deadline = time.monotonic() + wait
    filters = ('--filter', f'label=com.docker.compose.project={project}', '--filter', 'label=com.docker.compose.oneoff=False')
    while True:
        ids = runtime.docker('ps', '--all', '--quiet', *filters, timeout=30).decode().split()
        states = [line.split() for line in
                  runtime.docker('inspect', '--format', STATE, *ids, timeout=30).decode().splitlines()] if ids else []
        if states and all(state == ['running', 'none'] or state == ['running', 'healthy'] for state in states):
            return
        if any(state[0] in ('exited', 'dead') or state[-1] == 'unhealthy' for state in states):
            raise ControlError('A service stopped or became unhealthy while starting. Check its logs.')
        if time.monotonic() >= deadline:
            raise ControlError('The services did not become healthy in time. Check their logs.')
        time.sleep(2)


def provision(agent, command, rule):
    policy = agent.policy()
    section = policy.get('packages')
    if not section:
        raise ControlError('Packaged instances are not enabled on this server')
    args, project = command['args'], command['project']
    manifest = package.validate(args.get('manifest'))
    instance = package.check_instance(manifest, {**args.get('instance', {}), 'project': project})
    if instance.get('repository_stage') and (section.get('repository_stage') is not True or not section.get('caddy')
                                             or not args.get('gate')):
        raise ControlError('Repository staging is unavailable on this server')
    if instance.get('repository_release') and (section.get('repository_release') is not True or not section.get('caddy')
                                               or args.get('gate') or args.get('restore') or args.get('clone')):
        raise ControlError('Production repository releases are unavailable on this server')
    if package.reviewed_build(instance):
        package.check_reviewed(manifest)  # The controller checked it too; the agent never relies on that alone.
    if not any(project.startswith(prefix) for prefix in section['prefixes']):
        raise ControlError('This project name is not allowed on this server')
    registry = agent.packages.load()
    directory = project_dir(section, project)
    if project in registry or directory.exists():
        raise ControlError('A project with this name already exists on the server')
    if len(registry) >= section['max_projects']:
        raise ControlError('This server has reached its packaged project limit')
    if leftovers(project):
        raise ControlError('Docker still has containers or volumes for this project name. Remove them before reusing it.')
    login = opened(agent, args.get('login'), {'job': command['job'], 'purpose': 'login'})
    supplied = opened(agent, args.get('supplied'), {'job': command['job'], 'purpose': 'supplied'})
    restored = {}
    if args.get('restore'):
        # Recovery: the original secrets come back first, so encrypted application data stays readable.
        import backup_agent
        restored, _ = backup_agent.fetch_meta(agent, command)
    repository_stage = instance.get('repository_stage', False)
    repository_release = instance.get('repository_release', False)
    ensure_images(manifest, section['registries'], **({'platform': 'linux/amd64'} if package.reviewed_build(instance) else {}))
    network = None
    if repository_stage or repository_release:
        # Check ownership before writing project files so failure cannot tear down a foreign network or route.
        if (Path(section['caddy']['sites']) / f'{project}.caddy').exists():
            raise ControlError('A Caddy route already uses this project name')
        network = edge(section, project, instance['profile'], repository_stage=repository_stage,
                       repository_release=repository_release)
    directory.mkdir(mode=0o750, parents=True)
    generated = dict(restored.get('generated.json') or {})
    if args.get('clone'):
        # A development copy never carries production-supplied values (mail keys, webhooks) or the access gate.
        restored.pop('supplied.json', None)
        restored.pop('gate.json', None)
    supplied = supplied or dict(restored.get('supplied.json') or {})
    try:
        render_files(agent, section, project, manifest, instance, generated, supplied)
        network = network or edge(section, project, instance['profile'])
        if instance['profile'] == 'demo' and not internal(network):
            raise ControlError('Demo edge network unexpectedly allows egress')
        approved = fingerprint(section, project, manifest)
        remember(agent, project, manifest, instance, approved)
        if manifest.get('database'):
            compose(section, project, 'up', '--detach', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '120', 'db',
                    timeout=180)
        if restored:
            import backup_agent
            backup_agent.restore_into_new(agent, command, section, project, manifest)
            results = {'restored': str(args.get('restore_snapshot') or 'latest'),
                       'migrate': run_job(section, project, manifest, instance, generated, 'migrate')}
        else:
            results = {'migrate': run_job(section, project, manifest, instance, generated, 'migrate')}
            if instance['profile'] == 'demo' and args.get('sample_data', True):
                results['seed-demo'] = run_job(section, project, manifest, instance, generated, 'seed-demo', login)
            if login and manifest['login']['mode'] == 'password':
                results['create-login'] = run_job(section, project, manifest, instance, generated, 'create-login', login)
        start(section, project, manifest)
        gate = new_gate(section, login) if args.get('gate') and login else (restored.get('gate.json') or None)
        save_gate(directory, gate)
        if section.get('caddy') and instance.get('hostnames'):
            apply_route(section, project, site(project, instance['hostnames'], package.upstream(manifest, instance),
                                               instance['profile'], gate, repository_stage=instance.get('repository_stage', False)))
    except Exception:
        # Leave nothing half-provisioned. If Docker cannot stop it, the registry entry stays so the name is not reused.
        teardown_files(agent, section, project, volumes=True, strict=False)
        raise
    return {'project': project, 'profile': instance['profile'], 'hostnames': instance.get('hostnames', {}),
            'activation': instance.get('activation', 'active'),
            'fingerprint': approved, 'package': f'{manifest["name"]}@{manifest["version"]}', 'jobs': results,
            'egress': 'blocked' if instance['profile'] == 'demo' else 'allowed', 'gate': bool(gate),
            'detail': f'{project} is running {manifest["title"]} {manifest["version"]}'}


def leftovers(project):
    """Containers or volumes Docker still holds under this Compose project name."""
    label = f'label=com.docker.compose.project={project}'
    containers = runtime.docker('ps', '--all', '--quiet', '--filter', label, timeout=30).split()
    volumes = runtime.docker('volume', 'ls', '--quiet', '--filter', label, timeout=30).split()
    return containers + volumes


def teardown_files(agent, section, project, volumes, strict=True):
    """Stop and remove a project. Files and the registry entry go only once Docker confirms the stop,
    so a failed teardown never leaves running containers outside every policy."""
    directory = project_dir(section, project)
    if (directory / 'compose.yaml').exists():
        try:
            # --profile jobs: the transfer volume belongs only to the job services, and down skips inactive profiles.
            compose(section, project, '--profile', 'jobs', 'down', '--remove-orphans', *(['--volumes'] if volumes else []),
                    '--timeout', '20', timeout=120)
        except ControlError as error:
            if strict:
                raise ControlError('Stopping the project failed; nothing was removed. Check the server and try again.') from error
            return False
    if section.get('caddy'):
        try:
            apply_route(section, project, None)
        except ControlError:
            if strict:
                raise
        try:
            runtime.docker('network', 'disconnect', EDGE_PREFIX + project, section['caddy']['container'], timeout=30)
        except ControlError:
            pass  # Already disconnected.
    try:
        runtime.docker('network', 'rm', EDGE_PREFIX + project, timeout=30)
    except ControlError:
        pass  # Already removed.
    if strict and volumes and leftovers(project):
        raise ControlError('Docker still reports containers or volumes for this project; it was kept in the registry')
    shutil.rmtree(directory, ignore_errors=True)
    registry = agent.packages.load()
    registry.pop(project, None)
    agent.packages.save(registry)
    return True


def route(agent, command, rule):
    section = agent.policy()['packages']
    directory, manifest, instance, generated = load(section, command['project'])
    hostnames = command['args'].get('hostnames', instance.get('hostnames', {}))
    rotate = bool(command['args'].get('rotate'))
    instance = package.check_instance(manifest, {**instance, 'hostnames': hostnames})
    if not hostnames and not rotate:
        raise ControlError('A route needs at least one hostname')
    login = opened(agent, command['args'].get('login'), {'job': command['job'], 'purpose': 'login'})
    gate = saved_gate(directory)
    if login and gate:
        gate = new_gate(section, login)  # A rotation keeps the gate on with the new password; it never adds one.
    text = None
    if section.get('caddy') and hostnames:
        text = site(command['project'], hostnames, package.upstream(manifest, instance), instance['profile'], gate,
                    paused=command['args'].get('paused', False), repository_stage=instance.get('repository_stage', False))
        apply_route(section, command['project'], text)  # Validated by the proxy before anything else changes.
    save_gate(directory, gate)
    if rotate and login and manifest['login']['mode'] == 'password':
        run_job(section, command['project'], manifest, instance, generated, 'create-login', login)
    write(directory / 'instance.json', json.dumps(instance, indent=1, sort_keys=True))
    render_files(agent, section, command['project'], manifest, instance, generated)
    remember(agent, command['project'], manifest, instance, fingerprint(section, command['project'], manifest))
    start(section, command['project'], manifest)
    names = ', '.join(sorted(hostnames.values())) or 'no hostname yet'
    return {'hostnames': hostnames, 'detail': ('Login rotated; route ' if rotate else 'Route updated for ') + names}


def suspend(agent, command, rule):
    section = agent.policy()['packages']
    directory, manifest, instance, _ = load(section, command['project'])
    compose(section, command['project'], 'stop', '--timeout', '20', timeout=120)
    if section.get('caddy') and instance.get('hostnames'):
        gate = saved_gate(directory) if instance.get('repository_stage') else None
        apply_route(section, command['project'], site(command['project'], instance['hostnames'], '', instance['profile'], gate, paused=True))
    return {'detail': 'Services stopped; the address shows a paused notice'}


def resume(agent, command, rule):
    section = agent.policy()['packages']
    directory, manifest, instance, _ = load(section, command['project'])
    start(section, command['project'], manifest)
    gate = saved_gate(directory)  # Resuming restores exactly the gate the project had.
    if section.get('caddy') and instance.get('hostnames'):
        apply_route(section, command['project'], site(command['project'], instance['hostnames'],
                                                      package.upstream(manifest, instance), instance['profile'], gate,
                                                      repository_stage=instance.get('repository_stage', False)))
    return {'detail': 'Services started and the route restored'}


def job(agent, command, rule):
    section = agent.policy()['packages']
    name = command['args'].get('name')
    if name not in ('export', 'import', 'verify'):
        raise ControlError('Only export, import and verify jobs can be run on request')
    _, manifest, instance, generated = load(section, command['project'])
    scopes = [scope for scope in command['args'].get('scopes', []) if scope in ('configuration', 'customer')]
    if name in ('export', 'import'):
        prepare_transfer(section, command['project'], clear=name == 'export')
    extra = {'VLYNTRO_SCOPES': ','.join(scopes), 'VLYNTRO_EXCLUDE': 'synthetic',
             'VLYNTRO_DRY_RUN': 'true' if command['args'].get('dry_run') else 'false'}
    result = run_job(section, command['project'], manifest, instance, generated, name, extra=extra)
    if result is None:
        raise ControlError(f'The package has no {name} job')
    if result.get('ok') is not True:
        raise ControlError(f'The {name} job reported a failure')
    return {'job': name, 'output': result, 'detail': f'{name} job completed'}


def go_live(agent, command, rule):
    """Enable outbound delivery and singletons for a production instance. Never for demos."""
    section = agent.policy()['packages']
    directory, manifest, instance, generated = load(section, command['project'])
    if instance['profile'] != 'production':
        raise ControlError('Only production instances can go live')
    supplied = opened(agent, command['args'].get('supplied'), {'job': command['job'], 'purpose': 'supplied'})
    if not supplied and (directory / 'supplied.json').exists():
        supplied = json.loads((directory / 'supplied.json').read_text())  # Kept from go-live or a recovery.
    missing = [name for name, entry in manifest['env'].items()
               if entry.get('supply') and entry.get('required') and name not in supplied]
    if missing:
        raise ControlError('Missing required production values: ' + ', '.join(missing))
    instance = package.check_instance(manifest, {**instance, 'outbound': 'live', 'activation': 'active'})
    render_files(agent, section, command['project'], manifest, instance, generated, supplied)
    remember(agent, command['project'], manifest, instance, fingerprint(section, command['project'], manifest))
    start(section, command['project'], manifest)
    return {'outbound': 'live', 'detail': 'Outbound delivery and background jobs enabled'}


def teardown(agent, command, rule):
    section = agent.policy()['packages']
    if command['args'].get('confirm') != f'DELETE {command["project"]}':
        raise ControlError('Teardown requires the typed project confirmation')
    teardown_files(agent, section, command['project'], volumes=True)
    return {'detail': 'Containers, volumes, network, route and files removed'}


def configure(agent, command, rule):
    """Set or remove the package's declared secret values (``supply`` variables) and restart. Write-only: values
    arrive sealed to this server and are never reported back. The activation is unchanged."""
    section = agent.policy()['packages']
    directory, manifest, instance, generated = load(section, command['project'])
    if command['args'].get('rotate_database') is True:
        return rotate_database(agent, section, command['project'], manifest, instance, generated)
    declared = {name for name, entry in manifest['env'].items() if entry.get('supply')}
    values = opened(agent, command['args'].get('supplied'), {'job': command['job'], 'purpose': 'supplied'}) or {}
    remove = command['args'].get('remove') or []
    if not isinstance(values, dict) or not isinstance(remove, list) or set(values) - declared or set(remove) - declared:
        raise ControlError('Only the variables the package declares can be set')
    for name, value in values.items():
        if not isinstance(value, str) or not package.SAFE_VALUE.fullmatch(value) or len(value) > 4096:
            raise ControlError(f'The value for {name} contains unsupported characters')
    stored = directory / 'supplied.json'
    current = json.loads(stored.read_text()) if stored.exists() else {}
    merged = {key: value for key, value in {**current, **values}.items() if key not in remove}
    if instance['profile'] == 'production' and instance.get('activation', 'active') == 'active':
        missing = [name for name, entry in manifest['env'].items()
                   if entry.get('supply') and entry.get('required') and name not in merged]
        if missing:
            raise ControlError('A live CRM needs these values: ' + ', '.join(missing))
    write(stored, json.dumps(merged), 0o600)
    render_files(agent, section, command['project'], manifest, instance, generated, merged)
    remember(agent, command['project'], manifest, instance, fingerprint(section, command['project'], manifest))
    start(section, command['project'], manifest)
    return {'variables': sorted(merged), 'detail': f'{len(values)} value(s) set, {len(remove)} removed; services restarted'}


# The password is the first line of stdin. It reaches psql only through its environment (\\getenv, psql 15 and later; the
# pinned images are 16 and 17), never an argument a process listing shows, and psql quotes it itself (:'password').
ROTATE_SCRIPT = ('IFS= read -r VLYNTRO_DB_PASSWORD && export VLYNTRO_DB_PASSWORD && '
                 'printf \'%s\\n\' \'\\getenv password VLYNTRO_DB_PASSWORD\' '
                 '"ALTER ROLE :\\"role\\" WITH PASSWORD :\'password\';" | '
                 'psql -X -q -v ON_ERROR_STOP=1 -U "$1" -d "$2" -v role="$1"')


def set_database_password(section, project, manifest, password):
    """ALTER ROLE inside the database container, over its local socket."""
    database = manifest['database']
    runtime.docker(*runtime.command_prefix(project, files(section, project)), 'exec', '-T', 'db', 'sh', '-c', ROTATE_SCRIPT,
                   'sh', database['user'], database['name'], timeout=60, input=password.encode() + b'\n')


def rotate_database(agent, section, project, manifest, instance, generated):
    """New database credentials for a running application: the role's password first, then DATABASE_URL and a restart.
    If the application does not come back, the previous password is put back, so it never stays without a working one."""
    if not manifest.get('database'):
        raise ControlError('This application has no database')
    previous = generated.get('__db_password')
    if not isinstance(previous, str) or not re.fullmatch(r'[0-9a-f]{32,128}', previous):
        raise ControlError('The stored database password is invalid; restore a recovery point instead')
    fresh = package.GENERATORS['hex32']()
    set_database_password(section, project, manifest, fresh)
    try:
        render_files(agent, section, project, manifest, instance, {**generated, '__db_password': fresh})
        remember(agent, project, manifest, instance, fingerprint(section, project, manifest))
        start(section, project, manifest)
    except Exception as error:  # noqa: BLE001 - put the working password back whatever went wrong.
        try:
            set_database_password(section, project, manifest, previous)
            render_files(agent, section, project, manifest, instance, {**generated, '__db_password': previous})
            remember(agent, project, manifest, instance, fingerprint(section, project, manifest))
            start(section, project, manifest)
        except Exception as revert:  # noqa: BLE001
            raise runtime.OutcomeUnknown(f'The new database password did not work ({error}) and the previous one could not be '
                                         f'restored ({revert}). Check the application before changing anything else.') from revert
        raise ControlError(f'The application did not start with new database credentials, so the previous ones were put '
                           f'back and it runs again: {error}') from error
    return {'rotated': True, 'detail': 'Database credentials rotated; the application restarted with the new DATABASE_URL'}


def upgrade(agent, command, rule):
    """Move an instance to another version of its package, by digest. Data and secrets stay; migrations run forward.

    A rollback (``rollback: true``) runs the previous version's images without migrating. If the new version does
    not come up healthy, the previous version's files are put back and started again.
    """
    section = agent.policy()['packages']
    project = command['project']
    directory, current, instance, generated = load(section, project)
    manifest = package.validate(command['args'].get('manifest'))
    if manifest['name'] != current['name']:
        raise ControlError('An update must keep the same package')
    if (manifest.get('source') or {}).get('repository', '').lower() != (current.get('source') or {}).get('repository', '').lower():
        raise ControlError('An update must come from the same source repository')
    if package.digest(manifest) == package.digest(current):
        raise ControlError(f'{project} already runs this version')
    repository_stage = instance.get('repository_stage', False)
    if repository_stage and (section.get('repository_stage') is not True or
                             package.upstream(manifest, instance) != package.upstream(current, instance)):
        # The route is not re-rendered during an update, so a staged release must keep its upstream.
        raise ControlError('A staged repository update must keep the same web service and port')
    if instance.get('repository_release') and (section.get('repository_release') is not True or
                                               package.upstream(manifest, instance) != package.upstream(current, instance)):
        raise ControlError('A production release update must keep the same web service and port')
    if package.reviewed_build(instance):
        package.compatible(current, package.check_reviewed(manifest))
    ensure_images(manifest, section['registries'], **({'platform': 'linux/amd64'} if package.reviewed_build(instance) else {}))
    kept = {key: value for key, value in instance.items()}
    kept['branding'] = {key: value for key, value in instance.get('branding', {}).items() if key in manifest['branding']}
    kept['modules'] = [key for key in instance.get('modules', []) if key in manifest['modules']]
    kept['hostnames'] = {role: host for role, host in instance.get('hostnames', {}).items() if role in manifest['public']['roles']}
    updated = package.check_instance(manifest, kept)
    import hashlib
    import recovery
    names = ('package.json', 'instance.json', 'generated.json', 'compose.yaml', 'compose.resources.yaml', 'app.env', 'db.env')
    previous = {name: (directory / name).read_text() for name in names if (directory / name).exists()}
    digests = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in previous.items()}
    record = {'action': 'upgrade', 'phase': 'prepared', 'job': command['job'], 'from': current['version'], 'to': manifest['version'],
              'files': digests}
    state = {'record': record, 'migration': False}

    def mark(phase):
        state['record'] = {**state['record'], 'phase': phase, 'migration': state['migration']}
        recovery.persist(section, project, state['record'])

    try:
        recovery.persist(section, project, record)
    except ControlError as error:
        if recovery.read(section, project) is not None:
            try:
                recovery._remove(directory / recovery.MARKER)
            except OSError as remove:
                raise runtime.OutcomeUnknown(f'The update did not start, but its recovery record could not be removed ({remove}); '
                                             'the application keeps running and the project stays blocked.') from error
        raise ControlError(f'The update did not start: {error}. Nothing was changed.') from error
    try:
        mark('stopping')
        compose(section, project, 'stop', '--timeout', '20', *current['services'], timeout=180)
        if recovery.observe_services(project, current)['running']:
            raise ControlError('the application is still running before the update')
        mark('rendering')
        render_files(agent, section, project, manifest, updated, generated)
        if manifest.get('database') and not command['args'].get('rollback'):
            state['migration'] = True  # Recorded before the database is touched: from here it may have the new schema.
            mark('migrating')
            compose(section, project, 'up', '--detach', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '120', 'db',
                    timeout=180)
            migrated = run_job(section, project, manifest, updated, generated, 'migrate')
            # A packaged CRM reports {"ok": true}; a repository's own migration command succeeds by its exit status,
            # which run_job already turned into an error when it was not zero.
            if migrated is not None and migrated.get('ok') is not True and not package.reviewed_build(updated):
                raise ControlError('The migration reported a failure')
        mark('starting new')
        start(section, project, manifest)
    except Exception as error:  # noqa: BLE001 - every failure is reconciled from observed state.
        reconcile_upgrade(agent, section, project, directory, current, manifest, instance, generated, previous, digests,
                          state, mark, error)
    recovery.finish(section, project, state['record'], 'updated')
    remember(agent, project, manifest, updated, fingerprint(section, project, manifest))
    return {'package': f'{manifest["name"]}@{manifest["version"]}', 'previous': f'{current["name"]}@{current["version"]}',
            'detail': f'{"Rolled back" if command["args"].get("rollback") else "Updated"} from {current["version"]} to {manifest["version"]}'}


def reconcile_upgrade(agent, section, project, directory, current, attempted, instance, generated, previous, digests, state, mark, error):
    """After a failed update: the previous version starts again only through the recovery gate, and only if no migration
    started and its configuration files are back byte for byte. Otherwise the project ends blocked. Always raises."""
    import hashlib
    import recovery
    safe = instance if instance['profile'] == 'demo' else {**instance, 'outbound': 'disabled', 'activation': 'staged'}
    services = set(current['services']) | set(attempted['services'])
    if 'migrate' in attempted.get('jobs', {}):
        services.add('job-migrate')
    observed = {'services': sorted(services)}

    def stop():
        recovery.stop_services(project, observed)

    def restore_files():
        for name, text in previous.items():
            write(directory / name, text, 0o600 if name in ('generated.json', 'app.env', 'db.env') else 0o640)

    def fail(reason):
        recovery.block(section, project, observed, state['record'], [reason], error, stop_services=stop,
                       render_safe=lambda: (restore_files(), render_files(agent, section, project, current, safe, generated)))

    try:
        mark('reconciling')
    except ControlError:
        pass
    try:
        stop()
    except ControlError:
        pass  # Observed next, never assumed.
    stopped = lambda: not recovery.observe_services(project, observed)['running']
    try:
        if not stopped():
            fail('the application is still running')
    except recovery.Unobservable as unknown:
        fail(f'the application state could not be determined ({unknown})')
    if state['migration']:
        fail(f'the update to {state["record"]["to"]} failed after its migration started, so the database may no longer match '
             f'{current["version"]}; restore the pre-update recovery point or finish the update')
    try:
        restore_files()
    except OSError as write_error:
        fail(f'the previous configuration could not be written back ({write_error})')

    def files_match():
        try:
            return all(hashlib.sha256((directory / name).read_text().encode()).hexdigest() == digest for name, digest in digests.items())
        except OSError as read_error:
            raise recovery.Unobservable(f'the configuration could not be read back ({read_error})') from read_error
    checks = [('the application is stopped', stopped), (f'the {current["version"]} configuration files', files_match),
              ('no migration ran (from the persisted record)', lambda: state['migration'] is False and bool(digests))]
    try:
        verified = recovery.gate(f'version {current["version"]}', checks)
    except recovery.Blocked as unproven:
        fail(str(unproven))
    try:
        mark('starting previous')
        recovery.start(verified, render=restore_files, rendered_matches=files_match,
                       start_services=lambda: start(section, project, current))
    except (recovery.StartFailed, ControlError) as failed:
        fail(f'the previous version {current["version"]} did not start again ({failed})')
    recovery.finish(section, project, state['record'], 'reverted')
    raise ControlError(f'The update failed before any migration and {current["version"]} is running again, its configuration '
                       f'verified: {error}')


def health_check(agent, command, rule):
    """From this server: does each hostname serve HTTPS with a valid certificate, and does the app answer its health
    path? Read-only. A certificate from the server's local CA (test servers) is reported as internal, not public."""
    import http.client
    import socket
    import ssl
    section = agent.policy()['packages']
    directory, manifest, instance, _ = load(section, command['project'])
    path = manifest['services'][manifest['public']['service']]['health']
    address = section.get('health_address') or '127.0.0.1'
    gated = saved_gate(directory) is not None
    repository_stage = instance.get('repository_stage', False)
    authorization = ''
    if repository_stage:
        login = opened(agent, command['args'].get('repository_probe'),
                       {'job': command['job'], 'purpose': 'repository-probe'})
        if not gated or not login:
            raise ControlError('A staging health check needs its encrypted access credential')
        import base64
        authorization = 'Basic ' + base64.b64encode(f'{login["gate_user"]}:{login["password"]}'.encode()).decode()

    def probe(target, context, headers):
        with socket.create_connection((address, 443), timeout=10) as raw, \
                context.wrap_socket(raw, server_hostname=target) as secure:
            connection = http.client.HTTPConnection(target, timeout=10)
            connection.sock = secure
            connection.request('GET', path, headers={'Host': target, 'User-Agent': 'vlyntro-agent-health', **headers})
            with connection.getresponse() as response:
                return response.status, response.getheader('X-Robots-Tag', '')

    local_ca = None
    results = {}
    for host in sorted(set(instance.get('hostnames', {}).values()))[:8]:
        outcome = {'certificate': 'invalid', 'status': 0}
        for trust in ('public', 'internal'):
            context = ssl.create_default_context()
            if trust == 'internal':
                if local_ca is None:
                    try:
                        local_ca = runtime.docker('exec', section['caddy']['container'], 'cat',
                                                  '/data/caddy/pki/authorities/local/root.crt', timeout=20).decode()
                    except (ControlError, KeyError):
                        local_ca = ''
                if not local_ca:
                    break
                context = ssl.create_default_context(cadata=local_ca)
            try:
                status, _ = probe(host, context, {})
                outcome = {'certificate': trust, 'status': status}
                if repository_stage and status == 401:
                    status, robots = probe(host, context, {'Authorization': authorization})
                    outcome.update(status=status, verified=status == 200 and 'noindex' in robots.lower())
                break
            except ssl.SSLError:
                continue
            except OSError as error:
                outcome = {'certificate': 'unreachable', 'status': 0, 'error': type(error).__name__}
                break
        status = outcome['status']
        outcome['healthy'] = outcome.get('verified', False) if repository_stage else (
            outcome['certificate'] in ('public', 'internal') and (200 <= status < 400 or (gated and status == 401)))
        results[host] = outcome
    healthy = bool(results) and all(item['healthy'] for item in results.values())
    return {'hosts': results, 'healthy': healthy,
            'detail': ', '.join(f'{host}: {"healthy" if item["healthy"] else item["certificate"] + " " + str(item["status"] or "")}'.strip()
                                for host, item in results.items()) or 'No hostname to check'}


ACTIONS = {'provision': provision, 'route': route, 'suspend': suspend, 'resume': resume, 'job': job,
           'go-live': go_live, 'teardown': teardown, 'configure': configure, 'upgrade': upgrade, 'health-check': health_check}


# Volume transfer -----------------------------------------------------------

HELPER_FLAGS = ('--rm', '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                '--cap-add', 'DAC_OVERRIDE', '--cap-add', 'CHOWN', '--cap-add', 'FOWNER',
                '--security-opt', 'no-new-privileges', '--memory', '128m', '--cpus', '0.5', '--pids-limit', '32')
MAX_TRANSFER = 4 * 1024 ** 3


def helper_image(section):
    image = section.get('archive_image', '')
    if not runtime.PINNED_IMAGE.fullmatch(image):
        raise ControlError('Volume transfers need a reviewed, digest-pinned archive image on this server')
    return image


def volume_name(project, manifest, volume):
    if volume != 'vlyntro-transfer' and volume not in manifest['volumes']:
        raise ControlError('Unknown volume for this package')
    return f'{project}_{volume}'


def file_manifest(section, name, mode='readonly'):
    output = runtime.docker('run', *HELPER_FLAGS, '--mount', f'type=volume,src={name},dst=/data,{mode}',
                            '--entrypoint', '/bin/sh', helper_image(section), '-c',
                            'cd /data && find . -type f -exec sha256sum {} + | sort -k2', timeout=300, limit=16 * 1024 * 1024)
    files = {}
    for line in output.decode().splitlines():
        digest, _, path = line.partition('  ')
        if re.fullmatch(r'[a-f0-9]{64}', digest) and path.startswith('./') and '\n' not in path:
            files[path[2:]] = digest
    return files


def pack(section, project, manifest, volume, destination):
    """Write a tar of one volume to ``destination`` and return its file manifest."""
    name = volume_name(project, manifest, volume)
    files = file_manifest(section, name)
    with open(destination, 'xb') as stream:
        runtime.docker('run', *HELPER_FLAGS, '--mount', f'type=volume,src={name},dst=/data,readonly',
                       '--entrypoint', '/bin/tar', helper_image(section), '-C', '/data', '-cf', '-', '.',
                       timeout=1800, output=stream, limit=MAX_TRANSFER)
    return files


def unpack(section, project, manifest, volume, source, expected):
    """Extract into a volume, then prove every file matches the source manifest."""
    name = volume_name(project, manifest, volume)
    try:
        runtime.docker('volume', 'inspect', name)
    except ControlError:
        runtime.mutate('volume', 'create', '--label', f'com.docker.compose.project={project}',
                       '--label', f'com.docker.compose.volume={volume}', name, timeout=30)
    import tarfile
    with tarfile.open(source, 'r:') as archive:
        for member in archive:
            if member.name.startswith('/') or '..' in member.name.split('/') or not (member.isfile() or member.isdir()):
                raise ControlError('The transfer archive contains an unsafe entry')
    with open(source, 'rb') as stream:
        runtime.docker('run', '-i', *HELPER_FLAGS, '--mount', f'type=volume,src={name},dst=/data',
                       '--entrypoint', '/bin/tar', helper_image(section), '-C', '/data', '-xf', '-',
                       timeout=1800, input=stream)  # Streamed: archives can be far larger than the agent's memory.
    actual = file_manifest(section, name)
    missing = [path for path, digest in expected.items() if actual.get(path) != digest]
    if missing:
        raise ControlError(f'{len(missing)} transferred files failed verification (first: {missing[0][:80]})')
    return actual


def prepare_transfer(section, project, clear=False):
    """The transfer volume is private to the project; make it writable for the app's own (non-root) user.

    clear=True empties it first, so files from an earlier, wider export can never travel with a new one."""
    name = f'{project}_vlyntro-transfer'
    if clear:
        runtime.docker('run', *HELPER_FLAGS, '--mount', f'type=volume,src={name},dst=/data', '--entrypoint', '/bin/sh',
                       helper_image(section), '-c', 'rm -rf /data/* /data/.[!.]* /data/..?*; chmod 1777 /data', timeout=120)
        return
    runtime.docker('run', *HELPER_FLAGS, '--mount', f'type=volume,src={name},dst=/data',
                   '--entrypoint', '/bin/chmod', helper_image(section), '1777', '/data', timeout=60)


# Transfers through the controller relay ------------------------------------

def transfer_out(agent, command, rule):
    """Pack a volume, encrypt it for the named recipients only, and upload the ciphertext."""
    import tempfile
    import relay
    section = agent.policy()['packages']
    args = command['args']
    _, manifest, _, _ = load(section, command['project'])
    recipients = args.get('recipients') or []
    if not recipients or len(recipients) > 4:
        raise ControlError('A transfer needs one to four recipients')
    context = {'transfer': args['key'], 'volume': args['volume'], 'project': command['project']}
    with tempfile.TemporaryDirectory(dir=agent.work_dir) as scratch:
        plain, sealed = Path(scratch, 'plain.tar'), Path(scratch, 'sealed.vault')
        files = pack(section, command['project'], manifest, args['volume'], plain)
        with open(plain, 'rb') as source, open(sealed, 'wb') as target:
            result = vault.encrypt_stream(source, target, recipients, context)
        plain.unlink()
        uploaded = relay.upload(agent, args['key'], sealed)
    return {'files': files, 'plain_sha256': result['plain_sha256'], 'cipher_sha256': uploaded,
            'cipher_bytes': result['cipher_bytes'], 'detail': f'Sent {len(files)} file(s), {result["cipher_bytes"]} bytes encrypted'}


def transfer_in(agent, command, rule):
    """Download, authenticate and decrypt with this agent's key, then extract and verify every file."""
    import tempfile
    import relay
    section = agent.policy()['packages']
    args = command['args']
    _, manifest, _, _ = load(section, command['project'])
    context = {'transfer': args['key'], 'volume': args['volume'], 'project': args['source_project']}
    with tempfile.TemporaryDirectory(dir=agent.work_dir) as scratch:
        sealed, plain = Path(scratch, 'sealed.vault'), Path(scratch, 'plain.tar')
        relay.download(agent, args['key'], sealed, args['cipher_sha256'])
        with open(sealed, 'rb') as source, open(plain, 'wb') as target:
            result = vault.decrypt_stream(source, target, agent.identity.box, context=context)
        if result['plain_sha256'] != args['plain_sha256']:
            raise ControlError('Decrypted transfer does not match the source checksum')
        if args['volume'] == 'vlyntro-transfer':
            prepare_transfer(section, command['project'], clear=True)
        verified = unpack(section, command['project'], manifest, args['volume'], plain, args['files'])
    return {'files': len(verified), 'detail': f'Received and verified {len(verified)} file(s)'}


def dns_check(agent, command, rule):
    """Resolve hostnames from this server. Read-only; used to gate a controlled DNS cutover."""
    import socket
    expected = set(command['args'].get('expected', []))
    results = {}
    for host in command['args'].get('hostnames', [])[:8]:
        if not package.HOSTNAME.fullmatch(str(host)):
            raise ControlError('Invalid hostname')
        try:
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
        except OSError:
            addresses = []
        results[host] = {'addresses': addresses, 'ready': bool(addresses) and set(addresses) <= expected}
    return {'dns': results, 'ready': all(item['ready'] for item in results.values()),
            'detail': ', '.join(f'{host}: {"ready" if item["ready"] else "not yet"}' for host, item in results.items())}


ACTIONS.update({'transfer-out': transfer_out, 'transfer-in': transfer_in, 'dns-check': dns_check})
PACKAGE_ACTIONS.update({'transfer-out', 'transfer-in', 'dns-check'})
