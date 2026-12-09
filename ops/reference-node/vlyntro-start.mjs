// Runs the package.json "start" script for Vlyntro Deploy and passes stop signals on to it. Neither `npm start` (which
// writes logs under a read-only root) nor `node --run start` (which does not forward SIGTERM) fits a container, so a
// stop would otherwise kill the server without letting it close its connections. No dependencies; writes nothing.
import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { constants } from 'node:os';
import { delimiter, join } from 'node:path';

const scripts = JSON.parse(readFileSync('package.json', 'utf8')).scripts || {};
if (typeof scripts.start !== 'string' || !scripts.start.trim()) {
  console.error('package.json needs a "start" script');
  process.exit(1);
}
const child = spawn('/bin/sh', ['-c', scripts.start], {
  stdio: 'inherit',
  detached: true,
  env: { ...process.env, PATH: join(process.cwd(), 'node_modules', '.bin') + delimiter + process.env.PATH },
});
for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP']) {
  process.on(signal, () => {
    try {
      process.kill(-child.pid, signal);
    } catch {
      // The script has already exited.
    }
  });
}
child.on('exit', (code, signal) => process.exit(code ?? 128 + (constants.signals[signal] || 0)));
