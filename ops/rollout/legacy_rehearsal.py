"""Exercise the rollback image's real controller and database on a private staging volume."""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import threading

from access import Access
import executor
import schema


def rehearse(state, socket_path):
    """Use fleet initialization and the Unix request handler, without starting any worker or agent listener."""
    os.umask(0o077)
    identity_path = state / 'controller-identity.json'
    database_path = state / 'control.db'
    if not database_path.is_file() or not identity_path.is_file():
        raise RuntimeError('Rehearsal requires the restored database and controller identity')
    with (state / 'executor.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = sha256(identity_path.read_bytes()).digest()
        backups = state / 'backups'
        backups.mkdir(mode=0o700, exist_ok=True)
        access = Access('rollback-check', '0' * 64, 'viewer@example.invalid', '')
        controller = executor.build(state, access, None, backups, operations=False, local=False)
        with controller.store.connection() as db:
            if [row[0] for row in db.execute('PRAGMA quick_check')] != ['ok']:
                raise RuntimeError('Rollback controller database did not pass quick_check')
            _, broken = schema.verify_chain(db)
            if broken is not None:
                raise RuntimeError('Rollback controller journal verification failed')
        if sha256(identity_path.read_bytes()).digest() != identity:
            raise RuntimeError('Rollback controller changed the restored identity')
        if not isinstance(controller.overview(False), dict):
            raise RuntimeError('Rollback controller could not read the restored overview')

        # The Unix socket lives in the disposable container's private tmpfs. This single
        # unauthenticated request proves the real handler serves and refuses anonymous access.
        with executor.serve(socket_path, executor.RequestHandler, controller) as server:
            worker = threading.Thread(target=server.handle_request, daemon=True)
            worker.start()
            try:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(5)
                    client.connect(str(socket_path))
                    client.sendall(b'{"route":"overview"}\n')
                    with client.makefile('rb') as response:
                        result = json.loads(response.readline())
                if result != {'error': 'Cloudflare Access identity required'}:
                    raise RuntimeError('Rollback controller failed the anonymous refusal check')
            finally:
                worker.join(timeout=5)
        socket_path.unlink()
    print('PASS rollback_controller_started')
    print('PASS rollback_journal_and_identity')
    print('PASS rollback_anonymous_refused')


if __name__ == '__main__':
    rehearse(Path('/state'), Path('/tmp/rollback-control.sock'))
