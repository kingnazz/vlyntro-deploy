"""Systematic fault injection at every external mutation and inspection boundary of the recovery workflows.

A model world (containers, databases with OIDs, volumes, the rendered configuration) stands in for the server; the
recovery marker and history are real files. A clean run first counts how often each boundary is reached. Then, for
every boundary, every applicable failure mode and every occurrence, the workflow runs again with that one fault, and
the same invariants are checked:

  I1  instances.start runs only right after recovery.gate passed, and only on consistent data: the original data
      with its original configuration, or the restored data with outbound delivery off and activation staged.
  I2  the marker is removed only after a history line recording the final state was written, and only when the
      final state is verified (success or a verified rollback); every other outcome leaves the marker in place.
  I3  a blocked outcome keeps the original data (by database OID and volume content) and the restored copy.
  I4  a blocked outcome leaves no application service running, or reports which ones run or are undetermined.
  I5  a blocked outcome's message says which services were confirmed stopped, or that their state is unknown.
  I6  the configuration left on disk after a blocked outcome keeps outbound delivery off, or the message says it
      could not be written.

Failure modes:
  before   the operation fails without taking effect;
  lost     it takes effect and the response is lost;
  partial  it partly takes effect (some services, part of a copy, a written temporary file);
  blind    it takes effect and the next inspection of its result fails.
"""
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import backup_agent
import instances
import recovery
import runtime
from control import ControlError

MANIFEST = {'database': {'name': 'crm', 'user': 'crm'}, 'volumes': {'documents': {'class': 'customer'}},
            'services': {'web': {}, 'worker': {'singleton': True}}, 'outbound': {'env': 'VLYNTRO_OUTBOUND'}}
INSTANCE = {'profile': 'production', 'project': 'crm-x', 'activation': 'active', 'outbound': 'live'}
ORIGINAL, RESTORED = 'contract v2', 'contract v1'
COMMAND = {'project': 'crm-x', 'job': 'abcdef12' + '0' * 24,
           'args': {'snapshot': 'c' * 64, 'recovery_point': 'sealed', 'repository': 'sealed'}}

BOUNDARIES = {
    # name: applicable modes
    'stop': ('before', 'lost', 'partial', 'blind'),
    'observe': ('blind',),
    'db-list': ('blind',),
    'counts': ('blind',),
    'digest': ('blind',),
    'render': ('before', 'lost', 'partial', 'blind'),
    'rename': ('before', 'lost', 'blind'),
    'volume-create': ('before', 'lost'),
    'copy': ('before', 'lost', 'partial', 'blind'),
    'start': ('before', 'lost', 'partial', 'blind'),
    'outbound': ('before', 'blind'),
    'marker-write': ('before', 'lost', 'partial'),
    'marker-remove': ('before', 'lost'),
}


class Violation(AssertionError):
    pass


