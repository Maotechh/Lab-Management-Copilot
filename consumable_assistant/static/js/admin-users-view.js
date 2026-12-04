/* Module 5: Administrator Account Management, 22-Permission Matrix, Custom Templates, and Audit Logs. */

import { apiRequest } from "./api.js";
import { can, store } from "./state.js";
import {
  $,
  $$,
  closeModal,
  esc,
  fmtDate,
  openModal,
  refreshIcons,
  showGlobalError,
  tableHtml,
  toast,
} from "./utils.js";

const adminState = {
  mounted: false,
  activeTab: "users",
  permGroups: [],
  defaultPerms: [],
  users: [],
  templates: [],
};

export function mountAdminUsersView() {
  if (adminState.mounted) return;
  const root = $("#view-admin");
  if (!root) return;

  root.innerHTML = `
    <div class="page-intro">
      <span class="eyebrow">系统访问控制</span>
      <h2>账号与细粒度权限管理</h2>
      <p>分配校内成员登录账号、按需勾选 22 项细粒度业务权限，并维护可复用的自定义权限模板。</p>
    </div>
    <div id="adminSubtabs" class="subtabs">
      <button type="button" class="subtab-btn active" data-adm-tab="users">账号与细粒度权限</button>
      <button type="button" class="subtab-btn" data-adm-tab="templates">自定义权限模板</button>
      <button type="button" class="subtab-btn" data-adm-tab="audit">安全审计日志</button>
    </div>
    <div id="adminTabBody"></div>
  `;

  $("#adminSubtabs", root).addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-adm-tab]");
    if (!btn) return;
    adminState.activeTab = btn.dataset.admTab;
    $("#adminSubtabs", root)
      .querySelectorAll("button")
      .forEach((b) => b.classList.toggle("active", b === btn));
    void refreshAdminUsersView();
  });

  adminState.mounted = true;
}

export async function refreshAdminUsersView() {
  if (!can("admin:users")) return;
  mountAdminUsersView();

  try {
    const [permMeta, tplData] = await Promise.all([
      apiRequest("/api/admin/permissions"),
      apiRequest("/api/admin/permission-templates"),
    ]);
    adminState.permGroups = permMeta.groups || [];
    adminState.defaultPerms = permMeta.default_user_permissions || [];
    adminState.templates = tplData.rows || [];

    const body = $("#adminTabBody");
    if (adminState.activeTab === "users") {
      await renderUsersPanel(body);
    } else if (adminState.activeTab === "templates") {
      renderTemplatesPanel(body);
    } else {
      await renderAuditPanel(body);
    }
    refreshIcons();
  } catch (err) {
    showGlobalError(err.message || "加载账号与权限数据失败");
  }
}

// Helper: Render interactive 7-group 22-permission checkbox matrix
function buildPermissionMatrixHtml(selectedSet) {
  return `
    <div class="perm-groups-grid">
      ${adminState.permGroups
        .map((g) => {
          const items = g.permissions || [];
          return `
            <div class="perm-group-card" data-perm-group="${esc(g.category)}">
              <div class="perm-group-header">
                <strong style="font-size:13.5px">${esc(g.label)}</strong>
                <div class="row-actions">
                  <button type="button" class="quiet btn-xs" data-group-toggle="all">全选</button>
                  <button type="button" class="quiet btn-xs" data-group-toggle="none">清空</button>
                </div>
              </div>
              <div>
                ${items
                  .map(
                    (p) => `
                  <label class="perm-item-label">
                    <input type="checkbox" name="perm_code" value="${esc(p.code)}" ${selectedSet.has(p.code) ? "checked" : ""}>
                    <span class="perm-item-text">
                      <strong>${esc(p.name)} <code class="muted" style="font-weight:400;font-size:11px">${esc(p.code)}</code></strong>
                      <small>${esc(p.description)}</small>
                    </span>
                  </label>`
                  )
                  .join("")}
              </div>
            </div>
          `;
        })
        .join("")}
    </div>
  `;
}

function bindMatrixGroupToggles(rootContainer) {
  rootContainer.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-group-toggle]");
    if (!btn) return;
    const card = btn.closest("[data-perm-group]");
    if (!card) return;
    const check = btn.dataset.groupToggle === "all";
    card.querySelectorAll('input[name="perm_code"]').forEach((cb) => {
      cb.checked = check;
    });
  });
}

