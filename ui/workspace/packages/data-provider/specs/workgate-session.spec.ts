import { conversationTags, addTagToConversation } from '../src/api-endpoints';

const origin = 'https://workgate.example';
const binding = 'b'.repeat(43);
const cookieName = 'workgate-ui-csrf-123456789abc';
const session = {
  owner: 'alice',
  scopes: ['shell:read'],
  authMode: 'oauth',
  nativeUiPath: '/ui',
  csrfCookieName: cookieName,
};

describe('Workgate native browser session', () => {
  let fetchMock: jest.SpyInstance;
  let cookieValue = '';
  let storedBinding = binding;

  beforeEach(() => {
    jest.resetModules();
    cookieValue = cookieName + '=csrf-value; workgate-ui-csrf-000000000000=foreign';
    storedBinding = binding;
    Object.defineProperty(global, 'window', {
      configurable: true,
      value: {
        location: { origin },
        localStorage: {
          getItem: (key: string) => (key === 'workgate-ui-session-binding' ? storedBinding : null),
        },
      },
    });
    Object.defineProperty(global, 'document', {
      configurable: true,
      value: {
        baseURI: origin + '/chat/',
        get cookie() {
          return cookieValue;
        },
      },
    });
    fetchMock = jest
      .spyOn(global, 'fetch')
      .mockImplementation(async () => new Response(JSON.stringify(session), { status: 200 }));
  });

  afterEach(() => {
    Reflect.deleteProperty(global, 'window');
    Reflect.deleteProperty(global, 'document');
    fetchMock.mockRestore();
  });

  it('uses native bookmark paths, safely encoding identifiers', () => {
    expect(conversationTags()).toBe('/api/ui/chat/tags');
    expect(conversationTags('a/b')).toBe('/api/ui/chat/tags/a%2Fb');
    expect(addTagToConversation('a/b')).toBe('/api/ui/chat/tags/convo/a%2Fb');
  });

  it('attaches binding only to the resolved same-origin native API', async () => {
    const { workgateSessionHeaders, isWorkgateApi } = await import('../src/workgate-session');
    expect(isWorkgateApi(origin + '/api/ui/chat/tags')).toBe(true);
    for (const path of [
      'https://foreign.example/api/ui/chat/tags',
      '//foreign.example/api/ui/chat/tags',
      '/api/ui-extra/chat/tags',
      'api/ui/chat/tags',
      '/api/ui/../oauth/token',
    ]) {
      expect(isWorkgateApi(path)).toBe(false);
      expect(await workgateSessionHeaders(path, 'POST')).toEqual({});
    }
    expect(await workgateSessionHeaders('/api/ui/chat/tags')).toEqual({
      'x-workgate-ui-binding': binding,
    });
    expect(fetchMock).not.toHaveBeenCalled();
    storedBinding = 'invalid';
    expect(await workgateSessionHeaders('/api/ui/chat/tags')).toEqual({});
  });

  it('discovers the exact origin-scoped CSRF cookie and reads rotations live', async () => {
    const { workgateSessionHeaders, getWorkgateSession } = await import('../src/workgate-session');
    expect(await getWorkgateSession()).toEqual(session);
    expect(fetchMock).toHaveBeenCalledWith(origin + '/api/ui/chat/session', {
      headers: { Accept: 'application/json', 'x-workgate-ui-binding': binding },
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
    });
    expect(await workgateSessionHeaders('/api/ui/chat/tags', 'PUT')).toEqual({
      'x-workgate-ui-binding': binding,
      'x-workgate-ui-csrf': 'csrf-value',
    });
    cookieValue = cookieName + '=rotated';
    expect(await workgateSessionHeaders('/api/ui/chat/tags', 'delete')).toEqual({
      'x-workgate-ui-binding': binding,
      'x-workgate-ui-csrf': 'rotated',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    cookieValue = '';
    expect(await workgateSessionHeaders('/api/ui/chat/tags', 'POST')).toEqual({
      'x-workgate-ui-binding': binding,
    });
  });

  it('bootstraps writes but fails closed when the session is unavailable', async () => {
    const { workgateSessionHeaders } = await import('../src/workgate-session');
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 401 }));
    await expect(workgateSessionHeaders('/api/ui/chat/tags', 'POST')).rejects.toThrow('401');
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ...session, csrfCookieName: 'other-cookie' })),
    );
    await expect(workgateSessionHeaders('/api/ui/chat/tags', 'POST')).rejects.toThrow(
      'Invalid Workgate CSRF cookie name',
    );
  });

  it('does not forward an upstream bearer or forged companion headers', async () => {
    const { workgateFetch } = await import('../src/workgate-session');
    await workgateFetch('/api/ui/chat/tags', {
      headers: {
        Authorization: 'Bearer stale',
        'x-workgate-ui-binding': 'forged',
        'x-workgate-ui-csrf': 'forged',
        Accept: 'application/json',
      },
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/ui/chat/tags');
    expect(new Headers(init?.headers).get('Authorization')).toBeNull();
    expect(new Headers(init?.headers).get('x-workgate-ui-binding')).toBe(binding);
    expect(new Headers(init?.headers).get('x-workgate-ui-csrf')).toBeNull();
    expect(init?.credentials).toBe('same-origin');
    expect(init?.redirect).toBe('error');
    await expect(workgateFetch('https://foreign.example/api/ui/chat/tags')).rejects.toThrow(
      'same-origin',
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('native Axios request transport', () => {
  it('does not send bearer credentials or follow redirects, including with an explicit base URL', async () => {
    jest.resetModules();
    Object.defineProperty(global, 'window', {
      configurable: true,
      value: {
        location: { origin, href: origin + '/chat/' },
        localStorage: { getItem: () => binding },
      },
    });
    Object.defineProperty(global, 'document', {
      configurable: true,
      value: { baseURI: origin + '/chat/', cookie: cookieName + '=csrf-value' },
    });
    const calls: Request[] = [];
    const fetchMock = jest.spyOn(global, 'fetch').mockImplementation(async (input) => {
      if (typeof input === 'string') return new Response(JSON.stringify(session));
      calls.push(input as Request);
      return new Response(JSON.stringify([{ tag: 'topic' }]), {
        headers: { 'Content-Type': 'application/json' },
      });
    });
    try {
      const axios = (await import('axios')).default;
      const request = (await import('../src/request')).default;
      axios.defaults.headers.common.Authorization = 'Bearer obsolete';
      expect(await request.get(origin + '/api/ui/chat/tags')).toEqual([{ tag: 'topic' }]);
      expect(calls).toHaveLength(1);
      expect(calls[0].redirect).toBe('error');
      expect(calls[0].credentials).toBe('same-origin');
      expect(calls[0].headers.get('Authorization')).toBeNull();
      expect(calls[0].headers.get('x-workgate-ui-binding')).toBe(binding);
      await request.get('/chat/tags', { baseURL: origin + '/api/ui' });
      expect(calls[1].headers.get('x-workgate-ui-binding')).toBe(binding);
    } finally {
      fetchMock.mockRestore();
      Reflect.deleteProperty(global, 'window');
      Reflect.deleteProperty(global, 'document');
    }
  });
});
