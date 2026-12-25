import * as React from "react";
import { cn } from "@/lib/cn";

export interface TableContainerProps extends React.HTMLAttributes<HTMLDivElement> {
  ariaLabel: string;
}

export function TableContainer({
  ariaLabel,
  className,
  children,
  ...props
}: TableContainerProps) {
  return (
    <div
      tabIndex={0}
      role="region"
      aria-label={ariaLabel}
      className={cn("table-scroll", className)}
      {...props}
    >
      {children}
    </div>
  );
}

export function Table({
  className,
  ...props
}: React.TableHTMLAttributes<HTMLTableElement>) {
  return <table className={cn("hairline-table", className)} {...props} />;
}

export function TableHeader(props: React.HTMLAttributes<HTMLTableSectionElement>) {
  return <thead {...props} />;
}

export function TableBody(props: React.HTMLAttributes<HTMLTableSectionElement>) {
  return <tbody {...props} />;
}

export interface TableRowProps extends React.HTMLAttributes<HTMLTableRowElement> {
  selected?: boolean;
  clickable?: boolean;
}

export function TableRow({
  selected,
  clickable,
  className,
  ...props
}: TableRowProps) {
  return (
    <tr
      data-selected={selected !== undefined ? String(selected) : undefined}
      data-clickable={clickable ? "true" : undefined}
      className={className}
      {...props}
    />
  );
}

export function TableHead({
  scope = "col",
  ...props
}: React.ThHTMLAttributes<HTMLTableCellElement>) {
  return <th scope={scope} {...props} />;
}

export interface TableCellProps extends React.TdHTMLAttributes<HTMLTableCellElement> {
  mobileLabel?: string;
}

export function TableCell({ mobileLabel, ...props }: TableCellProps) {
  return <td data-label={mobileLabel} {...props} />;
}

export interface TableMessageRowProps {
  colSpan: number;
  message: string;
  tone?: "muted" | "error";
  action?: React.ReactNode;
}

export function TableMessageRow({
  colSpan,
  message,
  tone = "muted",
  action,
}: TableMessageRowProps) {
  return (
    <tr>
      <td
        colSpan={colSpan}
        className="empty-cell py-12 px-5 text-center text-[13px] text-ink-subtle"
      >
        <div
          className={cn(
            "inline-flex flex-col items-center gap-2.5",
            tone === "error" && "text-danger-text-strong",
          )}
        >
          <span>{message}</span>
          {action}
        </div>
      </td>
    </tr>
  );
}