class World:
    def __init__(self, test, root, fault=None):
        self.test, self.root = test, root
        # One fault (boundary, mode, occurrence), or a list of them (a trigger plus a fault on the rollback path).
        self.faults = [] if fault is None else list(fault) if isinstance(fault, list) else [fault]
        self.fault = fault
        self.calls = {name: 0 for name in BOUNDARIES}
        self.services = {'web': 'running', 'worker': 'running'}
        self.databases = {'crm': {'oid': '16384', 'rows': 25}}
        self.volumes = {'crm-x_documents': ORIGINAL}
        self.rendered = dict(INSTANCE)
        self.gate_open = False
        self.fired = False
        self.blind_next = set()  # Inspections that fail once, after a 'blind' fault.
        self.starts = []
        self.history = root / 'crm-x' / recovery.HISTORY

    # Fault plumbing ---------------------------------------------------------------------------------------------

    def hit(self, boundary):
        """Count a call; return the fault mode to apply to this call, if any."""
        self.calls[boundary] += 1
        for index, (name, mode, occurrence) in enumerate(self.faults):
            if name == boundary and occurrence == self.calls[boundary]:
                if index == len(self.faults) - 1:
                    self.fired = True  # The fault under test (the last one) fired.
                return mode
        return None

    def inspect(self, boundary, error=ControlError):
        mode = self.hit(boundary)
        if mode == 'blind' or boundary in self.blind_next:
            self.blind_next.discard(boundary)
            raise error(f'injected: {boundary} could not be inspected')

    # Boundaries -------------------------------------------------------------------------------------------------

    def compose(self, packages, project, *args, **options):
        if args[0] != 'stop':
            return b''
        mode = self.hit('stop')
        if mode == 'before':
            raise ControlError('injected: stop failed before taking effect')
        names = [name for name in args[1:] if not name.startswith('--') and name in self.services]
        for name in (names[:1] if mode == 'partial' else names):
            self.services[name] = 'exited'
        if mode == 'blind':
            self.blind_next.add('observe')
        if mode in ('lost', 'partial', 'blind'):
            raise ControlError(f'injected: stop response lost ({mode})')
        return b''

    def docker(self, *args, **options):
        if args[:2] == ('ps', '--all'):
            self.inspect('observe')
            return '\n'.join(f'{name}\t{state}' for name, state in self.services.items()).encode()
        if args[:2] == ('volume', 'ls'):
            return ' '.join(name for name in self.volumes if '-restore-' in name or '-pre-' in name).encode()
        return b''

    def mutate(self, *args, timeout):
        if args[:2] == ('volume', 'create'):
            mode = self.hit('volume-create')
            if mode == 'before':
                raise runtime.OutcomeUnknown('injected: volume create failed before taking effect')
            self.volumes.setdefault(args[-1], '')
            if mode == 'lost':
                raise runtime.OutcomeUnknown('injected: volume create response lost')

    def psql(self, packages, project, database, sql, name='postgres', timeout=300):
        if sql.startswith("SELECT datname || '|' || oid FROM pg_database"):
            self.inspect('db-list')
            return '\n'.join(f'{db}|{value["oid"]}' for db, value in self.databases.items())
        renames = [part.split('" RENAME TO "') for part in sql.split('ALTER DATABASE "')[1:]]
        if renames:
            mode = self.hit('rename')
            if mode == 'before':
                raise ControlError('injected: rename failed before taking effect')
            pairs = [(old, new.split('"')[0]) for old, new in renames]
            assert not self.running(), 'databases are only renamed while the application is stopped'
            if not all(old in self.databases for old, _ in pairs):
                raise ControlError('rename: database missing')  # A real transaction aborts: nothing changes.
            staged = dict(self.databases)
            for old, new in pairs:
                staged[new] = staged.pop(old)
            self.databases = staged
            if mode == 'blind':
                self.blind_next.add('db-list')
            if mode in ('lost', 'blind'):
                raise ControlError('injected: rename response lost')
            return ''
        for dropped in [part.split('"')[0] for part in sql.split('DROP DATABASE IF EXISTS "')[1:]]:
            self.databases.pop(dropped, None)
        return ''

    def counts(self, packages, project, database, name):
        self.inspect('counts')
        return {'public.customers': self.databases[name]['rows']}

    def digest(self, packages, name):
        self.inspect('digest')
        if name not in self.volumes:
            raise ControlError(f'no volume {name}')
        return self.volumes[name]

    def copy(self, packages, source, target):
        mode = self.hit('copy')
        if mode == 'before':
            raise ControlError('injected: copy failed before taking effect')
        assert not self.running(), 'volumes are only replaced while the application is stopped'
        self.volumes[target] = self.volumes[source][:4] + '…' if mode == 'partial' else self.volumes[source]
        if mode == 'blind':
            self.blind_next.add('digest')
        if mode in ('lost', 'partial', 'blind'):
            raise ControlError(f'injected: copy response lost ({mode})')

    def render(self, agent, packages, project, manifest, instance, generated, supplied=None):
        mode = self.hit('render')
        if mode == 'before':
            raise ControlError('injected: render failed before writing')
        if mode == 'partial':
            self.rendered['activation'] = instance.get('activation', 'active')  # Half written: outbound unchanged.
        else:
            self.rendered = {'activation': instance.get('activation', 'active'), 'outbound': instance.get('outbound', 'disabled')}
        if mode == 'blind':
            self.blind_next.add('read-rendered')
        if mode in ('lost', 'partial', 'blind'):
            raise ControlError(f'injected: render response lost ({mode})')

    def read_rendered(self, section, project):
        if 'read-rendered' in self.blind_next:
            self.blind_next.discard('read-rendered')
            raise recovery.Unobservable('injected: configuration could not be read back')
        value = self.rendered['outbound']
        return {**self.rendered, 'env': f"VLYNTRO_OUTBOUND='{value}'"}

    def start(self, packages, project, manifest, wait=180):
        mode = self.hit('start')
        self.check_start()
        if mode == 'before':
            raise ControlError('injected: start failed before taking effect')
        staged = self.rendered.get('activation') == 'staged'  # Staged: singletons such as the worker stay stopped.
        for name in (['web'] if mode == 'partial' else [n for n in self.services if not (staged and n == 'worker')]):
            self.services[name] = 'running'
        if mode == 'blind':
            self.blind_next.add('observe')
        if mode in ('lost', 'partial', 'blind'):
            raise ControlError(f'injected: start response lost ({mode})')

    def outbound_suppressed(self, packages, project, manifest):
        mode = self.hit('outbound')
        if mode == 'blind':
            raise recovery.Unobservable('injected: outbound state could not be inspected')
        if mode == 'before':
            return False  # Activation went wrong: delivery is not confirmed off.
        return self.rendered['outbound'] == 'disabled' and not self.running('worker')

    def marker_write(self, path, text):
        mode = self.hit('marker-write')
        if mode == 'before':
            raise OSError('injected: marker write failed')
        if mode == 'partial':
            path.with_name(path.name + '.tmp').write_text(text)  # Temporary written, never renamed into place.
            raise OSError('injected: marker write interrupted')
        self.real_write(path, text)
        if mode == 'lost':
            raise OSError('injected: marker write response lost')

    def marker_remove(self, path):
        mode = self.hit('marker-remove')
        if mode == 'before':
            raise OSError('injected: marker removal failed')
        self.real_remove(path)
        if mode == 'lost':
            raise OSError('injected: marker removal response lost')

    def gate(self, target, checks):
        verified = self.real_gate(target, checks)
        self.gate_open = target
        return verified

    # Invariants -------------------------------------------------------------------------------------------------

    def running(self, name=None):
        return [service for service, state in self.services.items() if state == 'running' and (name is None or service == name)]

    def live(self):
        return (self.databases.get('crm', {}).get('oid'), self.volumes.get('crm-x_documents'))

    def check_start(self):
        if not self.gate_open:
            raise Violation(f'I1: instances.start without a gate pass right before it ({self.fault})')
        target, self.gate_open = self.gate_open, False
        oid, volume = self.live()
        original = oid == '16384' and volume == ORIGINAL
        restored = oid == self.restored_oid and volume == RESTORED
        if original and target == 'the original data':
            if self.rendered != {'activation': 'active', 'outbound': 'live'}:
                raise Violation(f'I1: original data started with {self.rendered} ({self.fault})')
        elif restored and target == 'the restored data':
            if self.rendered != {'activation': 'staged', 'outbound': 'disabled'}:
                raise Violation(f'I1: restored data started with outbound or activation {self.rendered} ({self.fault})')
        else:
            raise Violation(f'I1: start on unverified data {self.live()} for {target} ({self.fault})')
        self.starts.append(target)

    # Staging (before anything live changes) -----------------------------------------------------------------------

    def restore_database(self, section, packages, project, manifest, root, snapshot, name=None):
        self.databases[name] = {'oid': '16385', 'rows': 30}
        self.restored_oid = '16385'
        return {'public.customers': 30}

    def restore_volumes(self, section, project, manifest, root, snapshot, names=None):
        for name in names.values():
            self.volumes[name] = RESTORED

    def remove(self, argv, **options):
        if argv[-3:-1] == ['rm', '--force']:
            self.volumes.pop(argv[-1], None)
        return SimpleNamespace(returncode=0)


