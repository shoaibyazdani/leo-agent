/* Hash router hook: "#/chat" -> "chat".
 *
 * A hash that is not a known route (e.g. the skip link's "#main") belongs to
 * the document, not the router, so it is ignored instead of resetting the
 * view. Unknown paths fall back to `fallback`.
 */

import { useCallback, useEffect, useState } from 'react';

function currentId(fallback: string): string {
  const raw = (globalThis.location?.hash || '').replace(/^#\/?/, '');
  const head = raw.split('/').filter(Boolean)[0];
  return head || fallback;
}

export function useHashRoute(known: readonly string[], fallback: string): [string, (id: string) => void] {
  const [id, setId] = useState(() => {
    const raw = currentId(fallback);
    return known.includes(raw) ? raw : fallback;
  });

  useEffect(() => {
    const onChange = () => {
      const raw = (globalThis.location?.hash || '').replace(/^#\/?/, '');
      const head = raw.split('/').filter(Boolean)[0];
      if (!head) setId(fallback);
      else if (known.includes(head)) setId(head);
      // else: not a route of ours; leave the view as it is.
    };
    globalThis.addEventListener?.('hashchange', onChange);
    return () => globalThis.removeEventListener?.('hashchange', onChange);
  }, [known, fallback]);

  const go = useCallback((next: string) => {
    const target = `#/${String(next).replace(/^#?\/?/, '')}`;
    if (globalThis.location?.hash === target) setId(next);
    else if (globalThis.location) globalThis.location.hash = target;
  }, []);

  return [id, go];
}
