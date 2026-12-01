"""Recovery safety: the one place that may start an application during a restore or an update.

Every recovery workflow (backup_agent.restore_action, instances.upgrade) is a sequence of mutations, each preceded by
a durably persisted intent, and ends in exactly one of three ways:

  finished   the target state was verified by the integrity gate, the application was started through start(), and
             the outcome was appended to the durable history before the marker was removed;
  reverted   the original state was re-established, verified by the gate, started through start(), recorded, and the
             marker removed;
  blocked    anything else. The application services are stopped (or reported as of undetermined state), the
             configuration on disk keeps outbound delivery off, every copy is kept, and the marker stays.

Invariants enforced here:
  * start() is the only recovery start, and it only accepts a Verified token from gate(), re-checks it just before
    starting, and verifies the configuration it rendered by reading it back.
  * gate() turns missing evidence into a failure: a check that raises, or an empty list of checks, blocks.
  * The marker is written before anything disruptive and removed only after the final state is recorded in the
    history file. Any marker, in any phase, blocks every non-read-only action on the project (guard()).
  * A missing response is never read as "did not happen": callers reconcile from observe_* after any error.
  * block() reports which services were confirmed stopped, which still run, and which could not be determined.
"""
import json
import os
import time

import runtime
from control import ControlError

MARKER = 'recovery.json'
HISTORY = 'recovery-history.jsonl'
READ_ONLY_ACTIONS = frozenset({'logs', 'dns-check', 'health-check', 'restore-test'})


class Unobservable(ControlError):
    """The state could not be inspected. Never treated as a good or a bad answer: only as missing evidence."""


class Blocked(ControlError):
    """The workflow cannot prove a safe state and must end blocked."""


class Verified:
    """Issued only by gate(). start() refuses anything else."""

    __slots__ = ('target', 'checks')

    def __init__(self, target, checks, _token):
        if _token is not _ISSUER:
            raise TypeError('Verified is issued by recovery.gate only')
        self.target, self.checks = target, tuple(checks)


_ISSUER = object()


# The marker --------------------------------------------------------------------------------------------------

def _directory(section, project):
    from pathlib import Path
    return Path(section['root']) / project


