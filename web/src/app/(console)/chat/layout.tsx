import * as React from "react";
import { ChatWorkspace } from "@/features/chat/chat-workspace";

export default function ChatLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <ChatWorkspace />
      {children}
    </>
  );
}
