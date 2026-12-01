import { setTimeout as delay } from 'node:timers/promises';

const origin = 'https://cloud-phone-session-test.invalid/';
const name = 'cloud_phone_probe';
const httpOrigin = 'http://127.0.0.1:9222';
let target;
const deadline = Date.now() + 35_000;

while (Date.now() < deadline) {
  try {
    const response = await fetch(httpOrigin + '/json', { signal: AbortSignal.timeout(2500) });
    if (response.ok) {
      const pages = await response.json();
      target = pages.find(page => page.type === 'page' && page.webSocketDebuggerUrl);
      if (target) break;
    }
  } catch {
    // Chrome can take a few seconds to expose its first page target.
  }
  await delay(750);
}
if (!target) throw new Error('Chrome DevTools target unavailable');

const targetUrl = new URL(target.webSocketDebuggerUrl);
if (targetUrl.protocol !== 'ws:' || targetUrl.port !== '9222' ||
    !['localhost', '127.0.0.1'].includes(targetUrl.hostname)) {
  throw new Error('Unexpected Chrome debugger origin');
}
targetUrl.hostname = '127.0.0.1';
const socket = new WebSocket(targetUrl);
await new Promise((resolve, reject) => {
  const timeout = setTimeout(() => reject(new Error('Chrome DevTools connection timed out')), 5000);
  socket.addEventListener('open', () => { clearTimeout(timeout); resolve(); }, { once: true });
  socket.addEventListener('error', () => { clearTimeout(timeout); reject(new Error('Chrome DevTools socket failed')); }, { once: true });
});
let nextId = 0;
function request(method, params) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    function reply(event) {
      const data = JSON.parse(event.data);
      if (data.id !== id) return;
      clearTimeout(timeout);
      socket.removeEventListener('message', reply);
      if (data.error) reject(new Error(method + ' failed'));
      else resolve(data.result);
    }
    const timeout = setTimeout(() => {
      socket.removeEventListener('message', reply);
      reject(new Error(method + ' timed out'));
    }, 6000);
    socket.addEventListener('message', reply);
    socket.send(JSON.stringify({ id, method, params }));
  });
}

try {
  if (process.argv[2] === 'seed') {
    await request('Network.setCookie', {
      url: origin, name, value: 'fixture', secure: true, httpOnly: true,
      sameSite: 'Lax', expires: Math.floor(Date.now() / 1000) + 86_400,
    });
  }
  const result = await request('Network.getCookies', { urls: [origin] });
  const found = result.cookies.some(cookie => cookie.name === name && cookie.value === 'fixture' && !cookie.session);
  process.stdout.write(found ? 'preserved' : 'missing');
} finally {
  socket.close();
}