def _fsync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, text):
    """Atomic and durable: written, flushed, renamed into place, and the directory entry synced."""
    temporary = path.with_name(path.name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def _remove(path):
    path.unlink()
    _fsync_directory(path.parent)


def read(section, project):
    path = _directory(section, project) / MARKER
    try:
        value = json.loads(path.read_text())
        if isinstance(value, dict) and isinstance(value.get('phase'), str) and value['phase']:
            return value
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    return {'phase': 'blocked', 'reason': 'unreadable recovery state'}


def persist(section, project, record):
    """Record intent before acting. Raises ControlError if it cannot be shown durable; callers must then not act."""
    try:
        _write(_directory(section, project) / MARKER, json.dumps({**record, 'updated': int(time.time())}, sort_keys=True))
    except OSError as error:
        raise ControlError(f'the recovery record could not be written ({error})') from error


def finish(section, project, record, outcome):
    """Record the verified final state durably, then remove the marker. Until both succeed the project stays blocked."""
    directory = _directory(section, project)
    line = json.dumps({**record, 'phase': outcome, 'finished': int(time.time())}, sort_keys=True) + '\n'
    try:
        with open(directory / HISTORY, 'a') as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_directory(directory)
    except OSError as error:
        raise runtime.OutcomeUnknown(f'The {outcome} state was verified but could not be recorded ({error}); the project stays '
                                     'blocked until an operator clears it.') from error
    try:
        _remove(directory / MARKER)
    except FileNotFoundError:
        pass
    except OSError as error:
        # A missing response is not proof the removal failed: look.
        try:
            gone = not (directory / MARKER).exists()
        except OSError:
            gone = False
        if not gone:
            raise runtime.OutcomeUnknown(f'The {outcome} state was verified and recorded, and the application is running on the '
                                         f'verified data, but the recovery record could not be removed ({error}); the project '
                                         'stays blocked until an operator clears it.') from error


def guard(section, project, action):
    """Refuse every non-read-only action while any recovery record exists, whatever its phase."""
    state = read(section, project) if section else None
    if state is not None and action not in READ_ONLY_ACTIONS:
        reason = state.get('reason') or (f'a {state.get("action", "recovery")} did not finish (phase {state.get("phase", "unknown")})')
        raise runtime.OutcomeUnknown(
            f'{project} is blocked for recovery ({reason}). Its application stays stopped and every copy is kept. Inspect it, '
            f'then remove {MARKER} from its project directory on the server once the live data is confirmed.')


# Observation ------------------------------------------------------------------------------------------------

def observe_services(project, manifest):
    """{'running': [...], 'stopped': [...]} for the application services (not the database). Unobservable if unknown."""
    try:
        output = runtime.docker('ps', '--all', '--filter', f'label=com.docker.compose.project={project}', '--format',
                                '{{.Label "com.docker.compose.service"}}\t{{.State}}', timeout=30).decode()
    except ControlError as error:
        raise Unobservable(f'the containers could not be listed ({error})') from error
    states = {}
    for line in output.splitlines():
        name, separator, state = line.partition('\t')
        if not separator or not state.strip():
            raise Unobservable('the container listing could not be read')
        states.setdefault(name, []).append(state.strip())
    running = sorted(name for name in manifest['services'] if any(state not in ('exited', 'created', 'dead') for state in states.get(name, [])))
    return {'running': running, 'stopped': sorted(set(manifest['services']) - set(running))}


def stop_services(project, manifest):
    """Stop matching containers by project and service even when the Compose file changed or is unreadable."""
    output = runtime.docker('ps', '--all', '--no-trunc', '--filter', f'label=com.docker.compose.project={project}',
                            '--format', '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.State}}', timeout=30).decode()
    try:
        containers = [container for container, service, state in (row.split('\t', 2) for row in output.splitlines())
                      if service in manifest['services'] and state not in ('exited', 'created', 'dead')]
    except ValueError as error:
        raise Unobservable('the container listing could not be read') from error
    if containers:
        runtime.mutate('stop', '--time', '20', *containers, timeout=180)


def read_rendered(section, project):
    """The activation and outbound setting the configuration on disk will start with."""
    directory = _directory(section, project)
    try:
        instance = json.loads((directory / 'instance.json').read_text())
        env = (directory / 'app.env').read_text()
    except (OSError, ValueError) as error:
        raise Unobservable(f'the rendered configuration could not be read back ({error})') from error
    return {'activation': instance.get('activation', 'active'), 'outbound': instance.get('outbound', 'disabled'), 'env': env}


# The gate and the only recovery start ------------------------------------------------------------------------

def gate(target, checks):
    """checks: [(description, callable returning True when it holds)]. Raises Blocked with every problem, else Verified."""
    if not checks:
        raise Blocked(f'no evidence was recorded to verify {target}')
    problems = []
    for description, check in checks:
        try:
            if check() is not True:
                problems.append(f'{description} does not hold')
        except Exception as error:  # A failed verifier cannot provide proof.
            problems.append(f'{description} could not be verified ({error})')
    if problems:
        raise Blocked('; '.join(problems))
    return Verified(target, checks, _ISSUER)


class StartFailed(ControlError):
    """start() did not prove the application running as intended. It may be partly running: the caller reconciles."""


def start(verified, render, start_services, rendered_matches, after=None):
    """The only start allowed during recovery.

    verified          a Verified token from gate(); its checks are run again here, immediately before starting.
    render            writes the configuration the application will run with.
    rendered_matches  reads it back and returns True only if it is what was meant (activation and outbound).
    start_services    starts the application.
    after             optional post-start proof (for example, outbound delivery confirmed off).
    """
    if not isinstance(verified, Verified):
        raise TypeError('recovery.start needs a Verified token from recovery.gate')
    gate(verified.target, verified.checks)  # Re-verified now: nothing may have changed since.
    try:
        render()
    except (ControlError, OSError) as error:
        raise StartFailed(f'the configuration could not be written ({error})') from error
    try:
        if rendered_matches() is not True:
            raise StartFailed('the configuration read back is not the one intended')
    except Unobservable as error:
        raise StartFailed(str(error)) from error
    try:
        start_services()
    except ControlError as error:
        raise StartFailed(f'the application did not start ({error})') from error
    if after is not None:
        try:
            if after() is not True:
                raise StartFailed('Outbound delivery could not be confirmed off after the start')
        except Unobservable as error:
            raise StartFailed(str(error)) from error


def block(section, project, manifest, record, reasons, error, stop_services, render_safe):
    """End blocked: stop, keep outbound off on disk, keep every copy, record what was observed, keep the marker."""
    notes = list(reasons)
    try:
        stop_services()
    except ControlError as stop:
        notes.append(f'stopping reported an error ({stop})')
    try:
        render_safe()
    except (ControlError, OSError) as render:
        notes.append(f'the outbound-off configuration could not be written ({render})')
    try:
        services = observe_services(project, manifest)
        state = (f'Confirmed stopped: {", ".join(services["stopped"]) or "none"}.'
                 + (f' Still running: {", ".join(services["running"])}.' if services['running'] else ''))
    except Unobservable as unknown:
        services, state = None, f'The state of {", ".join(manifest["services"])} could not be determined ({unknown}).'
    recorded = True
    try:
        persist(section, project, {**record, 'phase': 'blocked', 'reason': '; '.join(notes)[:400], 'services': services,
                                   'cause': str(error)[:300]})
    except ControlError:
        recorded = False  # The earlier record, in whatever phase, is still there and still blocks.
    raise runtime.OutcomeUnknown(f'The {record.get("action", "recovery")} failed ({error}) and a safe state could not be proven: '
                                 + '; '.join(notes) + f'. {state} Every copy is kept and the project is blocked'
                                 + ('' if recorded else ' (by the earlier recovery record; the blocked state could not be written)')
                                 + ' until an operator clears it.') from error
