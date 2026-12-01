import { createServer } from 'node:http';

const endpoint = process.env.SAGEARC_REGION_RELAY || '';
if (!/^wss:\/\/[a-z0-9-]+\.trycloudflare\.com\/r\/[a-zA-Z0-9_-]{40,60}$/.test(endpoint)) {
  throw new Error('Temporary region relay unavailable');
}

const server = createServer((request, response) => response.writeHead(405).end());
server.on('connect', (request, socket, head) => {
  if (!/^(\[[a-fA-F0-9:]+\]|[A-Za-z0-9.-]+):(443|80|5228)$/.test(request.url)) {
    socket.end('HTTP/1.1 403 Forbidden\r\n\r\n');
    return;
  }
  const relay = new WebSocket(endpoint);
  relay.binaryType = 'arraybuffer';
  let active = false;
  const timer = setTimeout(() => socket.destroy(), 16000);
  socket.pause();
  socket.on('close', () => {
    clearTimeout(timer);
    relay.close();
  });
  socket.on('error', () => socket.destroy());
  relay.addEventListener('open', () => relay.send(request.url), { once: true });
  relay.addEventListener('error', () => socket.destroy(), { once: true });
  relay.addEventListener('close', () => socket.end(), { once: true });
  relay.addEventListener('message', event => {
    if (!active) {
      clearTimeout(timer);
      if (event.data !== 'ok') {
        socket.end('HTTP/1.1 502 Bad Gateway\r\n\r\n');
        return;
      }
      active = true;
      socket.write('HTTP/1.1 200 Connection established\r\n\r\n');
      if (head.length) relay.send(head);
      socket.on('data', data => {
        if (relay.readyState === WebSocket.OPEN) relay.send(data);
      });
      socket.resume();
      return;
    }
    if (event.data instanceof ArrayBuffer) socket.write(Buffer.from(event.data));
  });
});
server.listen(29831, '127.0.0.1');
