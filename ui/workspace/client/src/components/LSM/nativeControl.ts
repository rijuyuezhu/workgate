/** The workspace shell supplies the normalized Control UI prefix as its base.
 * Do not hardcode /ui or send credentials to a different origin. */
export function nativeControlUrl(
  section = 'overview',
  base = document.baseURI,
  origin = window.location.origin,
): string {
  const target = new URL(base, origin);
  if (target.origin !== origin || !target.pathname.endsWith('/chat/')) {
    // Development builds without the packaged shell do not know the UI path.
    return '/';
  }
  const views: Record<string, string> = {
    overview: 'overview',
    files: 'files',
    terminals: 'terminals',
    desktop: 'tasks',
    sessions: 'tasks',
    remotes: 'executors',
    settings: 'executors',
    audit: 'audit',
    executors: 'executors',
  };
  const view = Object.prototype.hasOwnProperty.call(views, section) ? views[section] : 'overview';
  return target.pathname.slice(0, -'chat/'.length) + '#' + view;
}

/** Absolute browser path under the SPA basename, for raw anchors and history
 * writes. React Router navigation itself continues to use relative routes. */
export function workspaceRoutePath(
  route: string,
  base = document.baseURI,
  origin = window.location.origin,
): string {
  const target = new URL(base, origin);
  const prefix =
    target.origin === origin && target.pathname.endsWith('/chat/') ? target.pathname : '/';
  return prefix + route.replace(/^\/+/, '');
}
