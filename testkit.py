"""Shared harness: a real controller and agents connected over Unix sockets."""
import json
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import agent as agent_module
import executor
import fixtures

OP = 'operator@example.test'
VIEW = 'viewer@example.test'


class Harness:
    def __init__(self, local_policy=None):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.access = SimpleNamespace(identity=lambda value: value if value in (OP, VIEW) else None, operators={OP})
        self.executor = executor.build(self.root, self.access, local_policy, self.root / 'backups', operations=bool(local_policy),
                                       local=bool(local_policy))
        self.socket = self.root / 'agent.sock'
        self.server = executor.serve(self.socket, executor.AgentRequestHandler, self.executor)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.agents = {}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.directory.cleanup()

    def request(self, route, auth=OP, **fields):
        return self.executor.handle({'route': route, 'assertion': auth, **fields})

    def write_policy(self, server, projects, operations=True):
        path = self.root / f'{server}-policy.json'
        path.write_text(json.dumps({'server': server, 'operations': operations, 'projects': projects}))
        path.chmod(0o644)
        return path

    def add_agent(self, server, projects=None, collector=None, register=True, **fields):
        if register:
            spec = fixtures.SERVERS.get(server, {})
            self.request('register', host=server, label=spec.get('label', server),
                         environment=fields.get('environment', spec.get('environment', 'development')),
                         provider=spec.get('provider', ''), location=spec.get('location', ''))
        code = self.request('enroll-code', server=server)
        policy = self.write_policy(server, projects or {})
        state = agent_module.State(self.root / f'{server}-state')
        instance = agent_module.Agent(state, policy, agent_module.UnixTransport(str(self.socket)), check_owner=False,
                                      collector=collector or (lambda: fixtures.snapshot(server, int(time.time()))))
        instance.enroll(server, code['code'], code['controller_fingerprint'])
        self.agents[server] = instance
        return instance

    def confirm(self, server, project, action, args=None):
        draft = self.request('review', server=server, project=project, action=action, args=args or {})
        self.request('confirm', id=draft['id'], confirmation=draft['phrase'])
        return draft

    def job(self, job_id):
        return self.request('job', id=job_id)

    def development_rule(self, actions, **extra):
        return {'environment': 'development', 'service': 'app', 'files': ['/srv/x/compose.yaml'],
                'compose_fingerprint': 'a' * 64, 'actions': actions, **extra}


def harness(test, **kwargs):
    instance = Harness(**kwargs)
    test.addCleanup(instance.close)
    return instance


__all__ = ['Harness', 'harness', 'OP', 'VIEW', 'SimpleNamespace']
