// Node.js server reference for Vlyntro Deploy. Hono on Node's HTTP server: listens on PORT (3000) on every interface,
// answers /health without touching a database, writes nothing to disk and stops cleanly on SIGTERM, so it runs as an
// unprivileged user on a read-only root filesystem.
import { serve } from '@hono/node-server';
import { Hono } from 'hono';

const PORT = Number(process.env.PORT || 3000);
const app = new Hono();

app.use(async (context, next) => {
  await next();
  context.header('X-Content-Type-Options', 'nosniff');
  context.header('Referrer-Policy', 'strict-origin-when-cross-origin');
  context.header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
});

app.get('/health', (context) => {
  // The access gate must never pass its own credential through to the application.
  if (context.req.header('authorization')) {
    return context.text('A proxy credential reached the application', 500);
  }
  context.header('Cache-Control', 'no-store');
  return context.json({ status: 'ok' });
});

app.get('/', (context) => context.html(
  '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
  + '<title>Node.js reference</title><style>body{margin:0;font:16px/1.5 system-ui,sans-serif;background:#f7f1e6;color:#2b2118}'
  + 'main{max-width:40rem;margin:0 auto;padding:4rem 1rem}h1{font-size:2rem;margin:0 0 .5rem}</style></head>'
  + '<body><main><h1>Node.js reference</h1><p>A Hono server built on the Mac Studio and run by Vlyntro Deploy.</p></main></body></html>'));

const server = serve({ fetch: app.fetch, port: PORT, hostname: '0.0.0.0' });

for (const signal of ['SIGTERM', 'SIGINT']) {
  process.once(signal, () => server.close(() => process.exit(0)));
}
