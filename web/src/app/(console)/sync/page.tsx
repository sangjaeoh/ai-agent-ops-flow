import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { SyncDashboard } from "@/features/sync/sync-dashboard";

function SyncSkeleton() {
  return (
    <div className="px-7 pt-8 max-w-[1000px] w-full mx-auto flex flex-col gap-6">
      <Skeleton className="h-12 w-72" />
      <Skeleton className="h-24 w-full rounded-xl" />
      <Skeleton className="h-48 w-full" />
    </div>
  );
}

export default function SyncPage() {
  return (
    <React.Suspense fallback={<SyncSkeleton />}>
      <SyncDashboard />
    </React.Suspense>
  );
}
