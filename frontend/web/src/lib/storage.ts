"use client";

import { useCallback, useSyncExternalStore } from "react";
import type { z } from "zod";

const listenersByKey = new Map<string, Set<() => void>>();

function notifyKey(key: string): void {
  const listeners = listenersByKey.get(key);
  if (!listeners) {
    return;
  }
  for (const listener of listeners) {
    listener();
  }
}

function subscribeKey(key: string, onStoreChange: () => void): () => void {
  let set = listenersByKey.get(key);
  if (!set) {
    set = new Set();
    listenersByKey.set(key, set);
  }
  set.add(onStoreChange);

  const handleStorageEvent = (event: StorageEvent) => {
    if (event.storageArea === window.sessionStorage && (event.key === null || event.key === key)) {
      onStoreChange();
    }
  };
  if (typeof window !== "undefined") {
    window.addEventListener("storage", handleStorageEvent);
  }

  return () => {
    set?.delete(onStoreChange);
    if (set?.size === 0) {
      listenersByKey.delete(key);
    }
    if (typeof window !== "undefined") {
      window.removeEventListener("storage", handleStorageEvent);
    }
  };
}

export function readSessionStorage(key: string): string | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

export function writeSessionStorage(key: string, value: string): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.sessionStorage.setItem(key, value);
  } catch {
    // Private browsing or storage quota errors are non-fatal
  }
  notifyKey(key);
}

export function removeSessionStorage(key: string): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.sessionStorage.removeItem(key);
  } catch {
    // Ignore restricted sessionStorage environments
  }
  notifyKey(key);
}

export function readSessionJson<T>(key: string, schema: z.ZodType<T>): T | null {
  const raw = readSessionStorage(key);
  if (!raw) {
    return null;
  }
  try {
    const parsed: unknown = JSON.parse(raw);
    const result = schema.safeParse(parsed);
    if (result.success) {
      return result.data;
    }
  } catch {
    // Corrupted JSON is treated as absent
  }
  return null;
}

export function writeSessionJson(key: string, value: unknown): void {
  try {
    writeSessionStorage(key, JSON.stringify(value));
  } catch {
    // Non-serializable payload ignored safely
  }
}

const emptySubscribe = () => () => {};

export function useIsHydrated(): boolean {
  return useSyncExternalStore(
    emptySubscribe,
    () => true,
    () => false,
  );
}

export function useSessionStorageValue(key: string): {
  value: string | null;
  setValue: (next: string | null) => void;
} {
  const value = useSyncExternalStore(
    useCallback((onStoreChange: () => void) => subscribeKey(key, onStoreChange), [key]),
    () => readSessionStorage(key),
    () => null,
  );

  const setValue = useCallback(
    (next: string | null) => {
      if (next === null || next === "") {
        removeSessionStorage(key);
      } else {
        writeSessionStorage(key, next);
      }
    },
    [key],
  );

  return { value, setValue };
}
