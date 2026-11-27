"""Bounded, authenticated Unix-socket protocol between the web app and executor."""
import json
import socket

REQUEST_LIMIT = 256 * 1024
REPLY_LIMIT = 4 * 1024 * 1024
ACTIONS = {
    'start': 'Start',
    'stop': 'Stop',
    'restart': 'Restart',
    'redeploy': 'Redeploy',
    'backup': 'Create backup',
    'archive': 'Archive',
    'restore': 'Restore archive',
}


class ControlError(Exception):
    pass


def call(path, assertion, route, **fields):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(7)
            conn.connect(path)
            data = json.dumps({'assertion': assertion, 'route': route, **fields}).encode()
            if len(data) >= REQUEST_LIMIT:
                raise ControlError('Request exceeds the executor limit')
            conn.sendall(data + b'\n')
            with conn.makefile('rb') as stream:
                line = stream.readline(REPLY_LIMIT + 1)
            if not line.endswith(b'\n') or len(line) > REPLY_LIMIT:
                raise ControlError('Invalid response from the executor')
            response = json.loads(line)
    except (OSError, ValueError) as error:
        raise ControlError('Execution service is unavailable') from error
    if 'error' in response:
        raise ControlError(response['error'])
    return response['result']
