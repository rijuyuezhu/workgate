import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FormProvider, useForm, useFormContext } from 'react-hook-form';
import { request } from 'librechat-data-provider';
import LsmAgentMachineAccess from './LsmAgentMachineAccess';

jest.mock('librechat-data-provider', () => ({ request: { get: jest.fn() } }));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));

function Form({ legacy }: { legacy: boolean }) {
  const methods = useForm({
    defaultValues: { machine_permissions: legacy ? undefined : {}, machine_default_permission: legacy ? undefined : 'none', tools: ['run_shell'] },
  });
  return (
    <FormProvider {...methods}>
      <LsmAgentMachineAccess />
      <Value />
    </FormProvider>
  );
}

function Value() {
  const { watch } = useFormContext();
  return <output data-testid="policy">{JSON.stringify(watch('machine_permissions'))}</output>;
}

function mount(legacy: boolean) {
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={query}><Form legacy={legacy} /></QueryClientProvider>);
}

beforeEach(() => {
  (request.get as jest.Mock).mockResolvedValue({ effective: { 'executor-a': 'write' } });
});

test('legacy tool grants are visible and cannot silently become machine grants', async () => {
  mount(true);
  expect(await screen.findByText('com_lsm_agent_machine_legacy')).toBeInTheDocument();
  expect(await screen.findByLabelText('executor-a machine access')).toBeDisabled();
  fireEvent.click(screen.getByText('com_lsm_agent_machine_revoke'));
  await waitFor(() => expect(screen.getByTestId('policy')).toHaveTextContent('{}'));
  expect(screen.getByLabelText('executor-a machine access')).not.toBeDisabled();
});

test('new agents deny by default and inherit without losing explicit overrides', async () => {
  mount(false);
  const picker = await screen.findByLabelText('executor-a machine access');
  expect(picker).toHaveValue('inherit');
  const defaultPicker = screen.getByLabelText('com_lsm_agent_machine_default');
  expect(defaultPicker).toHaveValue('none');
  fireEvent.change(picker, { target: { value: 'write' } });
  fireEvent.change(defaultPicker, { target: { value: 'read' } });
  expect(picker).toHaveValue('write');
  expect(screen.getByTestId('policy')).toHaveTextContent('{"executor-a":"write"}');
  fireEvent.change(picker, { target: { value: 'inherit' } });
  expect(screen.getByTestId('policy')).toHaveTextContent('{}');
  expect(screen.queryByText('com_lsm_agent_machine_legacy')).not.toBeInTheDocument();
});

test('uses registered Executor identities without synthesizing a local machine', async () => {
  (request.get as jest.Mock).mockResolvedValue({ effective: { 'executor-b': 'write' } });
  mount(false);
  const picker = await screen.findByLabelText('executor-b machine access');
  expect(screen.queryByLabelText('local machine access')).not.toBeInTheDocument();
  expect(request.get).toHaveBeenCalledWith('/api/ui/chat/settings/permissions');
  fireEvent.change(picker, { target: { value: 'none' } });
  expect(screen.getByTestId('policy')).toHaveTextContent('{"executor-b":"none"}');
});
