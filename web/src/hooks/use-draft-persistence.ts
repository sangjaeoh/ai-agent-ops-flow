"use client";

import { useCallback, useMemo, useState } from "react";
import { z } from "zod";
import {
  removeSessionStorage,
  useSessionStorageValue,
  writeSessionStorage,
} from "@/lib/storage";

export interface StoredDraftEnvelope<T> {
  userKey: string;
  baseVersion: number | null;
  updatedAt: string;
  data: T;
}

const envelopeHeaderSchema = z.object({
  userKey: z.string(),
  baseVersion: z.number().nullable(),
  updatedAt: z.string(),
  data: z.unknown(),
});

export interface UseDraftPersistenceOptions<T> {
  storageKey: string;
  userKey: string;
  serverVersion: number | null;
  initialValue: T;
  dataSchema: z.ZodType<T>;
  enabled?: boolean;
}

function parseEnvelope<T>(
  raw: string | null,
  userKey: string,
  dataSchema: z.ZodType<T>,
): StoredDraftEnvelope<T> | null {
  if (!raw) {
    return null;
  }
  try {
    const parsed: unknown = JSON.parse(raw);
    const header = envelopeHeaderSchema.safeParse(parsed);
    if (!header.success) {
      return null;
    }
    if (header.data.userKey && userKey && header.data.userKey !== userKey) {
      return null;
    }
    const validatedData = dataSchema.safeParse(header.data.data);
    if (!validatedData.success) {
      return null;
    }
    return {
      userKey: header.data.userKey,
      baseVersion: header.data.baseVersion,
      updatedAt: header.data.updatedAt,
      data: validatedData.data,
    };
  } catch {
    return null;
  }
}

export function useDraftPersistence<T>({
  storageKey,
  userKey,
  serverVersion,
  initialValue,
  dataSchema,
  enabled = true,
}: UseDraftPersistenceOptions<T>) {
  const rawStored = useSessionStorageValue(enabled && storageKey ? storageKey : "__draft_disabled__");
  // In-memory mirror guarantees typing works even when sessionStorage is blocked in private mode.
  const [memoryEnvelope, setMemoryEnvelope] = useState<{
    key: string;
    envelope: StoredDraftEnvelope<T> | null;
  } | null>(null);

  const storedEnvelope = useMemo(() => {
    if (!enabled || !storageKey) {
      return null;
    }
    return parseEnvelope(rawStored.value, userKey, dataSchema);
  }, [enabled, storageKey, rawStored.value, userKey, dataSchema]);

  const activeMemory = memoryEnvelope?.key === storageKey ? memoryEnvelope.envelope : null;
  const activeEnvelope = activeMemory ?? storedEnvelope;

  const values: T = activeEnvelope ? activeEnvelope.data : initialValue;
  const dirty = activeEnvelope !== null;
  const restoredFromDraft = storedEnvelope !== null && activeMemory === null;

  // Optimistic lock invariant: preserve the draft's baseVersion rather than adopting a newer serverVersion.
  const effectiveVersion: number | null = activeEnvelope
    ? activeEnvelope.baseVersion
    : serverVersion;

  const hasVersionConflict: boolean =
    activeEnvelope !== null &&
    activeEnvelope.baseVersion !== null &&
    serverVersion !== null &&
    activeEnvelope.baseVersion !== serverVersion;

  const updateValues = useCallback(
    (updater: T | ((prev: T) => T)) => {
      const baseData = activeEnvelope ? activeEnvelope.data : initialValue;
      const nextData = typeof updater === "function" ? (updater as (p: T) => T)(baseData) : updater;
      const baseVer = activeEnvelope ? activeEnvelope.baseVersion : serverVersion;
      const nextEnvelope: StoredDraftEnvelope<T> = {
        userKey,
        baseVersion: baseVer,
        updatedAt: new Date().toISOString(),
        data: nextData,
      };
      setMemoryEnvelope({ key: storageKey, envelope: nextEnvelope });
      if (enabled && storageKey) {
        writeSessionStorage(storageKey, JSON.stringify(nextEnvelope));
      }
    },
    [activeEnvelope, initialValue, serverVersion, userKey, storageKey, enabled],
  );

  const clearDraft = useCallback(() => {
    setMemoryEnvelope({ key: storageKey, envelope: null });
    if (storageKey) {
      removeSessionStorage(storageKey);
    }
  }, [storageKey]);

  const transferDraft = useCallback(
    (targetStorageKey: string, nextBaseVersion: number | null = null, overrideData?: T) => {
      const payloadData = overrideData ?? (activeEnvelope ? activeEnvelope.data : initialValue);
      const nextEnvelope: StoredDraftEnvelope<T> = {
        userKey,
        baseVersion: nextBaseVersion,
        updatedAt: new Date().toISOString(),
        data: payloadData,
      };
      writeSessionStorage(targetStorageKey, JSON.stringify(nextEnvelope));
      if (storageKey && storageKey !== targetStorageKey) {
        removeSessionStorage(storageKey);
      }
      setMemoryEnvelope({ key: storageKey, envelope: null });
    },
    [activeEnvelope, initialValue, userKey, storageKey],
  );

  return {
    values,
    dirty,
    restoredFromDraft,
    effectiveVersion,
    hasVersionConflict,
    updateValues,
    clearDraft,
    transferDraft,
  };
}
