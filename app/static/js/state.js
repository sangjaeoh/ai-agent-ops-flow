export const state = {
  activeView: "chat",
  historyCollapsedManually: null,

  employees: [],
  selectedUserId: "",
  selectedEmployee: null,

  adminKeyMemory: "",
  persistAdminKeySession: false,

  currentThreadId: null,
  currentThreadTitle: "",
  pendingThreadTitle: "",
  threads: [],
  pendingHitl: null,
  isStreaming: false,
  activeAbortController: null,
  hitlCounter: 0,

  posts: [],
  postsCategory: "",
  postsSearch: "",
  postsLimit: 100,
  selectedPostId: null,
  postsMode: "preview", // "preview" | "edit" | "create"
  postsDraftTab: "write", // "write" | "preview"
  postsDirty: false,
  editingPostVersion: null,
  postsLoadedOnce: false,

  policies: [],
  policiesSearch: "",
  policiesLimit: 100,
  selectedPolicyCode: null,
  policiesMode: "preview", // "preview" | "edit" | "create"
  policiesDraftTab: "write", // "write" | "preview"
  policiesDirty: false,
  policiesLoadedOnce: false,

  autoPoll: true,
  syncLimit: 20,
  syncFilter: "all", // "all" | "issues"
  lastSyncData: null,
  lastReadyData: null,
  pollTimer: null,
  healthInFlight: false,
  syncInFlight: false,
  syncConsecutiveErrors: 0,
};