def run_restore(test, fault=None):
    root = Path(tempfile.mkdtemp())
    test.addCleanup(__import__('shutil').rmtree, root, True)
    (root / 'crm-x').mkdir()
    (root / 'work').mkdir()
    section = {'root': str(root), 'archive_image': 'b@sha256:' + '0' * 64}
    world = World(test, root, fault)
    world.real_write, world.real_remove, world.real_gate = recovery._write, recovery._remove, recovery.gate
    patches = [patch.multiple(backup_agent, settings=lambda agent: {'restic_image': 'r@sha256:' + 'a' * 64},
                              credentials=lambda agent, command, section_: ('rest:https://u:p@nas/u/repo', 'pw'),
                              ensure_image=lambda image: None, restore_database=world.restore_database,
                              restore_volumes=world.restore_volumes, table_counts=world.counts, psql=world.psql,
                              volume_digest=world.digest, copy_volume=world.copy, outbound_suppressed=world.outbound_suppressed),
               patch.multiple(instances, load=lambda packages, project: (root / 'crm-x', MANIFEST, dict(INSTANCE), {}),
                              compose=world.compose, render_files=world.render, start=world.start,
                              remember=lambda *a: None, fingerprint=lambda *a: 'f'),
               patch.multiple(recovery, _write=world.marker_write, _remove=world.marker_remove, read_rendered=world.read_rendered,
                              gate=world.gate),
               patch.multiple(runtime, mutate=world.mutate, docker=world.docker),
               patch('package.check_instance', lambda manifest, instance: instance),
               patch('backup_agent.subprocess.run', world.remove)]
    for item in patches:
        item.start()
    try:
        agent = SimpleNamespace(policy=lambda: {'packages': section}, work_dir=root / 'work')
        try:
            result = backup_agent.restore_action(agent, COMMAND, {})
            outcome = ('restored', str(result.get('detail', '')))
        except runtime.OutcomeUnknown as error:
            outcome = ('blocked', str(error))
        except ControlError as error:
            outcome = ('reverted' if 'rolled back' in str(error) else 'refused', str(error))
    finally:
        for item in reversed(patches):
            item.stop()
    world.outcome, world.marker = outcome, recovery.read(section, 'crm-x')
    world.history_lines = world.history.read_text().splitlines() if world.history.exists() else []
    return world


