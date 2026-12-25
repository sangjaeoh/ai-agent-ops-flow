"use client";

import * as React from "react";
import Link, { type LinkProps } from "next/link";
import { useRouter } from "next/navigation";
import { useConfirmDialog } from "@/providers/confirm-dialog-provider";

export interface DirtyGuardConfig {
  isDirty: boolean;
  title: string;
  message: string;
  confirmLabel?: string;
  onDiscard?: () => void;
}

interface NavigationGuardContextValue {
  setGuard: (id: string, config: DirtyGuardConfig | null) => void;
  hasDirtyGuard: () => boolean;
  confirmNavigation: () => Promise<boolean>;
}

const NavigationGuardContext = React.createContext<NavigationGuardContextValue | null>(null);

export function NavigationGuardProvider({ children }: { children: React.ReactNode }) {
  const { openConfirmDialog } = useConfirmDialog();
  const guardsRef = React.useRef<Map<string, DirtyGuardConfig>>(new Map());
  const [anyDirty, setAnyDirty] = React.useState(false);

  const syncDirtyFlag = React.useCallback(() => {
    let dirty = false;
    for (const cfg of guardsRef.current.values()) {
      if (cfg.isDirty) {
        dirty = true;
        break;
      }
    }
    setAnyDirty(dirty);
  }, []);

  const setGuard = React.useCallback(
    (id: string, config: DirtyGuardConfig | null) => {
      if (!config || !config.isDirty) {
        guardsRef.current.delete(id);
      } else {
        guardsRef.current.set(id, config);
      }
      syncDirtyFlag();
    },
    [syncDirtyFlag],
  );

  const hasDirtyGuard = React.useCallback(() => {
    for (const cfg of guardsRef.current.values()) {
      if (cfg.isDirty) {
        return true;
      }
    }
    return false;
  }, []);

  const confirmNavigation = React.useCallback(async (): Promise<boolean> => {
    const dirtyGuards = Array.from(guardsRef.current.values()).filter((g) => g.isDirty);
    const first = dirtyGuards[0];
    if (!first) {
      return true;
    }
    const { confirmed } = await openConfirmDialog({
      title: first.title,
      message: first.message,
      confirmLabel: first.confirmLabel ?? "버리고 이동",
      tone: "danger",
    });
    if (confirmed) {
      for (const g of dirtyGuards) {
        g.onDiscard?.();
      }
      guardsRef.current.clear();
      setAnyDirty(false);
    }
    return confirmed;
  }, [openConfirmDialog]);

  React.useEffect(() => {
    if (!anyDirty) {
      return;
    }
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => {
      window.removeEventListener("beforeunload", handleBeforeUnload);
    };
  }, [anyDirty]);

  const value = React.useMemo(
    () => ({ setGuard, hasDirtyGuard, confirmNavigation }),
    [setGuard, hasDirtyGuard, confirmNavigation],
  );

  return (
    <NavigationGuardContext.Provider value={value}>
      {children}
    </NavigationGuardContext.Provider>
  );
}

export function useNavigationGuard(): NavigationGuardContextValue {
  const ctx = React.useContext(NavigationGuardContext);
  if (!ctx) {
    throw new Error("useNavigationGuard must be used inside NavigationGuardProvider");
  }
  return ctx;
}

export function useRegisterDirtyGuard(id: string, config: DirtyGuardConfig): void {
  const { setGuard } = useNavigationGuard();
  const onDiscardRef = React.useRef(config.onDiscard);
  React.useEffect(() => {
    onDiscardRef.current = config.onDiscard;
  }, [config.onDiscard]);

  React.useEffect(() => {
    setGuard(id, {
      isDirty: config.isDirty,
      title: config.title,
      message: config.message,
      confirmLabel: config.confirmLabel,
      onDiscard: () => onDiscardRef.current?.(),
    });
    return () => {
      setGuard(id, null);
    };
  }, [id, config.isDirty, config.title, config.message, config.confirmLabel, setGuard]);
}

export function useGuardedRouter() {
  const router = useRouter();
  const { confirmNavigation } = useNavigationGuard();

  const push = React.useCallback(
    async (href: string, options?: { scroll?: boolean; skipGuard?: boolean }) => {
      if (!options?.skipGuard) {
        const ok = await confirmNavigation();
        if (!ok) {
          return false;
        }
      }
      router.push(href, { scroll: options?.scroll });
      return true;
    },
    [router, confirmNavigation],
  );

  const replace = React.useCallback(
    async (href: string, options?: { scroll?: boolean; skipGuard?: boolean }) => {
      if (!options?.skipGuard) {
        const ok = await confirmNavigation();
        if (!ok) {
          return false;
        }
      }
      router.replace(href, { scroll: options?.scroll });
      return true;
    },
    [router, confirmNavigation],
  );

  return { push, replace };
}

export interface GuardedLinkProps
  extends Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, keyof LinkProps>,
    LinkProps {
  children: React.ReactNode;
  beforeNavigate?: () => Promise<boolean> | boolean;
}

export function GuardedLink({
  href,
  onClick,
  beforeNavigate,
  children,
  ...props
}: GuardedLinkProps) {
  const router = useRouter();
  const { hasDirtyGuard, confirmNavigation } = useNavigationGuard();

  const handleClick = async (event: React.MouseEvent<HTMLAnchorElement>) => {
    onClick?.(event);
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey ||
      props.target === "_blank"
    ) {
      return;
    }

    const needsGuard = hasDirtyGuard() || Boolean(beforeNavigate);
    if (!needsGuard) {
      return;
    }

    event.preventDefault();
    if (beforeNavigate) {
      const customOk = await beforeNavigate();
      if (!customOk) {
        return;
      }
    }
    const ok = await confirmNavigation();
    if (!ok) {
      return;
    }
    router.push(typeof href === "string" ? href : String(href));
  };

  return (
    <Link href={href} onClick={handleClick} {...props}>
      {children}
    </Link>
  );
}
