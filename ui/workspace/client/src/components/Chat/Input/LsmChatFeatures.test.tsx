import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';
import useLsmChatFeatures from '~/hooks/Plugins/useLsmChatFeatures';

jest.mock('librechat-data-provider', () => ({
  request: { get: jest.fn(), put: jest.fn() },
}));

const get = request.get as jest.Mock;
const put = request.put as jest.Mock;
const root = '/api/ui/chat';

beforeEach(() => {
  jest.clearAllMocks();
  let state: { web: boolean; mcp: boolean; mcpServers: string[] | null } = {
    web: true,
    mcp: true,
    mcpServers: null,
  };
  get.mockImplementation(async () => ({ ...state }));
  put.mockImplementation(async (_url, payload) => {
    state = { ...state, ...payload };
    return { ...state };
  });
});

function FeatureControls({ conversationId }: { conversationId: string }) {
  const { current, canEdit, toggle, setMcpServers, isError } = useLsmChatFeatures(conversationId);
  return (
    <>
      <button
        disabled={!canEdit}
        aria-pressed={current?.web ?? false}
        onClick={() => toggle('web', !current?.web)}
      >
        Web search
      </button>
      <button
        disabled={!canEdit}
        aria-pressed={current?.mcp ?? false}
        onClick={() => toggle('mcp', !(current?.mcp ?? true))}
      >
        External MCP
      </button>
      <button disabled={!canEdit} onClick={() => setMcpServers(['alpha'])}>
        Restrict MCP
      </button>
      {isError && <p role="alert">Could not update preference</p>}
    </>
  );
}

function mount(conversationId: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <FeatureControls conversationId={conversationId} />
    </QueryClientProvider>,
  );
}

test.each(['new', 'new_conversation'])('writes only the native default for %s', async (id) => {
  mount(id);
  const button = screen.getByRole('button', { name: 'Web search' });
  await waitFor(() => expect(button).not.toBeDisabled());
  expect(get).toHaveBeenCalledWith(root + '/settings/features');
  fireEvent.click(button);
  await waitFor(() =>
    expect(put).toHaveBeenCalledWith(root + '/settings/features', { web: false }),
  );
  await waitFor(() => expect(button).toHaveAttribute('aria-pressed', 'false'));
  expect(get.mock.calls.every(([url]) => url === root + '/settings/features')).toBe(true);
});

test('writes native conversation overrides for web, mcp, and mcpServers', async () => {
  mount('chat-123');
  const webBtn = screen.getByRole('button', { name: 'Web search' });
  const mcpBtn = screen.getByRole('button', { name: 'External MCP' });
  const restrictBtn = screen.getByRole('button', { name: 'Restrict MCP' });
  await waitFor(() => expect(webBtn).not.toBeDisabled());
  const url = root + '/conversations/chat-123/features';
  expect(get).toHaveBeenCalledWith(url);
  fireEvent.click(webBtn);
  await waitFor(() => expect(put).toHaveBeenCalledWith(url, { web: false }));
  fireEvent.click(mcpBtn);
  await waitFor(() => expect(put).toHaveBeenCalledWith(url, { mcp: false }));
  await waitFor(() => expect(mcpBtn).toHaveAttribute('aria-pressed', 'false'));
  fireEvent.click(restrictBtn);
  await waitFor(() => expect(put).toHaveBeenCalledWith(url, { mcpServers: ['alpha'] }));
  expect(get.mock.calls.every(([path]) => path === url)).toBe(true);
});

test('does not report an unpersisted preference on failure', async () => {
  put.mockRejectedValueOnce(new Error('Network failed'));
  mount('chat-123');
  const button = screen.getByRole('button', { name: 'Web search' });
  await waitFor(() => expect(button).not.toBeDisabled());
  fireEvent.click(button);
  await screen.findByRole('alert');
  expect(button).toHaveAttribute('aria-pressed', 'true');
});