def check_outcome(test, world):
    kind, message = world.outcome
    label = f'{world.fault} -> {kind}: {message[:160]}'
    if kind in ('restored', 'reverted'):
        test.assertIsNone(world.marker, f'I2: verified outcome leaves no marker ({label})')
        test.assertTrue(world.history_lines and json.loads(world.history_lines[-1])['phase'] == kind,
                        f'I2: the final state is recorded before the marker goes ({label})')
        oid, volume = world.live()
        expected = ('16385', RESTORED) if kind == 'restored' else ('16384', ORIGINAL)
        test.assertEqual(expected, (oid, volume), f'I1: the running data is the verified one ({label})')
        test.assertEqual(['web'] if kind == 'restored' else ['web', 'worker'], world.running(), f'running after a verified outcome ({label})')
    elif kind == 'refused':
        # Nothing disruptive happened: the application never stopped and nothing changed.
        test.assertEqual(['web', 'worker'], world.running(), label)
        test.assertEqual(('16384', ORIGINAL), world.live(), label)
    else:
        test.assertIsNotNone(world.marker, f'I2: a blocked outcome keeps the marker ({label})')
        oids = {value['oid'] for value in world.databases.values()}
        test.assertIn('16384', oids, f'I3: the original database is kept ({label})')
        test.assertIn(ORIGINAL, world.volumes.values(), f'I3: the original volume content is kept ({label})')
        if world.calls['rename']:
            test.assertIn('16385', oids, f'I3: the restored database is kept ({label})')
        verified_running = 'running on the verified data' in message  # Verified and recorded; only the marker remains.
        if verified_running:
            test.assertIn(world.live(), (('16384', ORIGINAL), ('16385', RESTORED)), f'I1 ({label})')
        elif world.running():
            test.assertRegex(message, 'Still running|could not be determined', f'I4 ({label})')
        if not verified_running:
            test.assertRegex(message, 'Confirmed stopped|could not be determined', f'I5 ({label})')
        if world.rendered.get('outbound') != 'disabled' and not verified_running:
            test.assertIn('outbound-off configuration could not be written', message, f'I6 ({label})')


def print_matrix(name, rows):
    """The regression matrix: for each boundary and mode, how many fired cases ended in which outcome."""
    print(f'\n{name} fault matrix ({sum(sum(row.values()) for row in rows.values())} fired cases; every invariant held)')
    for (boundary, mode), row in sorted(rows.items()):
        print(f'  {boundary:14} {mode:8} ' + ', '.join(f'{kind} {count}' for kind, count in sorted(row.items())))


