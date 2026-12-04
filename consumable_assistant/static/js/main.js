/* Application entry point: bootstrap auth check, module router, DSH shell, and SSE live sync. */

import { refreshAdminUsersView } from "./admin-users-view.js";
import { abortOpenConfirmModal, apiRequest } from "./api.js";
import {
  bindForcePasswordModal,
  openAccountSettingsDialog,
  renderAuthScreen,
} from "./auth-view.js";
import { refreshBatchView } from "./batch-view.js";
import {
  bindSidebarChatControls,
  createNewConversation,
  loadSidebarConversationsOnly,
  refreshChatView,
  selectConversationFromSidebar,
  teardownChatStream,
} from "./chat-view.js";
import {
  applyLowStockFilterAndLoad,
  refreshInventoryView,
  updateHeaderAlertBadge,
} from "./inventory-view.js";
import {
  can,
  clearAuthState,
  getAllowedModules,
  on,
  setAuthState,
  store,
} from "./state.js";
import {
  $,
  clearGlobalError,
  closeModal,
  openModal,
  refreshIcons,
  toast,
} from "./utils.js";
import { refreshWorkflowsView } from "./workflows-view.js";

let appEventSource = null;

function closeMobileDrawer() {
  const drawer = $("#navigationDrawer");
  if (drawer?.open) {
    drawer.close();
  }
}

function restoreSidebarFromDrawer() {
  const frame = $("#appFrame");
  const sidebar = $("#sidebar");
  if (frame && sidebar && sidebar.parentElement !== frame) {
    frame.prepend(sidebar);
  }
}

function openMobileDrawer() {
  const drawer = $("#navigationDrawer");
  const slot = $("#mobileSidebarSlot");
  const sidebar = $("#sidebar");
  if (!drawer || !slot || !sidebar) return;
  slot.appendChild(sidebar);
  if (!drawer.open) drawer.showModal();
}

function initShellListeners() {
  document.addEventListener("click", (ev) => {
    const closeBtn = ev.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.dataset.closeModal);
    }
  });

  $("#dismissErrorBtn")?.addEventListener("click", clearGlobalError);

  $("#authThemeBtn")?.addEventListener("click", () => {
    const cur = localStorage.getItem("lab-theme") || "system";
    const next = cur === "dark" ? "light" : "dark";
    globalThis.applyLabTheme?.(next);
    toast(next === "dark" ? "已切换为深色外观" : "已切换为浅色外观");
  });

  const frame = $("#appFrame");
  const savedCollapsed = localStorage.getItem("lab-sidebar-collapsed") === "true";
  if (frame && savedCollapsed) frame.dataset.collapsed = "true";

  $("#collapseSidebarBtn")?.addEventListener("click", () => {
    const next = frame.dataset.collapsed !== "true";
    frame.dataset.collapsed = String(next);
    localStorage.setItem("lab-sidebar-collapsed", String(next));
  });

  // Original DSH mobile navigation dialog
  $("#openNavigation")?.addEventListener("click", openMobileDrawer);
  $("#closeNavigation")?.addEventListener("click", closeMobileDrawer);
  const navDrawer = $("#navigationDrawer");
  if (navDrawer) {
    navDrawer.addEventListener("close", restoreSidebarFromDrawer);
    navDrawer.addEventListener("click", (ev) => {
      if (ev.target === navDrawer) closeMobileDrawer();
    });
  }
  globalThis.addEventListener("resize", () => {
    if (globalThis.innerWidth >= 768) closeMobileDrawer();
  });

  // Primary navigation
  $("#primaryNav")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-module]");
    if (!btn) return;
    closeMobileDrawer();
    void navigateToModule(btn.dataset.module);
  });

  $("#brandHomeLink")?.addEventListener("click", (ev) => {
    ev.preventDefault();
    closeMobileDrawer();
    const allowed = getAllowedModules();
    if (allowed.length) void navigateToModule(allowed[0].id);
  });

  // New conversation buttons (sidebar & header)
  const triggerNewChat = async () => {
    if (!can("ai:chat")) return;
    closeMobileDrawer();
    await navigateToModule("chat", { skipRefresh: true });
    await createNewConversation();
  };
  $("#newChatBtn")?.addEventListener("click", () => void triggerNewChat());
  $("#headerNewChatBtn")?.addEventListener("click", () => void triggerNewChat());

  // Header quick search & refresh & low-stock
  $("#quickSearchBtn")?.addEventListener("click", () => {
    if (can("inventory:read")) void navigateToModule("inventory");
  });
  $("#refreshModuleBtn")?.addEventListener("click", () => void refreshCurrentModule());
  $("#lowStockQuickBtn")?.addEventListener("click", async () => {
    await navigateToModule("inventory", { skipRefresh: true });
    await applyLowStockFilterAndLoad();
  });

  // Sidebar conversation thread clicks (jump directly into AI chat from any tab)
  bindSidebarChatControls(async (threadId) => {
    closeMobileDrawer();
    if (store.activeModule !== "chat") {
      await navigateToModule("chat", { skipRefresh: true });
    }
    await selectConversationFromSidebar(threadId);
  });

  // Account settings & logout
  $("#userMenuBtn")?.addEventListener("click", () => {
    closeMobileDrawer();
    void openAccountSettingsDialog(performLogout);
  });
  $("#quickLogoutBtn")?.addEventListener("click", () => void performLogout());
  bindForcePasswordModal(performLogout);

  // Keyboard shortcut Ctrl/Cmd + K -> New AI Chat
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k" && store.authenticated && can("ai:chat")) {
      if (!document.querySelector("dialog[open]")) {
        ev.preventDefault();
        void triggerNewChat();
      }
    }
  });

  // Browser Back / Forward
  globalThis.addEventListener("popstate", () => {
    if (!store.authenticated) return;
    const requested = new URLSearchParams(location.search).get("tab") || "";
    void navigateToModule(resolveRequestedTab(requested), { pushHistory: false });
  });

  // Event bus subscriptions
  on("auth:logged-in", () => void bootstrapApp());
  on("auth:expired", ({ detail }) => {
    teardownRealtimeStreams();
    abortOpenConfirmModal();
    clearAuthState();
    showAuthView(detail || "登录会话已过期，请重新登录");
  });
  on("user:updated", () => renderUserSidebarBadge());
  on("data:mutated", () => void refreshCurrentModule());
}

