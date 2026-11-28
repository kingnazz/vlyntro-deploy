import datetime as dt
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import collect_host as collector
from dashboard import render_host
from inventory import Monitor, history, observe, read_snapshot

NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
CONTAINER = {
    'name': 'crm-app-1', 'service': 'app', 'project': 'crm',
    'image': 'ghcr.io/example/crm:main', 'image_id': 'sha256:old', 'created': '2026-11-01T00:00:00Z',
    'state': 'running', 'health': 'healthy', 'ports': {}, 'mounts': [], 'database': '',
}


def snapshot(at=NOW, containers=None):
    return {
        'schema': 1, 'host': 'vlyntro-dev', 'collected_at': at.isoformat(),
        'errors': [], 'containers': [CONTAINER] if containers is None else containers,
    }


class CollectorTests(unittest.TestCase):
    def test_inspect_skips_backup_database_and_untrusted_revisions(self):
        raw = {'Name': '/backup', 'Image': 'sha256:image', 'Created': '2026-11-01T00:00:00Z',
               'Config': {'Image': 'postgres:17', 'Labels': {'com.docker.compose.project': 'crm',
                                                            'com.docker.compose.service': 'backup',
                                                            'org.opencontainers.image.revision': 'secret-value'}},
               'State': {'Status': 'running'}, 'NetworkSettings': {'Ports': {'5432/tcp': None}}, 'Mounts': []}
        with patch('collect_host.command', side_effect=['a' * 64, json.dumps([raw])]) as command:
            container = collector.container_inventory()[0]
        self.assertEqual(command.call_args.args[:3], ('docker', 'container', 'inspect'))
        self.assertEqual(container['database'], '')
        self.assertEqual(container['revision'], '')
        self.assertNotIn('secret-value', str(container))

    def test_container_disappearing_marks_source_incomplete(self):
        with patch('collect_host.command', side_effect=['a' * 64, '']):
            with self.assertRaises(RuntimeError):
                collector.container_inventory()

    def test_caddy_inventory_keeps_route_names_and_dials(self):
        handles = [{'handler': 'reverse_proxy', 'upstreams': [{'dial': 'crm:3000'}],
                    'headers': {'request': {'set': {'Authorization': ['SECRET']}}}},
                   {'handler': 'static_response', 'status_code': 200, 'body': 'SECRET'}]
        route = {'match': [{'host': ['crm.example.com']}],
                 'handle': [{'handler': 'subroute', 'routes': [{'handle': handles}]}]}
        wire = {'apps': {'http': {'servers': {'srv0': {'routes': [route]}}}}}
        with patch('collect_host.command', return_value=json.dumps(wire)):
            result = collector.caddy_routes('caddy', '/etc/caddy/Caddyfile')
        self.assertEqual(result, [{'name': 'crm.example.com', 'upstream': 'Caddy response, crm:3000'}])

    def test_github_remotes_drop_credentials_and_support_server_alias(self):
        self.assertEqual(collector.REPOSITORY.fullmatch('git@github-vlyntro-crm:owner/repo.git')[1], 'owner/repo.git')
        self.assertEqual(collector.REPOSITORY.fullmatch('https://token@github.com/owner/repo.git')[1], 'owner/repo.git')
        self.assertIsNone(collector.REPOSITORY.fullmatch('https://github.com/owner/repo?secret=example'))

    def test_recorded_history_filters_invalid_data(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, 'history')
            source.write_text(f'2026-11-01T00:00:00Z {"a" * 40} rollback\n2026-11-01T01:00:00Z unexpected\n')
            result = collector.recorded_deployments([{'name': 'CRM', 'path': str(source)}])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['revision'], 'a' * 40)
        self.assertEqual(result[0]['event'], 'Recorded rollback')

    def test_probe_enforces_configured_https_origin(self):
        document = {'domains': [{'name': 'crm.example.com'}], 'probes': [
            {'name': 'CRM', 'url': 'http://127.0.0.1/admin', 'expected': [200]},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory, 'config')
            config.write_text(json.dumps(document))
            with self.assertRaisesRegex(ValueError, 'configured HTTPS domain'):
                collector.read_config(config)

    def test_probe_does_not_follow_redirects(self):
        url = 'https://crm.example.com/health'
        redirect = urllib.error.HTTPError(url, 302, '', {'Location': 'http://127.0.0.1/'}, None)
        with patch('collect_host.urllib.request.build_opener') as build:
            build.return_value.open.side_effect = redirect
            result = collector.probe({'name': 'CRM', 'url': url, 'expected': [200]})
        self.assertEqual(result['status'], 'unexpected response')
        self.assertEqual(result['code'], 302)
        request = build.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_header('User-agent'), 'VlyntroDeploy/1.0')
        self.assertEqual(build.return_value.open.call_args.kwargs, {'timeout': 4})


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name, 'snapshot.json')
        self.monitor = Monitor(self.path, Path(directory.name, 'state.db'))

    def test_publish_and_load(self):
        collector.publish(self.path, snapshot())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(read_snapshot(self.path), (snapshot(), NOW))

    def test_snapshot_refuses_symlinks_and_future_samples(self):
        target = self.path.with_name('target.json')
        collector.publish(target, snapshot())
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            read_snapshot(self.path)
        collector.publish(self.path, snapshot(NOW + dt.timedelta(hours=1)))
        with self.assertRaisesRegex(ValueError, 'future'):
            read_snapshot(self.path)

    def test_stale_and_partial_are_distinct(self):
        self.assertEqual(self.monitor.view()[2], 'unavailable')
        collector.publish(self.path, {**snapshot(), 'errors': ['volumes']})
        self.monitor.refresh()
        self.assertEqual(self.monitor.view()[2], 'partial')
        self.path.write_text('corrupt')
        self.monitor.refresh()
        self.assertEqual(self.monitor.view()[2], 'stale')
        self.assertEqual(self.monitor.view()[0]['host'], 'vlyntro-dev')

    def test_historical_snapshot_is_stale_at_first_start(self):
        collector.publish(self.path, snapshot(NOW - dt.timedelta(minutes=5)))
        self.monitor.refresh()
        self.assertEqual(self.monitor.view()[2], 'stale')

    def test_deployment_replacement_history_is_idempotent_and_ordered(self):
        first = snapshot()
        second = snapshot(NOW + dt.timedelta(seconds=10), [
            {**CONTAINER, 'created': '2026-11-03T00:00:00Z', 'image_id': 'sha256:new'},
            {**CONTAINER, 'name': 'job', 'state': 'exited'},
        ])
        with closing(sqlite3.connect(':memory:')) as db:
            for sample in (first, second, second, first):
                observe(db, sample, dt.datetime.fromisoformat(sample['collected_at']))
            result = history(db, 'vlyntro-dev')
        self.assertEqual([(row[4], row[5]) for row in result],
                         [('sha256:new', 'Replacement observed'), ('sha256:old', 'First seen')])

    def test_dashboard_escapes_host_content_and_shows_recorded_releases(self):
        data = snapshot(containers=[{**CONTAINER, 'name': '<script>'}])
        data['deployments'] = [{'name': 'CRM', 'at': NOW.isoformat(),
                                'revision': 'a' * 40, 'event': 'Recorded deployment'}]
        page = render_host(data, [], 'live')
        self.assertIn('Recorded deployment', page)
        self.assertIn('&lt;script&gt;', page)
        self.assertNotIn('<script>', page)


if __name__ == '__main__':
    unittest.main()