function collectCheckedPermissions(rootContainer) {
  return $$('input[name="perm_code"]:checked', rootContainer).map((cb) => cb.value);
}

// 1. 账号列表与管理
async function renderUsersPanel(container) {
  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>系统账号管理</h2>
          <p class="muted small-text" style="margin:2px 0 0">新建普通账号默认仅具备「查看库存 + 常规入库 + 消耗出库 + AI 助手」四项权限；可随时按需单人勾选调整或套用自定义模板。</p>
        </div>
        <button type="button" id="admCreateUserBtn" class="primary">
          <i data-lucide="user-plus" class="icon-sm" aria-hidden="true"></i>
          <span>新建账号</span>
        </button>
      </div>

      <form id="admUserFilterForm" class="filter-bar">
        <input id="admUserQ" class="search-grow" type="search" placeholder="搜索账号名或显示姓名…">
        <select id="admUserActive">
          <option value="">全部状态</option>
          <option value="true">启用中</option>
          <option value="false">已停用</option>
        </select>
        <button type="submit" class="secondary">查询</button>
      </form>

      <div id="admUsersTableBox"></div>
    </div>
  `;

  const loadList = async () => {
    const params = new URLSearchParams();
    const q = $("#admUserQ", container)?.value.trim();
    const active = $("#admUserActive", container)?.value;
    if (q) params.set("q", q);
    if (active) params.set("active", active);
    const res = await apiRequest(`/api/admin/users?${params.toString()}`);
    adminState.users = res.rows || [];
    renderUsersTable($("#admUsersTableBox", container));
  };

  $("#admUserFilterForm", container).onsubmit = (ev) => {
    ev.preventDefault();
    void loadList();
  };
  $("#admCreateUserBtn", container).onclick = () => openCreateUserModal(loadList);

  container.onclick = async (ev) => {
    const permBtn = ev.target.closest("[data-edit-perms]");
    if (permBtn) {
      const user = adminState.users.find((u) => u.id === Number(permBtn.dataset.editPerms));
      if (user) openEditUserPermissionsModal(user, loadList);
      return;
    }
    const pwdBtn = ev.target.closest("[data-reset-pwd]");
    if (pwdBtn) {
      const user = adminState.users.find((u) => u.id === Number(pwdBtn.dataset.resetPwd));
      if (user) openResetPasswordModal(user);
      return;
    }
    const toggleBtn = ev.target.closest("[data-toggle-active]");
    if (toggleBtn) {
      const user = adminState.users.find((u) => u.id === Number(toggleBtn.dataset.toggleActive));
      if (!user) return;
      try {
        await apiRequest(`/api/admin/users/${user.id}`, {
          method: "PATCH",
          json: { active: !user.active },
        });
        toast(user.active ? `已停用账号 ${user.username}` : `已恢复启用账号 ${user.username}`);
        await loadList();
      } catch (err) {
        showGlobalError(err.message);
      }
      return;
    }
    const roleBtn = ev.target.closest("[data-promote-admin]");
    if (roleBtn) {
      const user = adminState.users.find((u) => u.id === Number(roleBtn.dataset.promoteAdmin));
      if (!user || user.is_admin) return;
      if (!globalThis.confirm(`确定将「${user.display_name}」提升为拥有全部权限的超级管理员吗？（授予后其他超级管理员不能单方面撤销其超级管理员权限）`)) {
        return;
      }
      try {
        await apiRequest(`/api/admin/users/${user.id}`, {
          method: "PATCH",
          json: { is_admin: true },
        });
        toast(`已将 ${user.display_name} 设为超级管理员`);
        await loadList();
      } catch (err) {
        showGlobalError(err.message);
      }
    }
  };

  await loadList();
}

function renderUsersTable(box) {
  const totalPermsCount = adminState.permGroups.reduce((s, g) => s + (g.permissions?.length || 0), 0);
  box.innerHTML = tableHtml(
    ["账号名", "显示姓名", "角色与权限概况", "账号状态", "最近活跃", "管理操作"],
    adminState.users.map((u) => {
      const isSelf = u.id === store.user?.id;
      const roleBadges = u.is_admin
        ? `<span class="badge primary">超级管理员（全部 ${totalPermsCount} 项权限）</span>`
        : `<span class="badge">普通账号 · ${u.granted_permissions?.length || 0} / ${totalPermsCount} 项权限</span>` +
          (u.template_name ? ` <span class="badge ok">模板：${esc(u.template_name)}</span>` : "");

      const statusBadge = u.active
        ? `<span class="badge ok">正常启用</span>${u.must_change_password ? ' <span class="badge warn">待首次改密</span>' : ""}`
        : `<span class="badge danger">已停用</span>`;

      const actions = [];
      if (!u.is_admin) {
        actions.push(`<button type="button" class="btn-xs primary-soft-btn" data-edit-perms="${u.id}">配置权限</button>`);
      }
      actions.push(`<button type="button" class="btn-xs" data-reset-pwd="${u.id}">重置密码</button>`);
      if (store.user?.is_admin && !u.is_admin) {
        actions.push(
          `<button type="button" class="btn-xs quiet" data-promote-admin="${u.id}">设为超管</button>`
        );
      }
      if (!isSelf && !u.is_admin) {
        actions.push(
          `<button type="button" class="btn-xs ${u.active ? "danger-btn" : ""}" data-toggle-active="${u.id}">${u.active ? "停用" : "启用"}</button>`
        );
      }

      return [
        `<code>${esc(u.username)}</code>${isSelf ? ' <span class="badge">当前登录</span>' : ""}`,
        `<strong>${esc(u.display_name)}</strong>`,
        roleBadges,
        statusBadge,
        fmtDate(u.last_seen_at || u.created_at),
        `<div class="row-actions">${actions.join("")}</div>`,
      ];
    })
  );
}

function openCreateUserModal(onSuccess) {
  const eyebrow = $("#adminModalEyebrow");
  const title = $("#adminModalTitle");
  const body = $("#adminModalBody");
  eyebrow.textContent = "分配校内登录账号";
  title.textContent = "新建用户账号";

  body.innerHTML = `
    <form id="admCreateUserForm" class="form-stack">
      <div class="form-grid">
        <label class="field-block">
          <span>登录账号名（字母/数字/下划线/工号）</span>
          <input name="username" minlength="2" maxlength="64" placeholder="例如：zhangsan" required autofocus>
        </label>
        <label class="field-block">
          <span>显示姓名（真实姓名，自动记录至库存流水）</span>
          <input name="display_name" maxlength="64" placeholder="例如：张三" required>
        </label>
        <label class="field-block">
          <span>初始登录密码（至少 8 位）</span>
          <input type="password" name="initial_password" minlength="8" maxlength="128" placeholder="分配给该用户的初始密码" required>
        </label>
        <label class="field-block">
          <span>初始授权方式</span>
          <select name="grant_mode" id="admCreateGrantMode">
            <option value="default">极简默认权限（查库存 + 常规入库/出库 + AI）</option>
            ${adminState.templates.map((t) => `<option value="tpl:${t.id}">套用权限模板：${esc(t.name)}（${t.permissions.length} 项）</option>`).join("")}
            <option value="custom">手动勾选细粒度权限…</option>
            ${store.user?.is_admin ? '<option value="admin">超级管理员（拥有全部权限）</option>' : ""}
          </select>
        </label>
      </div>
      <label class="inline-check">
        <input type="checkbox" name="must_change_password" checked>
        要求该用户首次登录时修改初始密码
      </label>

      <div id="admCreateCustomMatrix" hidden>
        ${buildPermissionMatrixHtml(new Set(adminState.defaultPerms))}
      </div>

      <p id="admCreateErr" class="notice danger" hidden></p>
      <div class="dialog-footer" style="padding:12px 0 0">
        <button type="button" class="secondary" data-close-modal="adminModalDialog">取消</button>
        <button type="submit" class="primary">确认创建账号</button>
      </div>
    </form>
  `;

  const modeSelect = $("#admCreateGrantMode", body);
  const customBox = $("#admCreateCustomMatrix", body);
  bindMatrixGroupToggles(customBox);

  modeSelect.onchange = () => {
    customBox.hidden = modeSelect.value !== "custom";
  };

  $("#admCreateUserForm", body).onsubmit = async (ev) => {
    ev.preventDefault();
    const errEl = $("#admCreateErr", body);
    errEl.hidden = true;
    const fd = new FormData(ev.currentTarget);
    const mode = String(fd.get("grant_mode") || "default");
    const payload = {
      username: String(fd.get("username") || "").trim(),
      display_name: String(fd.get("display_name") || "").trim(),
      initial_password: String(fd.get("initial_password") || ""),
      must_change_password: Boolean(fd.get("must_change_password")),
      is_admin: mode === "admin",
    };
    if (mode.startsWith("tpl:")) {
      payload.template_id = Number(mode.slice(4));
    } else if (mode === "custom") {
      payload.permissions = collectCheckedPermissions(customBox);
    }

    try {
      await apiRequest("/api/admin/users", { method: "POST", json: payload });
      closeModal("adminModalDialog");
      toast(`已创建账号 ${payload.username}`);
      await onSuccess();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    }
  };

  openModal("adminModalDialog");
}

function openEditUserPermissionsModal(user, onSuccess) {
  const eyebrow = $("#adminModalEyebrow");
  const title = $("#adminModalTitle");
  const body = $("#adminModalBody");
  eyebrow.textContent = `账号 @${user.username}`;
  title.textContent = `配置细粒度权限：${user.display_name}`;

  const currentSet = new Set(user.granted_permissions || user.permissions || []);

  body.innerHTML = `
    <form id="admEditPermsForm" class="form-stack">
      <div class="summary-strip" style="margin:0">
        <div class="row-actions">
          <span class="small-text">快捷载入：</span>
          <button type="button" class="secondary btn-xs" id="admPresetMinimalBtn">恢复极简出入库（4项）</button>
          <button type="button" class="secondary btn-xs" id="admPresetAllBtn">全选所有权限</button>
        </div>
        ${
          adminState.templates.length
            ? `<div class="row-actions">
                 <select id="admQuickTemplateSelect" style="min-height:30px;font-size:12.5px">
                   <option value="">选择自定义模板套用…</option>
                   ${adminState.templates.map((t) => `<option value="${t.id}" ${user.template_id === t.id ? "selected" : ""}>${esc(t.name)}</option>`).join("")}
                 </select>
               </div>`
            : ""
        }
      </div>

      <div id="admEditMatrixWrap">
        ${buildPermissionMatrixHtml(currentSet)}
      </div>

      <p id="admEditPermsErr" class="notice danger" hidden></p>
      <div class="dialog-footer" style="padding:12px 0 0">
        <button type="button" class="secondary" data-close-modal="adminModalDialog">取消</button>
        <button type="submit" class="primary">保存权限配置</button>
      </div>
    </form>
  `;

  const matrixWrap = $("#admEditMatrixWrap", body);
  bindMatrixGroupToggles(matrixWrap);

  const setCheckboxes = (codesSet) => {
    matrixWrap.querySelectorAll('input[name="perm_code"]').forEach((cb) => {
      cb.checked = codesSet.has(cb.value);
    });
  };

  $("#admPresetMinimalBtn", body).onclick = () => {
    setCheckboxes(new Set(adminState.defaultPerms));
    const tplSel = $("#admQuickTemplateSelect", body);
    if (tplSel) tplSel.value = "";
  };

  $("#admPresetAllBtn", body).onclick = () => {
    matrixWrap.querySelectorAll('input[name="perm_code"]').forEach((cb) => {
      cb.checked = true;
    });
  };

  const tplSel = $("#admQuickTemplateSelect", body);
  if (tplSel) {
    tplSel.onchange = () => {
      const tpl = adminState.templates.find((t) => t.id === Number(tplSel.value));
      if (tpl) setCheckboxes(new Set(tpl.permissions || []));
    };
  }

  $("#admEditPermsForm", body).onsubmit = async (ev) => {
    ev.preventDefault();
    const errEl = $("#admEditPermsErr", body);
    errEl.hidden = true;
    const permissions = collectCheckedPermissions(matrixWrap);
    const chosenTplId = tplSel?.value ? Number(tplSel.value) : null;
    try {
      await apiRequest(`/api/admin/users/${user.id}/permissions`, {
        method: "PUT",
        json: { permissions, template_id: chosenTplId },
      });
      closeModal("adminModalDialog");
      toast(`已更新 ${user.display_name} 的权限配置`);
      await onSuccess();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    }
  };

  openModal("adminModalDialog");
}

function openResetPasswordModal(user) {
  const eyebrow = $("#adminModalEyebrow");
  const title = $("#adminModalTitle");
  const body = $("#adminModalBody");
  eyebrow.textContent = `账号 @${user.username}`;
  title.textContent = `重置登录密码：${user.display_name}`;

  body.innerHTML = `
    <form id="admResetPwdForm" class="form-stack">
      <p class="muted small-text" style="margin:0">重置密码将立即使该账号在其他设备上的登录会话失效。</p>
      <label class="field-block">
        <span>新初始密码（至少 8 位）</span>
        <input type="password" name="new_password" minlength="8" maxlength="128" required autofocus>
      </label>
      <label class="inline-check">
        <input type="checkbox" name="must_change_password" checked>
        要求该用户下次登录时立即修改密码
      </label>
      <p id="admResetErr" class="notice danger" hidden></p>
      <div class="dialog-footer" style="padding:12px 0 0">
        <button type="button" class="secondary" data-close-modal="adminModalDialog">取消</button>
        <button type="submit" class="primary">确认重置密码</button>
      </div>
    </form>
  `;

  $("#admResetPwdForm", body).onsubmit = async (ev) => {
    ev.preventDefault();
    const errEl = $("#admResetErr", body);
    errEl.hidden = true;
    const fd = new FormData(ev.currentTarget);
    try {
      await apiRequest(`/api/admin/users/${user.id}/reset-password`, {
        method: "POST",
        json: {
          new_password: String(fd.get("new_password") || ""),
          must_change_password: Boolean(fd.get("must_change_password")),
        },
      });
      closeModal("adminModalDialog");
      toast(`已重置 ${user.display_name} 的密码`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    }
  };

  openModal("adminModalDialog");
}

// 2. 自定义权限模板管理（无内置预设，支持新建/编辑/同步/删除）
function renderTemplatesPanel(container) {
  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>自定义权限模板管理</h2>
          <p class="muted small-text" style="margin:2px 0 0">可将常用的细粒度权限组合保存为预设模板（如授课教师、采购员、库管员等），方便新建账号或一键批量授权。</p>
        </div>
        <button type="button" id="admNewTplBtn" class="primary">
          <i data-lucide="plus" class="icon-sm" aria-hidden="true"></i>
          <span>新建权限模板</span>
        </button>
      </div>

      ${
        adminState.templates.length === 0
          ? `<div class="empty-state" style="border:1px dashed var(--line-strong);border-radius:10px">
               <strong>当前尚未添加任何自定义权限模板</strong>
               <p class="muted small-text" style="margin:6px 0 14px">点击右上角「新建权限模板」即可自由组合 22 项细粒度权限并保存复用。</p>
             </div>`
          : tableHtml(
              ["模板名称", "描述说明", "包含权限数", "关联账号数", "更新时间", "操作"],
              adminState.templates.map((t) => [
                `<strong>${esc(t.name)}</strong>`,
                esc(t.description || "—"),
                `<span class="badge primary">${t.permissions.length} 项权限</span>`,
                `${t.user_count} 个账号`,
                fmtDate(t.updated_at),
                `<div class="row-actions">
                   <button type="button" class="btn-xs secondary" data-edit-tpl="${t.id}">编辑 / 同步</button>
                   <button type="button" class="btn-xs danger-btn" data-del-tpl="${t.id}">删除</button>
                 </div>`,
              ])
            )
      }
    </div>
  `;

  $("#admNewTplBtn", container).onclick = () => openTemplateEditorModal(null);

  container.onclick = async (ev) => {
    const editBtn = ev.target.closest("[data-edit-tpl]");
    if (editBtn) {
      const tpl = adminState.templates.find((t) => t.id === Number(editBtn.dataset.editTpl));
      if (tpl) openTemplateEditorModal(tpl);
      return;
    }
    const delBtn = ev.target.closest("[data-del-tpl]");
    if (delBtn) {
      const tpl = adminState.templates.find((t) => t.id === Number(delBtn.dataset.delTpl));
      if (!tpl) return;
      if (!globalThis.confirm(`确定删除权限模板「${tpl.name}」吗？（已绑定该模板的用户个人权限将保留不变）`)) {
        return;
      }
      try {
        await apiRequest(`/api/admin/permission-templates/${tpl.id}`, { method: "DELETE" });
        toast("权限模板已删除");
        await refreshAdminUsersView();
      } catch (err) {
        showGlobalError(err.message);
      }
    }
  };
}

