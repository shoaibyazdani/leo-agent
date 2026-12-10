/* Data-loading hook shared by every view.
 *
 *   const { data, error, loading, reload } = useApi(() => get('/tasks'), []);
 *
 * The fetcher runs on mount and again whenever `reload()` is called; a newer
 * load aborts the older one, and nothing is written after unmount, so a view
 * that unmounts mid-request never touches a detached tree.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { isAbortError } from './api';

export type ApiState<T> = {
  data: T | null;
  error: Error | null;
  loading: boolean;
  reload: () => void;
};

export function useApi<T>(fetcher: (signal: AbortSignal) => Promise<T>, deps: readonly unknown[] = []): ApiState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  useEffect(() => {
    const controller = new AbortController();
    let live = true;
    setLoading(true);
    setError(null);
    fetcherRef.current(controller.signal)
      .then((value) => {
        if (live) setData(value);
      })
      .catch((err: unknown) => {
        if (!live || isAbortError(err) || controller.signal.aborted) return;
        setError(err instanceof Error ? err : new Error(String(err)));
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => {
      live = false;
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- deps are the caller's
  }, [tick, ...deps]);

  const reload = useCallback(() => setTick((t) => t + 1), []);
  return { data, error, loading, reload };
}