class RestoreFaultMatrix(unittest.TestCase):
    maxDiff = None

    def test_clean_run_and_its_boundaries(self):
        world = run_restore(self)
        self.assertEqual('restored', world.outcome[0], world.outcome)
        self.assertEqual(['the restored data'], world.starts)
        check_outcome(self, world)
        for boundary, count in world.calls.items():
            if boundary not in ('marker-remove',):
                self.assertGreater(count, 0, f'{boundary} is reached by a clean run')

    def test_every_fault_at_every_boundary_and_occurrence(self):
        clean = run_restore(self).calls
        # The rollback path reaches boundaries a clean run does not: count those from a run that fails late.
        failing = run_restore(self, ('outbound', 'before', 1)).calls
        reach = {name: max(clean[name], failing[name]) for name in BOUNDARIES}
        rows, fired_modes = {}, set()
        for boundary, modes in BOUNDARIES.items():
            for mode, occurrence in itertools.product(modes, range(1, reach[boundary] + 1)):
                with self.subTest(boundary=boundary, mode=mode, occurrence=occurrence):
                    world = run_restore(self, (boundary, mode, occurrence))
                    check_outcome(self, world)
                    if world.fired:
                        fired_modes.add((boundary, mode))
                        row = rows.setdefault((boundary, mode), {})
                        row[world.outcome[0]] = row.get(world.outcome[0], 0) + 1
        missing = {(b, m) for b, modes in BOUNDARIES.items() for m in modes} - fired_modes
        self.assertEqual(set(), missing, 'every boundary and mode must actually fire at least once')
        print_matrix('restore', rows)

    def test_every_fault_on_the_rollback_path(self):
        """A late failure forces a full rollback (rename back, copy back, start original); then each fault is injected
        at every occurrence the rollback reaches beyond the forward path."""
        trigger = ('outbound', 'before', 1)  # Outbound delivery not confirmed off after the restored start.
        clean = run_restore(self).calls
        rollback = run_restore(self, trigger).calls
        rows, fired_modes = {}, set()
        for boundary, modes in BOUNDARIES.items():
            if boundary == 'outbound':
                continue
            for mode, occurrence in itertools.product(modes, range(clean[boundary] + 1, rollback[boundary] + 1)):
                with self.subTest(boundary=boundary, mode=mode, occurrence=occurrence):
                    world = run_restore(self, [trigger, (boundary, mode, occurrence)])
                    check_outcome(self, world)
                    if world.fired:
                        fired_modes.add((boundary, mode))
                        row = rows.setdefault((boundary, mode), {})
                        row[world.outcome[0]] = row.get(world.outcome[0], 0) + 1
        for boundary in ('rename', 'copy', 'start', 'render', 'stop', 'db-list', 'counts', 'digest', 'observe', 'marker-write'):
            self.assertTrue(any(name == boundary for name, _ in fired_modes), f'{boundary} is exercised on the rollback path')
        print_matrix('restore rollback-path', rows)

    def test_codex_lost_stop_response(self):
        """The stop takes effect and its response is lost: no baseline exists, so nothing may start."""
        world = run_restore(self, ('stop', 'lost', 1))
        self.assertEqual('blocked', world.outcome[0], world.outcome)
        self.assertEqual([], world.starts)
        self.assertEqual({'activation': 'staged', 'outbound': 'disabled'}, world.rendered)
        self.assertIn('Confirmed stopped: web, worker', world.outcome[1])
        self.assertIn('no verified record of the original state', world.outcome[1])
        self.assertEqual('blocked', world.marker['phase'])
        check_outcome(self, world)

    def test_unknown_service_state_is_reported_as_unknown(self):
        world = run_restore(self, ('stop', 'blind', 1))
        self.assertEqual('blocked', world.outcome[0])
        check_outcome(self, world)

    def test_missing_evidence_blocks_startup(self):
        with self.assertRaisesRegex(recovery.Blocked, 'no evidence'):
            recovery.gate('anything', [])
        with self.assertRaises(TypeError):
            recovery.start(object(), render=lambda: None, start_services=lambda: None, rendered_matches=lambda: True)

    def test_a_check_that_cannot_be_evaluated_blocks(self):
        def unknown():
            raise recovery.Unobservable('no answer')
        with self.assertRaisesRegex(recovery.Blocked, 'could not be verified'):
            recovery.gate('x', [('a', lambda: True), ('b', unknown)])


if __name__ == '__main__':
    unittest.main()


# Update (instances.upgrade) ---------------------------------------------------------------------------------------

