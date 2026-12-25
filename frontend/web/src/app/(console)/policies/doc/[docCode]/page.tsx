import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { PolicyDetailPane } from "@/features/policies/policy-detail-pane";

function safeDecode(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export default async function PolicyDetailPage({
  params,
}: {
  params: Promise<{ docCode: string }>;
}) {
  const { docCode } = await params;
  return (
    <React.Suspense fallback={<Skeleton className="m-6 h-64 w-auto" />}>
      <PolicyDetailPane docCode={safeDecode(docCode)} />
    </React.Suspense>
  );
}
