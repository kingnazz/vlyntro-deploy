export function GET(request) {
  if (request.headers.has('authorization')) {
    return new Response('A proxy credential reached the application', { status: 500 });
  }
  return Response.json({ status: 'ok' });
}
