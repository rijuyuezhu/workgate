import { render, screen } from '@testing-library/react';
import LsmExternalMcpServers from './LsmExternalMcpServers';

jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));

test('uses the native integration manager instead of an unsupported agent allowlist', () => {
  const base = document.createElement('base');
  base.href = '/custom/control/chat/';
  document.head.append(base);
  try {
    render(<LsmExternalMcpServers />);
    expect(
      screen.getByRole('link', { name: 'Manage MCP integrations in Workgate' }),
    ).toHaveAttribute('href', '/custom/control/#executors');
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  } finally {
    base.remove();
  }
});
