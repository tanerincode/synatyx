import { isAbortError } from "../api/client";
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";

/** Bumped by the top-bar refresh; only mounted pages refetch. */
export const RefreshContext = createContext<{ tick: number; bump: () => void; syncedAt: number }>({
  tick: 0,
  bump: () => {},
  syncedAt: 0,
});

export interface ApiState<T> {
  data: T | undefined;
  error: Error | undefined;
  loading: boolean;
  reload: () => void;
}

interface Settled<T> {
  key: string;
  req: string;
  data?: T;
  error?: Error;
}

/**
 * Fetch on mount and whenever `key` or the global refresh tick changes. `key`
 * must encode every input of `fn`; pass null to skip fetching. While a reload
 * of the same key is in flight the previous data stays visible. Each request
 * gets an AbortSignal that fires when the key or tick changes or the component
 * unmounts; an aborted request never becomes data or an error.
 */
export function useApi<T>(key: string | null, fn: (signal: AbortSignal) => Promise<T>): ApiState<T> {
  const { tick } = useContext(RefreshContext);
  const fnRef = useRef(fn);
  useLayoutEffect(() => {
    fnRef.current = fn;
  });
  const [local, setLocal] = useState(0);
  const [settled, setSettled] = useState<Settled<T> | null>(null);
  const req = key === null ? null : `${key}#${tick}#${local}`;

  useEffect(() => {
    if (key === null || req === null) return;
    const ctrl = new AbortController();
    fnRef.current(ctrl.signal).then(
      (data) => {
        if (!ctrl.signal.aborted) setSettled({ key, req, data });
      },
      (error: unknown) => {
        if (ctrl.signal.aborted || isAbortError(error)) return;
        setSettled({ key, req, error: error instanceof Error ? error : new Error(String(error)) });
      },
    );
    return () => ctrl.abort();
  }, [key, req]);

  const reload = useCallback(() => setLocal((n) => n + 1), []);
  const sameKey = settled !== null && settled.key === key;
  const current = sameKey && settled.req === req;
  return {
    data: sameKey ? settled.data : undefined,
    error: current ? settled.error : undefined,
    loading: req !== null && !current,
    reload,
  };
}
