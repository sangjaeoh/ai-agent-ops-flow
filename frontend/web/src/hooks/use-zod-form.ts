"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { z } from "zod";
import { isApiProblemError } from "@/lib/errors";

export type FieldErrorMap<TField extends string> = Partial<Record<TField, string>>;

export function useZodForm<TSchema extends z.ZodObject<z.ZodRawShape>>(
  schema: TSchema,
  options?: {
    onBeforeFocusField?: () => void;
  },
) {
  type TField = Extract<keyof z.input<TSchema>, string>;
  type TOutput = z.output<TSchema>;

  const [fieldErrors, setFieldErrors] = useState<FieldErrorMap<TField>>({});
  const fieldRefs = useRef<Partial<Record<TField, HTMLElement | null>>>({});
  const onBeforeFocusFieldRef = useRef(options?.onBeforeFocusField);

  useEffect(() => {
    onBeforeFocusFieldRef.current = options?.onBeforeFocusField;
  }, [options?.onBeforeFocusField]);

  const registerFieldRef = useCallback(
    (field: TField) => (el: HTMLElement | null) => {
      fieldRefs.current[field] = el;
    },
    [],
  );

  const clearFieldError = useCallback((field: TField) => {
    setFieldErrors((prev) => {
      if (!(field in prev)) {
        return prev;
      }
      const next = { ...prev };
      delete next[field];
      return next;
    });
  }, []);

  const clearAllErrors = useCallback(() => {
    setFieldErrors({});
  }, []);

  const focusField = useCallback((field: TField) => {
    onBeforeFocusFieldRef.current?.();
    window.requestAnimationFrame(() => {
      fieldRefs.current[field]?.focus();
    });
  }, []);

  const validate = useCallback(
    (
      values: z.input<TSchema>,
    ): { ok: true; data: TOutput } | { ok: false; firstMessage: string; firstField?: TField } => {
      const result = schema.safeParse(values);
      if (result.success) {
        setFieldErrors({});
        return { ok: true, data: result.data };
      }

      const flattened = z.flattenError(result.error);
      const nextErrors: FieldErrorMap<TField> = {};
      let firstField: TField | undefined;
      let firstMessage = "입력값을 확인해 주세요.";

      const rawFieldErrors = flattened.fieldErrors as Record<string, string[] | undefined>;
      for (const [key, messages] of Object.entries(rawFieldErrors)) {
        const msg = messages?.[0];
        if (msg) {
          const typedKey = key as TField;
          nextErrors[typedKey] = msg;
          if (!firstField) {
            firstField = typedKey;
            firstMessage = msg;
          }
        }
      }

      if (!firstField && flattened.formErrors[0]) {
        firstMessage = flattened.formErrors[0];
      }

      setFieldErrors(nextErrors);
      if (firstField) {
        focusField(firstField);
      }
      return { ok: false, firstMessage, firstField };
    },
    [schema, focusField],
  );

  const applyApiProblemError = useCallback(
    (
      err: unknown,
      codeToFieldMap?: Readonly<Record<string, { field: TField; message?: string }>>,
    ): boolean => {
      if (!isApiProblemError(err)) {
        return false;
      }

      const nextErrors: FieldErrorMap<TField> = {};
      let firstField: TField | undefined;

      if (codeToFieldMap && err.code && err.code in codeToFieldMap) {
        const mapped = codeToFieldMap[err.code];
        if (mapped) {
          nextErrors[mapped.field] = mapped.message ?? (err.detail || err.message);
          firstField = mapped.field;
        }
      }

      for (const item of err.fieldErrors) {
        const cleanField = item.field.replace(/^(?:body|query|path)\./, "") as TField;
        if (!nextErrors[cleanField]) {
          nextErrors[cleanField] = item.message;
        }
        if (!firstField) {
          firstField = cleanField;
        }
      }

      if (!firstField) {
        return false;
      }

      setFieldErrors(nextErrors);
      focusField(firstField);
      return true;
    },
    [focusField],
  );

  const getAriaInvalid = useCallback(
    (field: TField): "true" | "false" => (fieldErrors[field] ? "true" : "false"),
    [fieldErrors],
  );

  const getDescribedBy = useCallback(
    (field: TField, errorId: string, extraIds?: string): string | undefined => {
      const ids: string[] = [];
      if (extraIds) {
        ids.push(...extraIds.split(/\s+/).filter(Boolean));
      }
      if (fieldErrors[field]) {
        ids.push(errorId);
      }
      return ids.length > 0 ? ids.join(" ") : undefined;
    },
    [fieldErrors],
  );

  return {
    fieldErrors,
    registerFieldRef,
    clearFieldError,
    clearAllErrors,
    focusField,
    validate,
    applyApiProblemError,
    getAriaInvalid,
    getDescribedBy,
  };
}
