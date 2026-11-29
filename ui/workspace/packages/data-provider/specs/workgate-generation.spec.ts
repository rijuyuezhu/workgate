import { workgateFetch } from '../src/workgate-session';
import {
  startNativeGeneration,
  getNativeGeneration,
  attachNativeGeneration,
  abortNativeGeneration,
  nativeGenerationEvents,
} from '../src/workgate-generation';

jest.mock('../src/workgate-session', () => ({ workgateFetch: jest.fn() }));
const fetchMock = jest.mocked(workgateFetch);
const root = '/api/ui/chat/generations';
const state = {
  runId: 'run_a',
  streamId: 'run_a',
  conversationId: 'chat',
  userMessageId: 'user-1',
  responseMessageId: 'response-1',
  generationCreatedAt: 123,
  generationProtocolVersion: 2,
  status: 'running',
};
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
function eventStream(chunks: string[] | Uint8Array[]) {
  const encoder = new TextEncoder();
  return new Response(
    new ReadableStream({
      start(controller) {
        for (const chunk of chunks)
          controller.enqueue(typeof chunk === 'string' ? encoder.encode(chunk) : chunk);
        controller.close();
      },
    }),
    { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } },
  );
}
async function collect(after = '0') {
  const events = [];
  for await (const event of nativeGenerationEvents('run_a', after)) events.push(event);
  return events;
}

beforeEach(() => fetchMock.mockReset());

test('start, status, attach and abort use the native generation protocol and preserve request id', async () => {
  fetchMock.mockImplementation(async () => json(state));
  const signal = new AbortController().signal;
  const turn = {
    text: 'hello',
    clientRequestId: 'stable-id',
    endpoint: 'Lab Channel',
    model: 'model',
  };
  expect(await startNativeGeneration(turn, signal)).toEqual(state);
  expect(fetchMock).toHaveBeenNthCalledWith(
    1,
    root,
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify(turn),
      signal,
      headers: expect.objectContaining({ 'X-LibreChat-Generation-Protocol': '2' }),
    }),
  );
  expect(() => startNativeGeneration({ ...turn, clientRequestId: '' })).toThrow('stable');
  await getNativeGeneration('a/b');
  await attachNativeGeneration('a/b');
  await abortNativeGeneration('a/b');
  expect(fetchMock.mock.calls.slice(1).map(([url, options]) => [url, options?.method])).toEqual([
    [root + '/a%2Fb', 'GET'],
    [root + '/a%2Fb/attach', 'POST'],
    [root + '/a%2Fb/abort', 'POST'],
  ]);
});

test('preserves server conflict identity instead of starting another run', async () => {
  fetchMock.mockResolvedValue(json(state, 409));
  await expect(
    startNativeGeneration({ text: 'hello', clientRequestId: 'stable-id' }),
  ).rejects.toMatchObject({
    response: { status: 409, data: state },
  });
});

test('replays split UTF-8 frames, heartbeats, CRLF and exact 64-bit cursors', async () => {
  const bytes = new TextEncoder().encode(
    ': heartbeat\r\n\r\nid: 9007199254740993\r\ndata: {"text":"你好"}\r\n\r\nid: 9007199254740997\ndata: {"final":true}\n\n',
  );
  fetchMock.mockResolvedValue(eventStream(Array.from(bytes, (byte) => Uint8Array.of(byte))));
  expect(await collect('9007199254740992')).toEqual([
    { id: '9007199254740993', data: { text: '你好' } },
    { id: '9007199254740997', data: { final: true } },
  ]);
  expect(fetchMock).toHaveBeenCalledWith(
    root + '/run_a/events?after=9007199254740992',
    expect.objectContaining({
      headers: { Accept: 'text/event-stream', 'X-LibreChat-Generation-Protocol': '2' },
    }),
  );
});

test.each([
  ['id: 2\ndata: {"x":1}\n\nid: 2\ndata: {}\n\n', 'Invalid native generation event id'],
  ['data: {}\n\n', 'Invalid native generation event id'],
  ['id: 1\ndata: []\n\n', 'Invalid native generation event'],
  ['id: 1\ndata: {}\n', 'Truncated native generation event'],
  ['id: 9223372036854775808\ndata: {}\n\n', 'Invalid native generation event id'],
])('rejects malformed and incomplete journal frames', async (frame, error) => {
  fetchMock.mockResolvedValue(eventStream([frame]));
  await expect(collect()).rejects.toThrow(error);
});

