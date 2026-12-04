"""Write the platform manifest for the disposable static (Vite) build."""
import hashlib
import json
import sys

HEALTH = ('fetch("http://127.0.0.1:8080/health",{signal:AbortSignal.timeout(3000)})'
          '.then(r=>{if(r.status!==200)process.exit(1)}).catch(()=>process.exit(1))')


def release(repository, sha, run, image, root='ops/reference-static'):
    repository = repository.lower()
    name = 'repo-' + hashlib.sha256(repository.encode()).hexdigest()[:24]
    manifest = {
        'schema': 'vlyntro.package/v1', 'category': 'app', 'name': name, 'version': sha,
        'title': 'Static reference', 'source': {'repository': repository, 'revision': sha},
        'images': {'web': image}, 'public': {'service': 'web', 'roles': ['app', 'custom'], 'primary': 'app'},
        'services': {'web': {'image': 'web', 'port': 8080, 'health': '/health', 'read_only': True,
                             'healthcheck': ['CMD', 'node', '-e', HEALTH],
                             # Natively the server and its health check use about 20 MB. Under AMD64 emulation on the
                             # arm64 CI runner they peak near 180 MB, and 128 MB was OOM-killed, so it matches Next.js.
                             'resources': {'demo': {'cpus': 0.5, 'mem_limit': '256m', 'pids_limit': 64}}}},
    }
    return {'repository': repository, 'commit': sha, 'run': run, 'image': image, 'root': root,
            'framework': 'static', 'platform': 'linux/amd64', 'manifest': manifest}


if __name__ == '__main__':
    repo, commit, run_id, digest = sys.argv[1:]
    print(json.dumps(release(repo, commit, int(run_id), digest)))
