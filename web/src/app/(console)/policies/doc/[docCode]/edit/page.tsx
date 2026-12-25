import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { PolicyEditorForm } from "@/features/policies/policy-editor-form";

function safeDecode(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export default async function EditPolicyPage({
  params,
}: {
  params: Promise<{ docCode: string }>;
}) {
  const { docCode } = await params;
  return (
    <React.Suspense fallback={<Skeleton className="m-6 h-64 w-auto" />}>
      <PolicyEditorForm mode="edit" docCode={safeDecode(docCode)} />
    </React.Suspense>
  );
}
