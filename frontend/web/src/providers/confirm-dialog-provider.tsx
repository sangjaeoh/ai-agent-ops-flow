"use client";

import * as React from "react";
import {
  ConfirmDialog,
  type ConfirmDialogRequest,
} from "@/components/ui/confirm-dialog";

export interface ConfirmOutcome<T = unknown> {
  confirmed: boolean;
  result: T | null;
}

interface ConfirmDialogContextValue {
  openConfirmDialog: <T = unknown>(
    request: ConfirmDialogRequest,
  ) => Promise<ConfirmOutcome<T>>;
}

const ConfirmDialogContext = React.createContext<ConfirmDialogContextValue | null>(null);

export function ConfirmDialogProvider({ children }: { children: React.ReactNode }) {
  const [activeRequest, setActiveRequest] = React.useState<ConfirmDialogRequest | null>(null);
  const resolverRef = React.useRef<((outcome: ConfirmOutcome) => void) | null>(null);

  const openConfirmDialog = React.useCallback(
    <T = unknown,>(request: ConfirmDialogRequest): Promise<ConfirmOutcome<T>> => {
      if (resolverRef.current) {
        return Promise.resolve({ confirmed: false, result: null });
      }
      return new Promise<ConfirmOutcome<T>>((resolve) => {
        resolverRef.current = resolve as (outcome: ConfirmOutcome) => void;
        setActiveRequest(request);
      });
    },
    [],
  );

  const handleResolve = React.useCallback((outcome: { confirmed: boolean; result: unknown }) => {
    const resolver = resolverRef.current;
    resolverRef.current = null;
    setActiveRequest(null);
    resolver?.({ confirmed: outcome.confirmed, result: outcome.result });
  }, []);

  const value = React.useMemo(() => ({ openConfirmDialog }), [openConfirmDialog]);

  return (
    <ConfirmDialogContext.Provider value={value}>
      {children}
      <ConfirmDialog request={activeRequest} onResolve={handleResolve} />
    </ConfirmDialogContext.Provider>
  );
}

export function useConfirmDialog(): ConfirmDialogContextValue {
  const ctx = React.useContext(ConfirmDialogContext);
  if (!ctx) {
    throw new Error("useConfirmDialog must be used inside ConfirmDialogProvider");
  }
  return ctx;
}
