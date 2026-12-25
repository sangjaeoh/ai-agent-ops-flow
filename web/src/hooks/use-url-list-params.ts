"use client";

import { useCallback, useEffect, useMemo } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import type { z } from "zod";

export interface UseUrlListParamsOptions<T extends Record<string, string | number>> {
  schema: z.ZodType<T>;
  defaults: T;
}

export function useUrlListParams<T extends Record<string, string | number>>({
  schema,
  defaults,
}: UseUrlListParamsOptions<T>) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const rawQuery = searchParams.toString();

  const params = useMemo(() => {
    const sp = new URLSearchParams(rawQuery);
    const raw: Record<string, string> = {};
    for (const key of Object.keys(defaults)) {
      const val = sp.get(key);
      if (val !== null) {
        raw[key] = val;
      }
    }
    const parsed = schema.safeParse(raw);
    return parsed.success ? parsed.data : defaults;
  }, [rawQuery, schema, defaults]);

  const buildSearchString = useCallback(
    (overrides?: Partial<T>): string => {
      const merged: Record<string, string | number> = { ...params, ...(overrides ?? {}) };
      const nextSp = new URLSearchParams();
      for (const [key, val] of Object.entries(merged)) {
        const defVal = defaults[key];
        if (val === "" || val === undefined || val === null || val === defVal) {
          continue;
        }
        nextSp.set(key, String(val));
      }
      return nextSp.toString();
    },
    [params, defaults],
  );

  const buildHref = useCallback(
    (targetPathname: string, overrides?: Partial<T>): string => {
      const qs = buildSearchString(overrides);
      return qs ? `${targetPathname}?${qs}` : targetPathname;
    },
    [buildSearchString],
  );

  const setParams = useCallback(
    (overrides: Partial<T>) => {
      const href = buildHref(pathname, overrides);
      router.replace(href, { scroll: false });
    },
    [buildHref, pathname, router],
  );

  return {
    params,
    setParams,
    buildHref,
    buildSearchString,
  };
}

/**
 * Clamps out-of-range page numbers (including page > 1 when totalPages === 0)
 * back into the valid [1, max(1, totalPages)] range via router.replace.
 */
export function useClampListPage<T extends { page: number }>(
  totalPages: number | undefined,
  currentPage: number,
  setParams: (overrides: Partial<T>) => void,
): void {
  useEffect(() => {
    if (typeof totalPages !== "number") {
      return;
    }
    const maxValidPage = Math.max(1, totalPages);
    if (currentPage > maxValidPage) {
      setParams({ page: maxValidPage } as Partial<T>);
    }
  }, [totalPages, currentPage, setParams]);
}
