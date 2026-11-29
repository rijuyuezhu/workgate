const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

test('activation recovery only reloads top-level clients in the chat scope', async () => {
  const listeners = new Map();
  const pinged = [];
  const reloaded = [];
  const scope = 'https://workgate.example/ui/chat/';
  const client = (id, url, frameType = 'top-level') => ({
    id, url, frameType,
    postMessage: () => pinged.push(id),
    navigate: async () => reloaded.push(id),
  });
  const clients = [
    client('chat', scope + 'c/new'),
    client('native', 'https://workgate.example/ui/'),
    client('neighbor', 'https://workgate.example/ui/chat-other/'),
    client('nested', scope, 'nested'),
  ];
  runInNewContext(readFileSync(join(__dirname, 'heal.js'), 'utf8'), {
    self: {
      registration: { scope },
      clients: { claim: async () => {}, matchAll: async () => clients },
      addEventListener: (type, fn) => listeners.set(type, fn),
    },
    setTimeout: (fn) => queueMicrotask(fn),
  });
  let activation;
  listeners.get('activate')({ waitUntil: (promise) => { activation = promise; } });
  await activation;
  assert.deepEqual(pinged, ['chat']);
  assert.deepEqual(reloaded, ['chat']);
});
