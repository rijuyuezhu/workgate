import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FormProvider, useForm, useFormContext } from 'react-hook-form';
import { request } from 'librechat-data-provider';
import LsmExternalMcpServers from './LsmExternalMcpServers';

jest.mock('librechat-data-provider', () => ({ request: { get: jest.fn() } }));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
  useAuthContext: () => ({ user: { id: 'alice+lab' } }),
}));

function Value() {
  const { watch } = useFormContext();
  return <output data-testid="selection">{JSON.stringify(watch('mcp_servers'))}</output>;
}
function Form({ selection }: { selection: string[] | null }) {
  const methods = useForm({ defaultValues: { mcp_servers: selection } });
  return (
    <FormProvider {...methods}>
      <LsmExternalMcpServers />
      <Value />
    </FormProvider>
  );
}
function mount(selection: string[] | null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <Form selection={selection} />
    </QueryClientProvider>,
  );
}
beforeEach(() => {
  (request.get as jest.Mock).mockResolvedValue({
    enabled: true,
    servers: [
      { name: '研究', plane: 'control', enabled: true },
      { name: 'disabled', plane: 'control', enabled: false },
    ],
  });
});

test('distinguishes all, empty and explicitly selected exact names', async () => {
  mount(null);
  const server = await screen.findByRole('checkbox', { name: '研究' });
  const all = screen.getByRole('checkbox', { name: 'com_lsm_external_mcp_inherit' });
  expect(all).toBeChecked();
  expect(server).toBeChecked();
  expect(server).toBeDisabled();
  expect(request.get).toHaveBeenCalledWith('/api/ui/chat/settings/mcp-servers?owner=alice%2Blab');
  fireEvent.click(all);
  expect(screen.getByTestId('selection')).toHaveTextContent('[]');
  expect(server).not.toBeChecked();
  expect(screen.getByRole('checkbox', { name: 'disabled' })).toBeDisabled();
  fireEvent.click(server);
  expect(screen.getByTestId('selection')).toHaveTextContent('["研究"]');
  fireEvent.click(all);
  expect(screen.getByTestId('selection')).toHaveTextContent('null');
});

test('keeps missing or disabled saved identities until explicitly removed and retains manager link', async () => {
  const base = document.createElement('base');
  base.href = '/custom/control/chat/';
  document.head.append(base);
  try {
    mount(['missing', 'disabled']);
    await waitFor(() => expect(screen.getByRole('checkbox', { name: '研究' })).toBeEnabled());
    expect(screen.getByTestId('selection')).toHaveTextContent('["missing","disabled"]');
    fireEvent.click(screen.getByRole('checkbox', { name: 'missing' }));
    expect(screen.getByTestId('selection')).toHaveTextContent('["disabled"]');
    fireEvent.click(screen.getByRole('checkbox', { name: 'disabled' }));
    expect(screen.getByTestId('selection')).toHaveTextContent('[]');
    expect(
      screen.getByRole('link', { name: 'Manage MCP integrations in Workgate' }),
    ).toHaveAttribute('href', '/custom/control/#executors');
  } finally {
    base.remove();
  }
});
