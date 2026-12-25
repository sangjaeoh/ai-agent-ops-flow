import { z } from "zod";

export const PAGE_SIZES = [20, 50, 100] as const;
export type AllowedPageSize = (typeof PAGE_SIZES)[number];

export const postCategoryParamSchema = z
  .enum(["", "NOTICE", "QNA", "OPS"])
  .catch("");

export const syncStatusParamSchema = z.enum(["all", "issues"]).catch("all");

// INVARIANT: matches backend/shared/src/shared/http/schemas.py MAX_PAGE_NUMBER
export const MAX_PAGE_NUMBER = 1000;

export const positivePageSchema = z.coerce
  .number()
  .int()
  .min(1)
  .max(MAX_PAGE_NUMBER)
  .catch(1);

export const pageSizeSchema = z.coerce
  .number()
  .int()
  .refine((val): val is AllowedPageSize => PAGE_SIZES.includes(val as AllowedPageSize))
  .catch(20);

export const postsListParamsSchema = z.object({
  category: postCategoryParamSchema.default(""),
  page: positivePageSchema.default(1),
  size: pageSizeSchema.default(20),
});

export const policiesListParamsSchema = z.object({
  page: positivePageSchema.default(1),
  size: pageSizeSchema.default(20),
});

export const syncListParamsSchema = z.object({
  status: syncStatusParamSchema.default("all"),
  page: positivePageSchema.default(1),
  size: pageSizeSchema.default(20),
});

export type PostsListParams = z.infer<typeof postsListParamsSchema>;
export type PoliciesListParams = z.infer<typeof policiesListParamsSchema>;
export type SyncListParams = z.infer<typeof syncListParamsSchema>;
