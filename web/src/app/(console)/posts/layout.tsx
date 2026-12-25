import * as React from "react";
import { MasterDetailShell } from "@/components/patterns/master-detail-shell";
import { Skeleton } from "@/components/ui/skeleton";
import { PostsListPane } from "@/features/posts/posts-list-pane";

function ListSkeleton() {
  return (
    <div className="p-5 flex flex-col gap-3">
      <Skeleton className="h-9 w-full" />
      <Skeleton className="h-8 w-full" />
      <Skeleton className="h-8 w-full" />
    </div>
  );
}

export default function PostsLayout({ children }: { children: React.ReactNode }) {
  return (
    <MasterDetailShell
      basePath="/posts"
      listPane={
        <React.Suspense fallback={<ListSkeleton />}>
          <PostsListPane />
        </React.Suspense>
      }
      detailPane={children}
    />
  );
}
