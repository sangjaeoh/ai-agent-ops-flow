"use client";

import * as React from "react";
import { ArrowUp, Square } from "lucide-react";
import {
  CHAT_COUNTER_VISIBLE_CHARS,
  CHAT_WARN_CHARS,
  MAX_CHAT_CHARS,
} from "@/lib/config";
import { cn } from "@/lib/cn";

export interface ChatComposerProps {
  value: string;
  onChange: (next: string) => void;
  onSubmit: () => void;
  onAbort: () => void;
  isStreaming: boolean;
  isAbortable: boolean;
  isLockedByHitl: boolean;
  isDisabled?: boolean;
  statusText: string;
  inputInvalid: boolean;
  inputRef: React.RefObject<HTMLTextAreaElement | null>;
}

export function ChatComposer({
  value,
  onChange,
  onSubmit,
  onAbort,
  isStreaming,
  isAbortable,
  isLockedByHitl,
  isDisabled = false,
  statusText,
  inputInvalid,
  inputRef,
}: ChatComposerProps) {
  const locked = isLockedByHitl && !isStreaming;
  const charCount = value.length;
  const showCounter = charCount >= CHAT_COUNTER_VISIBLE_CHARS;
  const warnCounter = charCount >= CHAT_WARN_CHARS;
  const canSend = !isDisabled && !isStreaming && !isLockedByHitl && value.trim().length > 0;

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      // Guard IME composition (Korean input) BEFORE calling preventDefault / submit.
      if (event.nativeEvent.isComposing || event.keyCode === 229) {
        return;
      }
      event.preventDefault();
      if (canSend) {
        onSubmit();
      }
    }
  };

  const handleFormSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (isStreaming && isAbortable) {
      onAbort();
      return;
    }
    if (!isDisabled && !isStreaming && !isLockedByHitl) {
      onSubmit();
    }
  };

  return (
    <div className="bg-surface px-6 pt-3 pb-5 flex-none max-md:px-3 max-md:pt-2 max-md:pb-3">
      <form
        onSubmit={handleFormSubmit}
        noValidate
        data-locked={String(locked)}
        className={cn(
          "max-w-[720px] mx-auto border border-line rounded-2xl px-4 pt-3 pb-2.5 flex flex-col gap-2 transition-colors",
          locked
            ? "bg-recessed shadow-none"
            : "bg-surface shadow-sm focus-within:border-line-strong",
        )}
      >
        <label htmlFor="chat-message-input" className="sr-only">
          메시지 입력
        </label>

        {locked ? (
          <div className="text-[13px] text-ink-subtle py-1.5 leading-normal">
            위 요청을 승인하거나 거절하면 대화를 이어갈 수 있습니다.
          </div>
        ) : (
          <textarea
            ref={inputRef}
            id="chat-message-input"
            name="message"
            rows={2}
            maxLength={MAX_CHAT_CHARS}
            value={value}
            disabled={locked || isDisabled}
            aria-invalid={inputInvalid ? "true" : "false"}
            aria-describedby="chat-stream-status"
            placeholder="무엇이든 물어보세요..."
            onChange={(e) => onChange(e.target.value)}
            onKeyDown={handleKeyDown}
            className="w-full border-0 p-0 min-h-11 max-h-48 resize-none bg-transparent text-sm leading-relaxed text-ink placeholder:text-ink-faint focus:outline-none"
          />
        )}

        <div className="flex items-center justify-between gap-3">
          <div className="inline-flex items-center gap-2.5 text-xs text-ink-faint min-w-0">
            <span id="chat-stream-status" role="status" aria-live="polite">
              {statusText}
            </span>
            {showCounter ? (
              <span
                className={cn(
                  "num-tabular",
                  warnCounter && "text-warn-text font-semibold",
                )}
              >
                {charCount.toLocaleString("ko-KR")} / {MAX_CHAT_CHARS.toLocaleString("ko-KR")}
              </span>
            ) : null}
          </div>

          {isStreaming && isAbortable ? (
            <button
              type="button"
              onClick={onAbort}
              aria-label="응답 생성 중단"
              title="응답 생성 중단"
              data-mode="abort"
              className="w-8 h-8 rounded-full bg-danger-solid hover:bg-danger-solid-hover text-white inline-flex items-center justify-center flex-none cursor-pointer transition-colors"
            >
              <Square className="h-3.5 w-3.5 fill-current" aria-hidden="true" />
            </button>
          ) : (
            <button
              type="submit"
              disabled={!canSend}
              aria-label="메시지 전송"
              title="메시지 전송"
              className="w-8 h-8 rounded-full bg-ink hover:bg-ink-hover text-white inline-flex items-center justify-center flex-none cursor-pointer transition-colors disabled:bg-line disabled:text-ink-zero disabled:cursor-not-allowed"
            >
              <ArrowUp className="h-4 w-4" aria-hidden="true" />
            </button>
          )}
        </div>
      </form>
    </div>
  );
}
