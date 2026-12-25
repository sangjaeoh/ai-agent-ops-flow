import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { PostEditorForm } from "@/features/posts/post-editor-form";

export default function NewPostPage() {
  return (
    <React.Suspense fallback={<Skeleton className="m-6 h-64 w-auto" />}>
      <PostEditorForm mode="create" />
    </React.Suspense>
  );
}
