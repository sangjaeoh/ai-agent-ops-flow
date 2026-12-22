export const state = {
  activeView: "chat",
  currentThreadId: null,
  pendingThreadTitle: "",
  threads: [],
  isStreaming: false,
  activeAbortController: null,
  hitlCounter: 0,

  adminKeyMemory: "",
  persistAdminKeySession: false,

  posts: [],
  postsCategory: "",
  postsLimit: 20,
  editingPostId: null,
  editingPostVersion: null,
  postsLoadedOnce: false,

  policies: [],
  policiesLoadedOnce: false,

  autoPoll: true,
  syncLimit: 20,
  pollTimer: null,
  healthInFlight: false,
  syncInFlight: false,
  metricsInFlight: false,
};
