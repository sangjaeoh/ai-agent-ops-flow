import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { PolicyEditorForm } from "@/features/policies/policy-editor-form";

export default function NewPolicyPage() {
  return (
    <React.Suspense fallback={<Skeleton className="m-6 h-64 w-auto" />}>
      <PolicyEditorForm mode="create" />
    </React.Suspense>
  );
}
