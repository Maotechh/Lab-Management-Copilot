/* Centralized frontend state store, permission checks, and lightweight event bus. */

const bus = new EventTarget();

export const MODULE_DEFINITIONS = [
  {
    id: "inventory",
    title: "库存与出入库",
    subtitle: "按名称、规格、房间或柜位查找，支持行内快捷入库与消耗出库",
    icon: "package-search",
    check: (can) => can("inventory:read"),
  },
  {
    id: "chat",
    title: "AI 助手",
    subtitle: "自然语言查询库存、识别清单照片或表格、生成待确认业务计划",
    icon: "sparkles",
    check: (can) => can("ai:chat"),
  },
  {
    id: "workflows",
    title: "业务单据与流水",
    subtitle: "查询库存变动历史、办理借用归还、教学清单核对排课与采购跟踪",
    icon: "clipboard-list",
    check: (_can, canAny) =>
      canAny(
        "workflow:read",
        "stock:borrow",
        "stock:return",
        "lesson:prepare",
        "lesson:schedule",
        "purchase:request",
        "purchase:receive",
        "history:undo_own",
        "history:undo"
      ),
  },
  {
    id: "batch",
    title: "批量库存与柜位",
    subtitle: "Excel/CSV 批量入库与实盘清点、多选批量操作、整柜转移与批次撤回",
    icon: "layers",
    check: (_can, canAny) =>
      canAny(
        "import:add",
        "import:stocktake",
        "catalog:write",
        "location:write",
        "history:undo"
      ),
  },
  {
    id: "admin",
    title: "账号与权限",
    subtitle: "创建与启停账号、配置 22 项细粒度权限、维护自定义权限模板与安全审计",
    icon: "shield-check",
    check: (can) => can("admin:users"),
  },
];

export const store = {
  authenticated: false,
  needsSetup: false,
  user: null,
  permissionSet: new Set(),
  permissionCatalog: [],
  config: null,
  activeModule: "inventory",
  stats: null,
  rooms: [],
  categories: [],
};

export function setAuthState(statusPayload) {
  store.authenticated = Boolean(statusPayload?.authenticated);
  store.needsSetup = Boolean(statusPayload?.needs_setup);
  store.user = statusPayload?.user || null;
  store.permissionSet = new Set(store.user?.permissions || []);
  if (Array.isArray(statusPayload?.permission_catalog)) {
    store.permissionCatalog = statusPayload.permission_catalog;
  }
}

export function clearAuthState() {
  store.authenticated = false;
  store.user = null;
  store.permissionSet = new Set();
  store.config = null;
}

export function can(permissionCode) {
  if (!store.user) return false;
  if (store.user.is_admin) return true;
  return store.permissionSet.has(permissionCode);
}

export function canAny(...codes) {
  return codes.some((code) => can(code));
}

export function getAllowedModules() {
  return MODULE_DEFINITIONS.filter((mod) => mod.check(can, canAny));
}

export function on(eventName, handler) {
  const wrapper = (ev) => handler(ev.detail);
  bus.addEventListener(eventName, wrapper);
  return () => bus.removeEventListener(eventName, wrapper);
}

export function emit(eventName, detail = {}) {
  bus.dispatchEvent(new CustomEvent(eventName, { detail }));
}
