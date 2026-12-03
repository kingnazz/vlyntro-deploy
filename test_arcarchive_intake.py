import contextlib
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from control import ControlError
import executor
import schema
from testkit import OP, VIEW, harness


def details(**changes):
    return {'server': 'archive-pilot', 'revision': '0', 'company': 'Pilot & Sons',
            'admin_email': 'administrator@EXAMPLE.COM', 'customer_hostname': 'Archive.example.com.',
            'auth_mode': 'local', 'capacity_gb': '15000', 'ordered_disk_gb': '16000',
            'ordered_vcpus': '8', 'ordered_ram_gib': '16', 'ubuntu_version': '26.04', **changes}


def add_native(h, host='archive-pilot', address='93.184.216.34'):
    h.request('register', host=host, label=host, environment='isolated', address=address,
              attachment_mode='arcarchive-native')


class ArcArchiveIntakeTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)
        add_native(self.h)

    def test_plans_are_revisioned_and_never_customer_ready(self):
        self.assertEqual(self.h.request('arcarchive-intake', server='archive-pilot')['details'], {})
        result = self.h.request('arcarchive-intake-save', **details())
        self.assertEqual(result, {'server': 'archive-pilot', 'revision': 1, 'status': 'registered only'})
        view = self.h.request('arcarchive-intake', server='archive-pilot')
        self.assertFalse(view['customer_ready'])
        self.assertEqual(view['details']['admin_email'], 'administrator@example.com')
        self.assertEqual(view['details']['customer_hostname'], 'archive.example.com')
        self.assertEqual((view['details']['capacity_gb'], view['details']['ordered_disk_gb']), (15000, 16000))
        self.assertEqual(self.h.request('arcarchive-intake-save', **details(revision='1'))['revision'], 1)
        self.assertEqual(self.h.request('arcarchive-intake-save', **details(revision='1', ordered_vcpus='16'))['revision'], 2)
        with self.assertRaisesRegex(ControlError, 'details changed'):
            self.h.request('arcarchive-intake-save', **details(revision='1', company='Other'))
        with self.h.executor.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM onboarding').fetchone()[0], 0)
            audit = [row['detail'] for row in db.execute("SELECT detail FROM journal WHERE action='ArcArchive intake'")]
            self.assertEqual(len(audit), 2)
            for value in ('Pilot & Sons', 'administrator@example.com', 'archive.example.com'):
                self.assertNotIn(value, ' '.join(audit))

    def test_viewer_and_compose_rows_cannot_use_the_intake(self):
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('arcarchive-intake', VIEW, server='archive-pilot')
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('arcarchive-intake-save', VIEW, **details())
        self.h.request('register', host='compose', label='Normal server', environment='isolated')
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('arcarchive-intake-save', **details(server='compose'))
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('arcarchive-intake', server='compose')

    def test_invalid_or_secret_fields_fail_closed(self):
        for bad in (
            {'company': 'Company\nprivate'}, {'admin_email': 'Administrator User <admin@example.com>'},
            {'customer_hostname': 'https://archive.example.com/path'}, {'capacity_gb': '16TB'},
            {'ordered_disk_gb': '1000'}, {'auth_mode': 'lab'}, {'ubuntu_version': '25.10'}, {'ordered_vcpus': '0'},
            {'password': 'not-an-accepted-field'}, {'invite': 'not-an-accepted-field'},
        ):
            with self.subTest(bad=bad), self.assertRaises(ControlError):
                self.h.request('arcarchive-intake-save', **details(**bad))
        self.assertEqual(self.h.request('arcarchive-intake', server='archive-pilot')['details'], {})

    def test_hostnames_reserved_and_viewer_fleet_redacts_intake(self):
        add_native(self.h, 'archive-other', '93.184.216.35')
        self.h.request('arcarchive-intake-save', **details())
        with self.assertRaisesRegex(ControlError, 'already recorded'):
            self.h.request('arcarchive-intake-save', **details(server='archive-other', customer_hostname='archive.example.com'))
        with self.assertRaisesRegex(ControlError, 'already recorded'):
            self.h.request('register', host='composer', label='Normal', environment='isolated', hostname='archive.example.com')
        fleet = self.h.request('fleet', VIEW)
        entry = next(row for row in fleet['servers'] if row['host'] == 'archive-pilot')
        self.assertEqual(entry['presence'], 'registered only')
        self.assertTrue(entry['arcarchive_intake_saved'])
        for value in ('administrator@example.com', 'Pilot & Sons', 'archive.example.com'):
            self.assertNotIn(value, str(fleet))
        self.h.executor.fleet.remove(OP, 'archive-pilot')
        with self.h.executor.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM arcarchive_intakes').fetchone()[0], 0)

    def test_v8_controller_upgrades_without_reclassifying_existing_server(self):
        with TemporaryDirectory() as path:
            file = Path(path, 'existing.db')
            with contextlib.closing(sqlite3.connect(file)) as db, db:
                db.executescript(schema.PHASE_2)
                for version in range(3, 9):
                    schema._apply(db, getattr(schema, f'PHASE_{version}'))
                db.execute("INSERT INTO servers (host,label,environment,at,status) VALUES ('compose','Existing','isolated',1,'pending')")
                self.assertNotIn('attachment_mode', [row[1] for row in db.execute('PRAGMA table_info(servers)')])
                db.execute('PRAGMA user_version=8')
            store = executor.Store(file)
            with store.connection() as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 9)
                self.assertEqual(db.execute("SELECT attachment_mode FROM servers WHERE host='compose'").fetchone()[0], 'compose')
                self.assertEqual(db.execute('SELECT count(*) FROM arcarchive_intakes').fetchone()[0], 0)