UPGRADE_BOUNDARIES = {
    'marker-write': ('before', 'lost', 'partial'),
    'marker-remove': ('before', 'lost'),
    'render': ('before', 'lost', 'partial'),
    'migrate': ('before', 'lost', 'partial'),
    'start': ('before', 'lost', 'partial', 'blind'),
    'stop': ('before', 'lost', 'partial', 'blind'),
    'observe': ('blind',),
    'file-write': ('before', 'lost', 'partial'),
}
CURRENT = {'name': 'reference-crm', 'version': '1.0.0', 'database': {'name': 'crm'}, 'services': {'web': {}, 'worker': {}},
           'branding': {}, 'modules': {}, 'public': {'roles': ['app']}}


class UpgradeWorld(World):
    def __init__(self, test, root, fault=None):
        super().__init__(test, root, fault)
        self.calls = {name: 0 for name in UPGRADE_BOUNDARIES}
        self.schema = 1
        self.directory = root / 'crm-x'
        for name in ('package.json', 'instance.json', 'generated.json', 'compose.yaml', 'app.env'):
            (self.directory / name).write_text(f'{name} for 1.0.0\n')

    def config_version(self):
        return {(self.directory / name).read_text() for name in ('package.json', 'compose.yaml')}

    def render(self, agent, section, project, manifest, instance, generated, supplied=None):
        mode = self.hit('render')
        if mode == 'before':
            raise ControlError('injected: render failed before writing')
        names = ('package.json',) if mode == 'partial' else ('package.json', 'instance.json', 'compose.yaml', 'app.env')
        for name in names:
            (self.directory / name).write_text(f'{name} for {manifest["version"]}\n')
        if mode in ('lost', 'partial'):
            raise ControlError(f'injected: render response lost ({mode})')

    def write(self, path, text, mode=0o640):
        fault = self.hit('file-write')
        if fault == 'before':
            raise OSError('injected: file write failed')
        Path(path).write_text(text[: len(text) // 2] if fault == 'partial' else text)
        if fault in ('lost', 'partial'):
            raise OSError(f'injected: file write response lost ({fault})')

    def run_job(self, section, project, manifest, instance, generated, name, login=None, extra=None):
        if self.running():
            raise Violation('application containers were still running when the migration started')
        mode = self.hit('migrate')
        if mode == 'before':
            raise ControlError('injected: migration did not run')
        self.schema = 2 if mode != 'partial' else 1.5
        if mode in ('lost', 'partial'):
            raise ControlError(f'injected: migration response lost ({mode})')
        return {'ok': True}

    def compose(self, section, project, *args, **options):
        if args[0] == 'stop':
            return super().compose(section, project, *args, **options)
        return b''

    def start(self, section, project, manifest, wait=180):
        mode = self.hit('start')
        if manifest['version'] == '1.0.0':
            # The previous version may only start through the gate, on its own configuration and an unmigrated database.
            if not self.gate_open:
                raise Violation(f'I1: previous version started without a gate pass ({self.faults})')
            self.gate_open = False
            if self.schema != 1 or self.config_version() != {'package.json for 1.0.0\n', 'compose.yaml for 1.0.0\n'}:
                raise Violation(f'I1: previous version started on schema {self.schema} / {self.config_version()} ({self.faults})')
            self.starts.append('previous')
        else:
            self.services = {name: self.services.get(name, 'created') for name in manifest['services']}
            self.starts.append('new')
        if mode == 'before':
            raise ControlError('injected: start failed before taking effect')
        for name in (['web'] if mode == 'partial' else list(self.services)):
            self.services[name] = 'running'
        if mode == 'blind':
            self.blind_next.add('observe')
        if mode in ('lost', 'partial', 'blind'):
            raise ControlError(f'injected: start response lost ({mode})')


def run_upgrade(test, fault=None, updated_services=None):
    root = Path(tempfile.mkdtemp())
    test.addCleanup(__import__('shutil').rmtree, root, True)
    (root / 'crm-x').mkdir()
    section = {'root': str(root), 'registries': ['localhost:5000/']}
    world = UpgradeWorld(test, root, fault)
    world.real_write, world.real_remove, world.real_gate = recovery._write, recovery._remove, recovery.gate
    patches = [patch.multiple(instances, load=lambda section_, project: (root / 'crm-x', CURRENT, dict(INSTANCE), {}),
                              ensure_images=lambda *a: None, render_files=world.render, compose=world.compose, run_job=world.run_job,
                              start=world.start, write=world.write, remember=lambda *a: None, fingerprint=lambda *a: 'f'),
               patch.multiple(recovery, _write=world.marker_write, _remove=world.marker_remove, gate=world.gate,
                              stop_services=lambda project, manifest: world.compose(section, project, 'stop', *manifest['services'])),
               patch.multiple(runtime, docker=world.docker),
               patch('package.validate', lambda manifest: manifest), patch('package.digest', lambda manifest: manifest['version']),
               patch('package.check_instance', lambda manifest, instance: instance)]
    for item in patches:
        item.start()
    try:
        agent = SimpleNamespace(policy=lambda: {'packages': section})
        manifest = {**CURRENT, 'version': '2.0.0'}
        if updated_services:
            manifest['services'] = updated_services
        command = {'project': 'crm-x', 'job': 'j' * 32, 'args': {'manifest': manifest}}
        try:
            instances.upgrade(agent, command, {})
            outcome = ('updated', '')
        except runtime.OutcomeUnknown as error:
            outcome = ('blocked', str(error))
        except ControlError as error:
            outcome = ('reverted' if 'is running again' in str(error) else 'refused', str(error))
    finally:
        for item in reversed(patches):
            item.stop()
    world.outcome, world.marker = outcome, recovery.read(section, 'crm-x')
    return world


class UpgradeFaultMatrix(unittest.TestCase):
    def check(self, world):
        kind, message = world.outcome
        label = f'{world.faults} -> {kind}: {message[:160]}'
        if kind in ('updated', 'reverted'):
            self.assertIsNone(world.marker, f'I2 ({label})')
        elif kind == 'blocked':
            self.assertIsNotNone(world.marker, f'I2: blocked keeps the marker ({label})')
            if 'running on the verified data' not in message:
                self.assertRegex(message, 'Confirmed stopped|could not be determined', f'I5 ({label})')
        if world.schema != 1:
            self.assertNotIn('previous', world.starts, f'I1: never the previous version on a migrated database ({label})')

    def test_every_fault_at_every_boundary_and_occurrence(self):
        clean = run_upgrade(self)
        self.assertEqual('updated', clean.outcome[0], clean.outcome)
        failing = run_upgrade(self, ('render', 'before', 1)).calls  # Reaches the revert path.
        reach = {name: max(clean.calls[name], failing[name]) for name in UPGRADE_BOUNDARIES}
        rows, fired = {}, set()
        for boundary, modes in UPGRADE_BOUNDARIES.items():
            for mode, occurrence in itertools.product(modes, range(1, reach[boundary] + 1)):
                for trigger in ([], [('render', 'before', 1)]):
                    faults = trigger + [(boundary, mode, occurrence)]
                    with self.subTest(faults=faults):
                        world = run_upgrade(self, faults if trigger else faults[0])
                        self.check(world)
                        if world.fired:
                            fired.add((boundary, mode))
                            row = rows.setdefault((boundary, mode), {})
                            row[world.outcome[0]] = row.get(world.outcome[0], 0) + 1
        print_matrix('update', rows)

    def test_failure_after_migration_never_restarts_the_previous_version(self):
        for mode in ('lost', 'partial'):
            world = run_upgrade(self, ('migrate', mode, 1))
            self.assertEqual('blocked', world.outcome[0], world.outcome)
            self.assertNotIn('previous', world.starts)
            self.assertIn('after its migration started', world.outcome[1])

    def test_lost_start_stops_services_added_by_the_update(self):
        world = run_upgrade(self, ('start', 'lost', 1), {**CURRENT['services'], 'scheduler': {}})
        self.assertEqual('blocked', world.outcome[0])
        self.assertEqual([], world.running())
        self.assertIn('Confirmed stopped: scheduler, web, worker', world.outcome[1])

    def test_stop_uses_project_labels_and_container_ids_without_compose_files(self):
        manifest = {'services': ['web', 'scheduler', 'job-migrate']}
        output = b'a\tweb\texited\nb\tscheduler\trunning\nc\tdb\trunning\nd\tjob-migrate\trunning\n'
        with patch('runtime.docker', return_value=output) as listing, patch('runtime.mutate') as mutate:
            recovery.stop_services('crm-x', manifest)
        self.assertIn('label=com.docker.compose.project=crm-x', listing.call_args.args)
        mutate.assert_called_once_with('stop', '--time', '20', 'b', 'd', timeout=180)
