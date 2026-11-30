import { nativeControlUrl, workspaceRoutePath } from './nativeControl';

const origin = 'https://control.example';
const base = origin + '/custom/control/chat/';
test('uses the actual mounted native prefix and maps legacy view names', () => {
  expect(nativeControlUrl('overview', base, origin)).toBe('/custom/control/#overview');
  expect(nativeControlUrl('files', base, origin)).toBe('/custom/control/#files');
  expect(nativeControlUrl('desktop', base, origin)).toBe('/custom/control/#tasks');
  expect(nativeControlUrl('settings', base, origin)).toBe('/custom/control/#executors');
  expect(nativeControlUrl('remotes', base, origin)).toBe('/custom/control/#executors');
});
test('fails closed on untrusted base and arbitrary view strings', () => {
  expect(nativeControlUrl('audit', 'https://other.example/ui/chat/', origin)).toBe('/');
  expect(nativeControlUrl('audit', origin + '/ui/', origin)).toBe('/');
  expect(nativeControlUrl('__proto__', base, origin)).toBe('/custom/control/#overview');
  expect(nativeControlUrl('https://other.example', base, origin)).toBe('/custom/control/#overview');
});

test('browser history and raw anchors retain a custom workspace basename', () => {
  expect(workspaceRoutePath('c/new', base, origin)).toBe('/custom/control/chat/c/new');
  expect(workspaceRoutePath('/c/chat-id', base, origin)).toBe('/custom/control/chat/c/chat-id');
  expect(workspaceRoutePath('assets/logo.svg', base, origin)).toBe(
    '/custom/control/chat/assets/logo.svg',
  );
  expect(workspaceRoutePath('c/new', origin + '/', origin)).toBe('/c/new');
});
