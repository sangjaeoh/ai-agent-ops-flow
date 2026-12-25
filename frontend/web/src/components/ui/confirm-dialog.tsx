"use client";

import * as React from "react";
import { Button } from "@/components/ui/button";

export interface ConfirmDialogRequest {
  title: string;
  message: string;
  sub?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: "danger" | "primary";
  onConfirm?: () => Promise<unknown> | unknown;
}

export interface ConfirmDialogProps {
  request: ConfirmDialogRequest | null;
  onResolve: (outcome: { confirmed: boolean; result: unknown }) => void;
}

export function ConfirmDialog({ request, onResolve }: ConfirmDialogProps) {
  const dialogRef = React.useRef<HTMLDialogElement | null>(null);
  const cancelBtnRef = React.useRef<HTMLButtonElement | null>(null);
  const resolvedRef = React.useRef(false);
  const busyRef = React.useRef(false);
  const [busyForReq, setBusyForReq] = React.useState<ConfirmDialogRequest | null>(null);
  const [errorForReq, setErrorForReq] = React.useState<{
    req: ConfirmDialogRequest;
    message: string;
  } | null>(null);
  const titleId = React.useId();

  const busy = request !== null && busyForReq === request;
  const errorMessage = request !== null && errorForReq?.req === request ? errorForReq.message : "";

  React.useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    if (request) {
      resolvedRef.current = false;
      busyRef.current = false;
      if (!dialog.open && typeof dialog.showModal === "function") {
        dialog.showModal();
      }
      cancelBtnRef.current?.focus();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [request]);

  const handleCancelEvent = React.useCallback((event: React.SyntheticEvent<HTMLDialogElement>) => {
    if (busyRef.current) {
      event.preventDefault();
    }
  }, []);

  const handleCloseEvent = React.useCallback(() => {
    const dialog = dialogRef.current;
    if (dialog) {
      dialog.returnValue = "";
    }
    busyRef.current = false;
    setBusyForReq(null);
    setErrorForReq(null);
    if (!resolvedRef.current) {
      resolvedRef.current = true;
      onResolve({ confirmed: false, result: null });
    }
  }, [onResolve]);

  const handleCancelClick = () => {
    if (busyRef.current) {
      return;
    }
    dialogRef.current?.close("cancel");
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!request || busyRef.current) {
      return;
    }
    setErrorForReq(null);

    if (typeof request.onConfirm === "function") {
      busyRef.current = true;
      setBusyForReq(request);
      try {
        const result = await request.onConfirm();
        busyRef.current = false;
        setBusyForReq(null);
        resolvedRef.current = true;
        dialogRef.current?.close("confirmed");
        onResolve({ confirmed: true, result });
      } catch (err) {
        busyRef.current = false;
        setBusyForReq(null);
        setErrorForReq({
          req: request,
          message: err instanceof Error ? err.message : String(err),
        });
      }
      return;
    }

    resolvedRef.current = true;
    dialogRef.current?.close("confirmed");
    onResolve({ confirmed: true, result: null });
  };

  return (
    <dialog
      ref={dialogRef}
      className="confirm-dialog"
      aria-labelledby={titleId}
      onCancel={handleCancelEvent}
      onClose={handleCloseEvent}
    >
      <div className="flex items-center justify-between gap-2 border-b border-line-subtle px-4.5 py-3.5">
        <h2 id={titleId} className="m-0 text-[15px] font-semibold tracking-tight text-ink">
          {request?.title ?? "작업 확인"}
        </h2>
      </div>
      <form onSubmit={handleSubmit} noValidate>
        <div className="flex flex-col gap-3 px-4.5 py-4 text-sm text-ink-secondary">
          <p className="m-0 leading-relaxed">{request?.message ?? ""}</p>
          {request?.sub ? (
            <p className="m-0 text-[13px] text-ink-subtle leading-relaxed">{request.sub}</p>
          ) : null}
          {errorMessage ? (
            <div
              role="alert"
              className="rounded-md border border-danger-border bg-danger-bg px-2.5 py-2 text-[13px] text-danger-text-strong"
            >
              {errorMessage}
            </div>
          ) : null}
        </div>
        <div className="flex items-center justify-end gap-2 border-t border-line-subtle bg-recessed px-4.5 py-3">
          <Button
            ref={cancelBtnRef}
            variant="secondary"
            disabled={busy}
            autoFocus
            onClick={handleCancelClick}
          >
            {request?.cancelLabel ?? "취소"}
          </Button>
          <Button
            type="submit"
            variant={request?.tone === "primary" ? "primary" : "danger-solid"}
            disabled={busy}
          >
            {busy ? "처리 중…" : (request?.confirmLabel ?? "확인")}
          </Button>
        </div>
      </form>
    </dialog>
  );
}