test('rejects invalid cursors before issuing a request and does not infer completion from EOF', async () => {
  await expect(collect('1e6')).rejects.toThrow('Invalid native generation cursor');
  expect(fetchMock).not.toHaveBeenCalled();
  fetchMock.mockResolvedValue(eventStream([': heartbeat\n\n']));
  expect(await collect()).toEqual([]);
});

test('releases the reader when the consumer stops before EOF', async () => {
  const cancel = jest.fn();
  const encoder = new TextEncoder();
  fetchMock.mockResolvedValue(
    new Response(
      new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode('id: 1\ndata: {}\n\n'));
        },
        cancel,
      }),
      { headers: { 'Content-Type': 'text/event-stream' } },
    ),
  );
  const stream = nativeGenerationEvents('run_a');
  expect((await stream.next()).value).toEqual({ id: '1', data: {} });
  await stream.return(undefined);
  expect(cancel).toHaveBeenCalledTimes(1);
});

test('rejects non-stream responses and preserves HTTP status', async () => {
  fetchMock.mockResolvedValueOnce(json({ error: 'Forbidden' }, 403));
  await expect(collect()).rejects.toMatchObject({ response: { status: 403 } });
  fetchMock.mockResolvedValueOnce(json({ final: true }));
  await expect(collect()).rejects.toThrow('Invalid native generation event stream');
});

test('rejects oversized unfinished and complete frames', async () => {
  const large = 'x'.repeat(1024 * 1024 + 1);
  fetchMock.mockResolvedValueOnce(eventStream([large]));
  await expect(collect()).rejects.toThrow('frame too large');
  fetchMock.mockResolvedValueOnce(eventStream(['id: 1\ndata: ' + large + '\n\n']));
  await expect(collect()).rejects.toThrow('frame too large');
});

test('resumes a disconnected journal at the exact last delivered cursor', async () => {
  const { followNativeGeneration } = await import('../src/workgate-generation');
  fetchMock
    .mockResolvedValueOnce(eventStream(['id: 9007199254740993\ndata: {"text":"a"}\n\n']))
    .mockResolvedValueOnce(
      eventStream([
        'id: 9007199254740994\ndata: {"text":"b"}\n\nid: 9007199254740995\ndata: {"final":true}\n\n',
      ]),
    );
  const events = [];
  for await (const event of followNativeGeneration('run_a', new AbortController().signal, {
    retryDelays: [0],
  }))
    events.push(event);
  expect(events.map((event) => event.id)).toEqual([
    '9007199254740993',
    '9007199254740994',
    '9007199254740995',
  ]);
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
    root + '/run_a/events?after=0',
    root + '/run_a/events?after=9007199254740993',
  ]);
});

test('replays a truncated frame without delivering a partial event', async () => {
  const { followNativeGeneration } = await import('../src/workgate-generation');
  fetchMock
    .mockResolvedValueOnce(eventStream(['id: 1\ndata: {"text":"a"}\n\nid: 2\ndata: {"final":']))
    .mockResolvedValueOnce(eventStream(['id: 2\ndata: {"final":true}\n\n']));
  const events = [];
  for await (const event of followNativeGeneration('run_a', new AbortController().signal, {
    retryDelays: [0],
  }))
    events.push(event);
  expect(events.map((event) => event.id)).toEqual(['1', '2']);
  expect(fetchMock.mock.calls[1][0]).toBe(root + '/run_a/events?after=1');
});

test('fails closed on a forbidden read, and does not mistake EOF for completion', async () => {
  const { followNativeGeneration } = await import('../src/workgate-generation');
  const collect = async () => {
    for await (const _event of followNativeGeneration('run_a', new AbortController().signal, {
      retryDelays: [0],
    })) {
      /* drain */
    }
  };
  fetchMock.mockResolvedValueOnce(json({ error: 'Forbidden' }, 403));
  await expect(collect()).rejects.toMatchObject({ response: { status: 403 } });
  expect(fetchMock).toHaveBeenCalledTimes(1);
  fetchMock.mockReset().mockImplementation(async () => eventStream([]));
  await expect(collect()).rejects.toThrow('without a final event');
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

test('aborting the follower stops retrying without a final event or mutation', async () => {
  const { followNativeGeneration } = await import('../src/workgate-generation');
  const controller = new AbortController();
  fetchMock.mockResolvedValueOnce(eventStream(['id: 1\ndata: {"text":"a"}\n\n']));
  const stream = followNativeGeneration('run_a', controller.signal, { retryDelays: [10000] });
  expect((await stream.next()).value).toEqual({ id: '1', data: { text: 'a' } });
  controller.abort();
  expect((await stream.next()).done).toBe(true);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});
