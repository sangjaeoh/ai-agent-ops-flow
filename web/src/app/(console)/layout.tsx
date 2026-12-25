import * as React from "react";
import { ConsoleShell } from "@/components/patterns/console-shell";
import { ConfirmDialogProvider } from "@/providers/confirm-dialog-provider";
import { ConsoleSessionProvider } from "@/providers/console-session-provider";
import { NavigationGuardProvider } from "@/providers/navigation-guard-provider";

export default function ConsoleLayout({ children }: { children: React.ReactNode }) {
  return (
    <ConfirmDialogProvider>
      <NavigationGuardProvider>
        <ConsoleSessionProvider>
          <ConsoleShell>{children}</ConsoleShell>
        </ConsoleSessionProvider>
      </NavigationGuardProvider>
    </ConfirmDialogProvider>
  );
}