function teardownRealtimeStreams() {
  teardownChatStream();
  if (appEventSource) {
    appEventSource.close();
    appEventSource = null;
  }
}

async function performLogout() {
  closeMobileDrawer();
  teardownRealtimeStreams();
  try {
    await apiRequest("/api/auth/logout", { method: "POST", skipAuthRedirect: true });
  } catch {
    // ignore network failure on logout
  }
  clearAuthState();
  toast("已安全退出登录");
  await bootstrapApp();
}

function showAuthView(message = "") {
  restoreSidebarFromDrawer();
  $("#appFrame").hidden = true;
  $("#authScreen").hidden = false;
  renderAuthScreen({ message });
}

function renderUserSidebarBadge() {
  const u = store.user;
  if (!u) return;
  const name = u.display_name || u.username;
  $("#sidebarUserName").textContent = name;
  $("#sidebarUserRoleBadge").textContent = u.is_admin
    ? "超级管理员"
    : u.template_name || `已授权 ${u.permissions?.length || 0} 项权限`;
}

function renderNavigationVisibility() {
  const allowed = getAllowedModules();
  const allowedIds = new Set(allowed.map((m) => m.id));

  document.querySelectorAll("#primaryNav [data-module]").forEach((btn) => {
    btn.hidden = !allowedIds.has(btn.dataset.module);
  });

  const hasChat = can("ai:chat");
  const hasInv = can("inventory:read");
  if ($("#newChatBtn")) $("#newChatBtn").hidden = !hasChat;
  if ($("#headerNewChatBtn")) $("#headerNewChatBtn").hidden = !hasChat;
  if ($("#chatSidebarSection")) $("#chatSidebarSection").hidden = !hasChat;
  if ($("#quickSearchBtn")) $("#quickSearchBtn").hidden = !hasInv;
  if ($("#chatScopeBar")) $("#chatScopeBar").hidden = !can("admin:users");

  refreshIcons();
}

