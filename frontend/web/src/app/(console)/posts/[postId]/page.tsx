import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { PostDetailPane } from "@/features/posts/post-detail-pane";

function safeDecode(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export default async function PostDetailPage({
  params,
}: {
  params: Promise<{ postId: string }>;
}) {
  const { postId } = await params;
  return (
    <React.Suspense fallback={<Skeleton className="m-6 h-64 w-auto" />}>
      <PostDetailPane postId={safeDecode(postId)} />
    </React.Suspense>
  );
}
