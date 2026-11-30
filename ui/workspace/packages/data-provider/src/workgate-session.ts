/** Use the existing Workgate browser session rather than a second bearer credential. */
const API = '/api/ui/';
const SESSION = API + 'chat/session';
const BINDING = 'x-workgate-ui-binding';
const CSRF = 'x-workgate-ui-csrf';
const BINDING_KEY = 'workgate-ui-session-binding';

export type WorkgateSession = {
  owner: string;
  scopes: string[];
  authMode: 'none' | 'oauth';
  nativeUiPath: string;
  csrfCookieName: string;
  memoryAvailable?: boolean;
};

let csrfCookieName: string | undefined;

/** Only same-origin native routes may receive Workgate's companion headers. */
export function isWorkgateApi(url?: string): boolean {
  if (typeof window === 'undefined' || !url) return false;
  try {
    const target = new URL(url, document.baseURI);
    return target.origin === window.location.origin && target.pathname.startsWith(API);
  } catch {
    return false;
  }
}

function bindingHeaders(): Record<string, string> {
  try {
    const binding = window.localStorage.getItem(BINDING_KEY) ?? '';
    return /^[A-Za-z0-9_-]{43,128}$/.test(binding) ? { [BINDING]: binding } : {};
  } catch {
    return {};
  }
}

function cookie(name: string): string | undefined {
  return document.cookie
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith(name + '='))
    ?.slice(name.length + 1);
}

/** Return identity and public cookie metadata only; never mint or expose a token. */
export async function getWorkgateSession(signal?: AbortSignal): Promise<WorkgateSession> {
  const response = await fetch(new URL(SESSION, window.location.origin).href, {
    headers: { Accept: 'application/json', ...bindingHeaders() },
    credentials: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    ...(signal ? { signal } : {}),
  });
  if (!response.ok) throw new Error('Workgate session unavailable (' + response.status + ')');
  const session = (await response.json()) as WorkgateSession;
  if (!/^workgate-ui-csrf-[a-f0-9]{12}$/.test(session.csrfCookieName)) {
    throw new Error('Invalid Workgate CSRF cookie name');
  }
  csrfCookieName = session.csrfCookieName;
  return session;
}

export async function workgateSessionHeaders(
  url?: string,
  method = 'GET',
): Promise<Record<string, string>> {
  if (!isWorkgateApi(url)) return {};
  if (['GET', 'HEAD', 'OPTIONS'].includes(method.toUpperCase())) return bindingHeaders();
  if (csrfCookieName === undefined) await getWorkgateSession();
  const csrf = csrfCookieName === undefined ? undefined : cookie(csrfCookieName);
  return { ...bindingHeaders(), ...(csrf ? { [CSRF]: csrf } : {}) };
}

export async function workgateFetch(url: string, options: RequestInit = {}): Promise<Response> {
  if (!isWorkgateApi(url)) throw new Error('Expected a same-origin Workgate API URL');
  const headers = new Headers(options.headers);
  headers.delete('Authorization');
  headers.delete(BINDING);
  headers.delete(CSRF);
  for (const [name, value] of Object.entries(await workgateSessionHeaders(url, options.method))) {
    headers.set(name, value);
  }
  return fetch(url, { ...options, headers, credentials: 'same-origin', redirect: 'error' });
}
