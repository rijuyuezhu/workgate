import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RecoilRoot } from 'recoil';
import { getWorkgateSession, workgateFetch, QueryKeys } from 'librechat-data-provider';
import { AuthContextProvider, useAuthContext } from './AuthContext';

jest.mock('librechat-data-provider', () => ({
  ...jest.requireActual('librechat-data-provider'),
  getWorkgateSession: jest.fn(),
  workgateFetch: jest.fn(),
  setTokenHeader: jest.fn(),
}));
jest.mock('~/utils', () => ({
  clearComposerDraftStorage: jest.fn(),
  clearRetainedFileDeletions: jest.fn(),
  openFileDeletionRetention: jest.fn(),
}));

const session = {
  owner: 'alice',
  scopes: ['tools:read'],
  authMode: 'oauth' as const,
  nativeUiPath: '/ui',
  csrfCookieName: 'workgate-ui-csrf-0123456789ab',
};

function PrivateView() {
  const { user, token, logout } = useAuthContext();
  return (
    <>
      <span>
        {user?.id}:{String(token)}
      </span>
      <button onClick={() => logout()}>Sign out</button>
    </>
  );
}
function mount() {
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <RecoilRoot>
        <AuthContextProvider>
          <PrivateView />
        </AuthContextProvider>
      </RecoilRoot>
    </QueryClientProvider>,
  );
  return client;
}

test('loads native identity without creating a bearer', async () => {
  jest.mocked(getWorkgateSession).mockResolvedValue(session);
  const client = mount();
  expect(await screen.findByText('alice:undefined')).toBeInTheDocument();
  expect(client.getQueryData([QueryKeys.user])).toMatchObject({ id: 'alice', role: 'USER' });
});

test('does not mount private routes on failed bootstrap, and supports retry', async () => {
  jest
    .mocked(getWorkgateSession)
    .mockRejectedValueOnce(new Error('Unavailable'))
    .mockResolvedValueOnce(session);
  mount();
  expect(await screen.findByText('Unavailable')).toBeInTheDocument();
  expect(screen.queryByText('alice:undefined')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await screen.findByText('alice:undefined')).toBeInTheDocument();
});

test('clears private cache and fails closed on session loss', async () => {
  jest
    .mocked(getWorkgateSession)
    .mockResolvedValueOnce(session)
    .mockRejectedValueOnce(new Error('Revoked'));
  const client = mount();
  await screen.findByText('alice:undefined');
  client.setQueryData(['private'], 'secret');
  fireEvent(window, new Event('focus'));
  expect(await screen.findByText('Revoked')).toBeInTheDocument();
  expect(client.getQueryData(['private'])).toBeUndefined();
  expect(screen.queryByText('alice:undefined')).not.toBeInTheDocument();
});

test('uses native logout and reports failure rather than claiming success', async () => {
  jest.mocked(getWorkgateSession).mockResolvedValue(session);
  jest.mocked(workgateFetch).mockRejectedValue(new Error('Offline'));
  const client = mount();
  await screen.findByText('alice:undefined');
  fireEvent.click(screen.getByRole('button', { name: 'Sign out' }));
  await waitFor(() =>
    expect(workgateFetch).toHaveBeenCalledWith('/api/ui/session/logout', { method: 'POST' }),
  );
  expect(await screen.findByText(/Could not confirm logout/)).toBeInTheDocument();
  expect(client.getQueryData([QueryKeys.user])).toBeUndefined();
});
