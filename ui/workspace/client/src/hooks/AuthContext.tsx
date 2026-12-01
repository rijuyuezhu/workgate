import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import type { ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { getDefaultStore } from 'jotai';
import { useSetRecoilState } from 'recoil';
import {
  getWorkgateSession,
  workgateFetch,
  setTokenHeader,
  QueryKeys,
  SystemRoles,
  roleDefaults,
  PermissionTypes,
  Permissions,
} from 'librechat-data-provider';
import type { TUser, TRole, WorkgateSession } from 'librechat-data-provider';
import type { TAuthContext } from '~/common';
import {
  clearComposerDraftStorage,
  clearRetainedFileDeletions,
  openFileDeletionRetention,
} from '~/utils';
import { resetChatFilterSessionAtom } from '~/components/Conversations/chatFilters';
import store from '~/store';
import { nativeControlUrl } from '~/components/LSM/nativeControl';
import { setSessionPrincipal } from '~/utils/session';

const AuthContext = (import.meta.hot?.data?.__AuthContext ??
  createContext<TAuthContext | undefined>(undefined)) as React.Context<TAuthContext | undefined>;
if (import.meta.hot) {
  import.meta.hot.data.__AuthContext = AuthContext;
}

/** This is only a compatibility projection for the retained React components.
 * Authentication and authorization remain in the native Control API. */
function projectUser(session: WorkgateSession): TUser {
  return {
    id: session.owner,
    username: session.owner,
    name: session.owner,
    role: SystemRoles.USER,
    provider: 'workgate',
    email: '',
    avatar: '',
    createdAt: '',
    updatedAt: '',
  };
}

// Only advertise UI capabilities whose Workgate transports are connected.
function workspaceRoles(memoryAvailable: boolean) {
  const workspaceRole: TRole = {
    name: SystemRoles.USER,
    permissions: Object.fromEntries(
      Object.entries(roleDefaults[SystemRoles.USER].permissions).map(([feature, permissions]) => [
        feature,
        Object.fromEntries(
          Object.keys(permissions).map((permission) => [
            permission,
            (feature === PermissionTypes.BOOKMARKS && permission === Permissions.USE) ||
              (feature === PermissionTypes.MEMORIES && memoryAvailable) ||
              (feature === PermissionTypes.AGENTS &&
                (permission === Permissions.USE || permission === Permissions.CREATE)),
          ]),
        ),
      ]),
    ) as TRole['permissions'],
  };
  return { [SystemRoles.USER]: workspaceRole };
}

function AuthContextProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const setUser = useSetRecoilState(store.user);
  const setQueriesEnabled = useSetRecoilState(store.queriesEnabled);
  const [session, setSession] = useState<WorkgateSession>();
  const [isAuthReady, setIsAuthReady] = useState(false);
  const [error, setError] = useState<string>();
  const [retry, setRetry] = useState(0);
  const current = useRef<WorkgateSession>();
  const request = useRef<AbortController>();
  const leaving = useRef(false);
  const renew = useRef(0);
  const renewal = useRef<Promise<unknown>>();

  const clearAccount = useCallback(() => {
    setSessionPrincipal(undefined);
    setTokenHeader(undefined);
    setQueriesEnabled(false);
    setUser(undefined);
    queryClient.clear();
    getDefaultStore().set(resetChatFilterSessionAtom);
    clearRetainedFileDeletions();
    clearComposerDraftStorage();
  }, [queryClient, setQueriesEnabled, setUser]);

  useEffect(() => {
    leaving.current = false;
    setTokenHeader(undefined);
    if (!current.current) setQueriesEnabled(false);
    async function checkSession() {
      if (request.current || leaving.current) return;
      const controller = new AbortController();
      request.current = controller;
      try {
        const next = await getWorkgateSession(controller.signal);
        if (controller.signal.aborted || leaving.current) return;
        const previous = current.current;
        if (
          previous &&
          (previous.owner !== next.owner ||
            previous.authMode !== next.authMode ||
            previous.scopes.join(' ') !== next.scopes.join(' '))
        ) {
          // Reset all account-specific React/Recoil state, not just query data.
          clearAccount();
          leaving.current = true;
          setSession(undefined);
          window.location.reload();
          return;
        }
        if (!previous) {
          setSessionPrincipal(next.owner);
          const user = projectUser(next);
          setUser(user);
          queryClient.setQueryData([QueryKeys.user], user);
          openFileDeletionRetention();
          setQueriesEnabled(true);
        }
        current.current = next;
        setSession(next);
        setError(undefined);
      } catch (failure) {
        if (controller.signal.aborted || leaving.current) return;
        if (current.current) {
          clearAccount();
          // Do not remount private state from a departed session in this tab.
          leaving.current = true;
        }
        current.current = undefined;
        setSession(undefined);
        setError(failure instanceof Error ? failure.message : 'Workgate session unavailable');
      } finally {
        if (request.current === controller) request.current = undefined;
        if (!controller.signal.aborted) setIsAuthReady(true);
      }
    }
    function onVisible() {
      if (!document.hidden) void checkSession();
    }
    function onActivity() {
      if (
        leaving.current ||
        renewal.current ||
        current.current?.authMode !== 'oauth' ||
        document.hidden ||
        Date.now() - renew.current < 3600000
      )
        return;
      renew.current = Date.now();
      renewal.current = workgateFetch('/api/ui/session/renew', { method: 'POST' })
        .then(() => checkSession())
        .catch(() => {
          /* Next session check handles failure. */
        })
        .finally(() => {
          renewal.current = undefined;
        });
    }
    void checkSession();
    const timer = window.setInterval(onVisible, 60000);
    window.addEventListener('focus', onVisible);
    document.addEventListener('visibilitychange', onVisible);
    document.addEventListener('pointerdown', onActivity);
    document.addEventListener('keydown', onActivity);
    return () => {
      request.current?.abort();
      request.current = undefined;
      window.clearInterval(timer);
      window.removeEventListener('focus', onVisible);
      document.removeEventListener('visibilitychange', onVisible);
      document.removeEventListener('pointerdown', onActivity);
      document.removeEventListener('keydown', onActivity);
    };
  }, [clearAccount, queryClient, retry, setQueriesEnabled, setUser]);

  const login = useCallback(() => window.location.assign(nativeControlUrl()), []);
  const logout = useCallback(() => {
    const previous = current.current;
    leaving.current = true;
    request.current?.abort();
    current.current = undefined;
    clearAccount();
    setSession(undefined);
    if (previous?.authMode !== 'oauth') {
      window.location.assign(nativeControlUrl());
      return;
    }
    void Promise.resolve(renewal.current)
      .then(() => workgateFetch('/api/ui/session/logout', { method: 'POST' }))
      .then((response) => {
        if (!response.ok && response.status !== 401) throw new Error('Native logout failed');
        window.location.assign(nativeControlUrl());
      })
      .catch(() => setError('Could not confirm logout. Open Workgate to end the browser session.'));
  }, [clearAccount]);

  const memoryAvailable = session?.memoryAvailable === true;
  const roles = useMemo(() => workspaceRoles(memoryAvailable), [memoryAvailable]);
  const value = useMemo<TAuthContext>(
    () => ({
      user: session ? projectUser(session) : undefined,
      token: undefined,
      isAuthenticated: session !== undefined,
      isAuthReady,
      error,
      login,
      logout,
      setError,
      roles,
    }),
    [session, isAuthReady, error, login, logout, roles],
  );

  if (!session) {
    return (
      <div role="status" className="flex min-h-screen flex-col items-center justify-center gap-3">
        <p>{isAuthReady ? error || 'Workgate sign-in required' : 'Checking Workgate session…'}</p>
        {isAuthReady && (
          <>
            <a className="underline" href={nativeControlUrl()}>
              Open Workgate
            </a>
            {!leaving.current && (
              <button className="underline" onClick={() => setRetry((n) => n + 1)}>
                Retry
              </button>
            )}
          </>
        )}
      </div>
    );
  }
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

function useAuthContext() {
  const context = useContext(AuthContext);
  if (context === undefined)
    throw new Error('useAuthContext must be used within AuthContextProvider');
  return context;
}

export { AuthContextProvider, useAuthContext, AuthContext };
