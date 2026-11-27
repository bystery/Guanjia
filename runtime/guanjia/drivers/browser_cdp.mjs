import { createInterface } from 'node:readline';

const url = new URL(process.argv[2]);
if (url.protocol !== 'ws:' || url.hostname !== '127.0.0.1' || !url.port
    || !/^\/devtools\/page\/[a-z0-9_-]+$/i.test(url.pathname)) {
  throw new Error('Expected a local browser page target (ws://127.0.0.1:<port>/devtools/page/<id>)');
}

function failWrite(error) {
  process.stderr.write(`browser_cdp: stdout write failed: ${error && error.message || error}\n`);
  process.exit(1);
}

function writeFrame(data) {
  // The Python side reads one JSON line per CDP frame: keep each frame in a
  // single write and only report failure when stdout itself rejects the write.
  try {
    const text = typeof data === 'string' ? data : Buffer.from(data).toString('utf8');
    process.stdout.write(JSON.stringify(text) + '\n', error => {
      if (error) failWrite(error);
    });
  } catch (error) {
    failWrite(error);
  }
}

const socket = new WebSocket(url);
// Binary CDP frames must arrive as ArrayBuffer so they can be decoded to UTF-8
// text instead of being dropped or replaced with a placeholder.
socket.binaryType = 'arraybuffer';
const input = createInterface({ input: process.stdin });
socket.addEventListener('open', () => process.stdout.write('ready\n'), { once: true });
socket.addEventListener('message', ({ data }) => writeFrame(data));
socket.addEventListener('error', () => process.exit(1));
socket.addEventListener('close', () => process.exit(0));
input.on('line', line => socket.send(line));
input.on('close', () => socket.close());
