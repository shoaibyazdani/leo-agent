/* The Electron preload bridge, as the renderer sees it (desktop/preload.js).
 * Only what the preload actually exposes is typed here: four invoke channels
 * (health, reload, api-status, open-settings), one outbound event channel and
 * a notification-only call. There is no filesystem, storage or arbitrary IPC.
 */

export type ShellChannel = 'leo:health' | 'leo:reload' | 'leo:api-status' | 'leo:open-settings';

export type LeoBridge = {
  platform: string;
  invoke: (channel: ShellChannel) => Promise<unknown>;
  onEvent: (listener: (payload: unknown) => void) => () => void;
  notify: (title: string, body: string) => Promise<unknown>;
};

declare global {
  // eslint-disable-next-line no-var -- a global augmentation must use var
  var leo: LeoBridge | undefined;
}

export function bridge(): LeoBridge | null {
  return (globalThis as { leo?: LeoBridge }).leo ?? null;
}