function openTemplateEditorModal(existingTpl = null) {
  const eyebrow = $("#adminModalEyebrow");
  const title = $("#adminModalTitle");
  const body = $("#adminModalBody");
  eyebrow.textContent = "自定义权限模板";
  title.textContent = existingTpl ? `编辑模板：${existingTpl.name}` : "新建自定义权限模板";

  const selected = new Set(existingTpl ? existingTpl.permissions : adminState.defaultPerms);

  body.innerHTML = `
    <form id="admTplForm" class="form-stack">
      <div class="form-grid">
        <label class="field-block">
          <span>模板名称（必填）</span>
          <input name="name" maxlength="64" value="${esc(existingTpl?.name || "")}" placeholder="例如：实验课任课教师" required autofocus>
        </label>
        <label class="field-block">
          <span>用途说明（选填）</span>
          <input name="description" maxlength="300" value="${esc(existingTpl?.description || "")}" placeholder="简要描述适用人员范围">
        </label>
      </div>

      ${
        existingTpl
          ? `<label class="inline-check">
               <input type="checkbox" name="sync_users" checked>
               保存后同步更新当前已绑定此模板的 ${existingTpl.user_count} 个普通账号权限
             </label>`
          : ""
      }

      <div id="admTplMatrix">
        ${buildPermissionMatrixHtml(selected)}
      </div>

      <p id="admTplErr" class="notice danger" hidden></p>
      <div class="dialog-footer" style="padding:12px 0 0">
        <button type="button" class="secondary" data-close-modal="adminModalDialog">取消</button>
        <button type="submit" class="primary">${existingTpl ? "保存模板修改" : "创建模板"}</button>
      </div>
    </form>
  `;

  const matrix = $("#admTplMatrix", body);
  bindMatrixGroupToggles(matrix);

  $("#admTplForm", body).onsubmit = async (ev) => {
    ev.preventDefault();
    const errEl = $("#admTplErr", body);
    errEl.hidden = true;
    const fd = new FormData(ev.currentTarget);
    const payload = {
      name: String(fd.get("name") || "").trim(),
      description: String(fd.get("description") || "").trim(),
      permissions: collectCheckedPermissions(matrix),
    };
    if (existingTpl) {
      payload.sync_users = Boolean(fd.get("sync_users"));
    }

    try {
      if (existingTpl) {
        const res = await apiRequest(`/api/admin/permission-templates/${existingTpl.id}`, {
          method: "PUT",
          json: payload,
        });
        toast(
          payload.sync_users
            ? `模板已更新，并同步了 ${res.synced_user_count} 个关联账号`
            : "模板已更新"
        );
      } else {
        await apiRequest("/api/admin/permission-templates", {
          method: "POST",
          json: payload,
        });
        toast(`已创建权限模板「${payload.name}」`);
      }
      closeModal("adminModalDialog");
      await refreshAdminUsersView();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    }
  };

  openModal("adminModalDialog");
}

// 3. 安全审计日志
async function renderAuditPanel(container) {
  const res = await apiRequest("/api/admin/audit-logs?limit=120");
  const rows = res.rows || [];
  container.innerHTML = `
    <div class="surface">
      <div class="surface-header"><h2>账号与权限安全审计日志</h2></div>
      ${tableHtml(
        ["时间", "事件类型", "操作管理员", "目标账号", "来源 IP", "变更摘要"],
        rows.map((r) => [
          fmtDate(r.created_at),
          `<span class="badge ${r.action === "login_failed" ? "danger" : ""}">${esc(r.action)}</span>`,
          esc(r.actor_display_name || r.actor_username || "系统/CLI"),
          esc(r.target_display_name || r.target_username || "—"),
          `<code>${esc(r.ip_address || "—")}</code>`,
          `<span class="small-text muted">${esc(JSON.stringify(r.detail || {}))}</span>`,
        ]),
        "暂无安全审计记录"
      )}
    </div>
  `;
}
