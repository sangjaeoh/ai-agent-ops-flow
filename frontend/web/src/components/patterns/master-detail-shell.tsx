"use client";

import * as React from "react";
import { usePathname, useSelectedLayoutSegments } from "next/navigation";
import { useGuardedRouter } from "@/providers/navigation-guard-provider";

export interface MasterDetailShellProps {
  basePath: string;
  listPane: React.ReactNode;
  detailPane: React.ReactNode;
}

export function MasterDetailShell({
  basePath,
  listPane,
  detailPane,
}: MasterDetailShellProps) {
  const segments = useSelectedLayoutSegments();
  const pathname = usePathname();
  const guardedRouter = useGuardedRouter();

  const detailOpen = segments.length > 0;
  const isEditOrCreate =
    segments[0] === "new" || segments[segments.length - 1] === "edit";

  // Escape closes read/preview detail pane when no modal/popover/input is active.
  React.useEffect(() => {
    if (!detailOpen || isEditOrCreate) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") {
        return;
      }
      if (
        document.querySelector("dialog[open]") ||
        document.querySelector(":popover-open")
      ) {
        return;
      }
      const active = document.activeElement;
      if (active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) {
        return;
      }
      const search = typeof window !== "undefined" ? window.location.search : "";
      void guardedRouter.push(`${basePath}${search}`);
    };
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [detailOpen, isEditOrCreate, basePath, pathname, guardedRouter]);

  return (
    <div
      className="split-workspace"
      data-detail-open={String(detailOpen)}
      data-mobile-pane={detailOpen ? "detail" : "list"}
    >
      <div className="pane-list">{listPane}</div>
      <div className="pane-detail">{detailPane}</div>
    </div>
  );
}
