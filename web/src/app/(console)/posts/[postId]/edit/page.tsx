import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { PostEditorForm } from "@/features/posts/post-editor-form";

function safeDecode(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export default async function EditPostPage({
  params,
}: {
  params: Promise<{ postId: string }>;
}) {
  const { postId } = await params;
  return (
    <React.Suspense fallback={<Skeleton className="m-6 h-64 w-auto" />}>
      <PostEditorForm mode="edit" postId={safeDecode(postId)} />
    </React.Suspense>
  );
}
