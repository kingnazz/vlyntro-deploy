// Read-only static server for a built Vite/React site. No dependencies; runs as an unprivileged user on a
// read-only root filesystem. Hashed assets are cached for a year; index.html is revalidated on every request, so a
// rollback is visible immediately. Unknown extensionless paths fall back to index.html for client-side routing.
import { createServer } from 'node:http';
import { createReadStream } from 'node:fs';
import { stat } from 'node:fs/promises';
import { extname, join, normalize, sep } from 'node:path';

const ROOT = normalize(process.env.STATIC_ROOT || '/app/dist') + sep;
const PORT = Number(process.env.PORT || 8080);
const TYPES = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp', '.avif': 'image/avif',
  '.ico': 'image/x-icon', '.woff2': 'font/woff2', '.woff': 'font/woff', '.txt': 'text/plain; charset=utf-8',
  '.xml': 'application/xml', '.webmanifest': 'application/manifest+json', '.map': 'application/json',
};
const SECURITY = { 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'strict-origin-when-cross-origin' };

async function file(path) {
  try {
    const info = await stat(path);
    return info.isFile() ? info : null;
  } catch {
    return null;
  }
}

createServer(async (request, response) => {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    response.writeHead(405, { Allow: 'GET, HEAD', ...SECURITY }).end();
    return;
  }
  let pathname;
  try {
    pathname = decodeURIComponent(new URL(request.url, 'http://localhost').pathname);
  } catch {
    response.writeHead(400, SECURITY).end();
    return;
  }
  if (pathname === '/health') {
    response.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...SECURITY })
      .end(request.method === 'HEAD' ? undefined : '{"status":"ok"}');
    return;
  }
  let target = normalize(join(ROOT, pathname));
  if (!target.startsWith(ROOT) || pathname.includes('\0')) {
    response.writeHead(404, SECURITY).end();
    return;
  }
  let info = await file(target);
  if (!info && (await file(join(target, 'index.html')))) {
    target = join(target, 'index.html');
    info = await file(target);
  }
  let status = 200;
  if (!info) {
    if (extname(pathname)) {
      response.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8', ...SECURITY }).end('Not found');
      return;
    }
    target = ROOT + 'index.html';
    info = await file(target);
    if (!info) {
      response.writeHead(404, SECURITY).end();
      return;
    }
  }
  const hashed = target.startsWith(ROOT + 'assets' + sep);
  response.writeHead(status, {
    'Content-Type': TYPES[extname(target).toLowerCase()] || 'application/octet-stream',
    'Content-Length': info.size,
    'Cache-Control': hashed ? 'public, max-age=31536000, immutable' : 'no-cache',
    ...SECURITY,
  });
  if (request.method === 'HEAD') {
    response.end();
    return;
  }
  createReadStream(target).on('error', () => response.destroy()).pipe(response);
}).listen(PORT, '0.0.0.0');
