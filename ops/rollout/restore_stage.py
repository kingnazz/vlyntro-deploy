"""Restore a pinned recovery point without mounting root-owned credential files into the image."""
from pathlib import Path
import sys

import backups
from executor import controller_identity


def main():
    try:
        repository, password = (value.strip() for value in sys.stdin.read().split('\0'))
        if not repository or not password:
            raise ValueError('missing recovery credentials')
        state = Path('/state')
        result = backups.restore_controller(repository, password, state, snapshot=sys.argv[1])
        if result['broken'] is not None or not result['identity']:
            sys.exit('Restore failed: journal is broken or controller identity is missing')
        identity = controller_identity(state / 'controller-identity.json')
        if identity.sign_public != sys.argv[2]:
            sys.exit('Restore failed: controller identity differs from live production')
    except Exception:
        sys.exit('Restore failed: check the recovery point and off-host repository access')
    print(f'PASS journal chain verified ({result["entries"]} entries)')
    print('PASS controller identity restored and matches live production')


if __name__ == '__main__':
    main()