function resolveRequestedTab(rawTab) {
  const allowed = getAllowedModules();
  if (!allowed.length) return "";
  if (rawTab === "alerts" && allowed.some((m) => m.id === "inventory")) {
    return "inventory:alerts";
  }
  if (allowed.some((m) => m.id === rawTab)) {
    return rawTab;
  }
  return allowed[0].id;
}

export async function navigateToModule(
  targetSpec,
  { pushHistory = true, skipRefresh = false } = {}
) {
  clearGlobalError();
  const isAlertsShortcut = targetSpec === "inventory:alerts";
  const moduleId = isAlertsShortcut ? "inventory" : targetSpec;
  const allowed = getAllowedModules();
  const meta = allowed.find((m) => m.id === moduleId) || allowed[0];
  if (!meta) return;

  store.activeModule = meta.id;
  document.body.dataset.page = meta.id;

  // Toggle module containers using original .tab-panel.active convention
  for (const m of ["inventory", "chat", "workflows", "batch", "admin"]) {
    const sec = document.getElementById(`view-${m}`);
    if (sec) {
      sec.classList.toggle("active", m === meta.id);
    }
  }

  document.querySelectorAll("#primaryNav [data-module]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.module === meta.id);
  });

  if (meta.id !== "chat") teardownChatStream();

  $("#pageTitle").textContent = meta.title;

  if (pushHistory) {
    const url = new URL(location.href);
    url.searchParams.set("tab", meta.id);
    history.pushState({}, "", url);
  }

  if (!skipRefresh) {
    if (isAlertsShortcut) {
      await applyLowStockFilterAndLoad();
    } else {
      await refreshCurrentModule();
    }
  }
}

async function refreshCurrentModule() {
  const active = store.activeModule;
  if (active === "inventory") await refreshInventoryView();
  else if (active === "chat") await refreshChatView();
  else if (active === "workflows") await refreshWorkflowsView();
  else if (active === "batch") await refreshBatchView();
  else if (active === "admin") await refreshAdminUsersView();
}

function connectGlobalEventsStream() {
  if (appEventSource) appEventSource.close();
  let firstMessage = true;
  const es = new EventSource("/api/events");
  es.onmessage = () => {
    if (firstMessage) {
      firstMessage = false;
      return;
    }
    if (store.activeModule !== "chat") {
      clearTimeout(connectGlobalEventsStream.timer);
      connectGlobalEventsStream.timer = setTimeout(() => {
        if (store.authenticated && store.activeModule === "inventory") {
          void refreshInventoryView();
        }
      }, 600);
    }
  };
  appEventSource = es;
}

async function bootstrapApp() {
  clearGlobalError();
  try {
    const status = await apiRequest("/api/auth/status", { skipAuthRedirect: true });
    setAuthState(status);

    if (!status.authenticated) {
      showAuthView();
      return;
    }

    const cfg = await apiRequest("/api/config");
    store.config = cfg;

    $("#authScreen").hidden = true;
    $("#appFrame").hidden = false;

    const banner = $("#profileBanner");
    const notices = [];
    if (cfg.simulated) notices.push("当前运行在本地模拟环境（simulation）。");
    if (!cfg.inventory_confirmed && cfg.profile === "production") {
      notices.push("部分初始台账数量尚未经实物清点，出库前请核对实物。");
    }
    banner.textContent = notices.join(" ");
    banner.hidden = notices.length === 0;

    renderUserSidebarBadge();
    renderNavigationVisibility();

    if (store.user?.must_change_password) {
      openModal("forcePasswordDialog");
    }

    if (can("inventory:read")) {
      apiRequest("/api/stats")
        .then((s) => updateHeaderAlertBadge(s.low_stock_count || 0))
        .catch(() => {});
    }
    if (can("ai:chat")) {
      void loadSidebarConversationsOnly();
    }

    const rawTab = new URLSearchParams(location.search).get("tab") || "";
    await navigateToModule(resolveRequestedTab(rawTab), { pushHistory: false });
    connectGlobalEventsStream();
  } catch (err) {
    showAuthView(err.message || "无法连接服务器，请稍后重试");
  }
}

initShellListeners();
void bootstrapApp();
