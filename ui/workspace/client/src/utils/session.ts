/** Last verified native workspace owner, installed before account queries run.
 * Used only to guard queued UI work; the server authenticates every request. */
let principal: string | undefined;

export const setSessionPrincipal = (owner: string | undefined): void => {
  principal = owner;
};

export const getSessionPrincipal = (): string | undefined => principal;
