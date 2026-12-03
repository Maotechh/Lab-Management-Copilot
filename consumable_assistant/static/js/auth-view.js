/* Authentication views (initial setup, login, forced password change) and personal settings dialog. */

import { apiRequest } from "./api.js";
import { can, emit, setAuthState, store } from "./state.js";
import {
  $,
  closeModal,
  esc,
  getDeviceId,
  newRequestId,
  openModal,
  refreshIcons,
  toast,
} from "./utils.js";

export function renderAuthScreen({ needsSetup = false, message = "" } = {}) {
  const card = $("#authCardBody");
  if (!card) return;

  if (needsSetup) {
    card.innerHTML = `
      <span class="eyebrow">系统首次启动引导</span>
      <h1>创建首个超级管理员</h1>
      <p class="muted">当前系统尚无任何账号。请先创建超级管理员账号，后续所有普通成员账号均由管理员在后台分配。</p>
      ${message ? `<p class="notice warn">${esc(message)}</p>` : ""}
      <form id="setupAdminForm" class="form-stack">
        <label class="field-block">
          <span>管理员登录账号（字母/数字/下划线）</span>
          <input name="username" autocomplete="username" placeholder="例如：admin" minlength="2" maxlength="64" required>
        </label>
        <label class="field-block">
          <span>显示姓名（计入业务操作人记录）</span>
          <input name="display_name" autocomplete="name" placeholder="例如：王老师" maxlength="64" required>
        </label>
        <label class="field-block">
          <span>设置登录密码（至少 8 位）</span>
          <input type="password" name="password" autocomplete="new-password" minlength="8" maxlength="128" required>
        </label>
        <label class="field-block">
          <span>再次确认密码</span>
          <input type="password" name="confirm_password" autocomplete="new-password" minlength="8" maxlength="128" required>
        </label>
        <p id="authFormError" class="notice danger" role="alert" hidden></p>
        <button type="submit" class="primary full-width-btn" style="min-height:40px">创建管理员并进入系统</button>
      </form>
    `;

    const form = $("#setupAdminForm", card);
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const errEl = $("#authFormError", card);
      errEl.hidden = true;
      const fd = new FormData(form);
      const username = String(fd.get("username") || "").trim();
      const display_name = String(fd.get("display_name") || "").trim();
      const password = String(fd.get("password") || "");
      const confirm = String(fd.get("confirm_password") || "");
      if (password !== confirm) {
        errEl.textContent = "两次输入的密码不一致";
        errEl.hidden = false;
        return;
      }
      const btn = form.querySelector('button[type="submit"]');
      btn.disabled = true;
      try {
        await apiRequest("/api/auth/setup", {
          method: "POST",
          json: { username, display_name, password },
          skipAuthRedirect: true,
        });
        toast("超级管理员创建成功");
        emit("auth:logged-in");
      } catch (err) {
        errEl.textContent = err.message || "初始化失败";
        errEl.hidden = false;
      } finally {
        btn.disabled = false;
      }
    });
  } else {
    card.innerHTML = `
      <span class="eyebrow">校内认证访问</span>
      <h1>登录耗材管理系统</h1>
      <p class="muted">请使用管理员分配的账号密码登录。未开放外部自助注册。</p>
      ${message ? `<p class="notice warn">${esc(message)}</p>` : ""}
      <form id="loginForm" class="form-stack">
        <label class="field-block">
          <span>登录账号</span>
          <input name="username" autocomplete="username" placeholder="请输入账号名 / 工号" required autofocus>
        </label>
        <label class="field-block">
          <span>登录密码</span>
          <input type="password" name="password" autocomplete="current-password" placeholder="请输入密码" required>
        </label>
        <p id="authFormError" class="notice danger" role="alert" hidden></p>
        <button type="submit" class="primary full-width-btn" style="min-height:40px">登录系统</button>
      </form>
    `;

    const form = $("#loginForm", card);
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const errEl = $("#authFormError", card);
      errEl.hidden = true;
      const fd = new FormData(form);
      const username = String(fd.get("username") || "").trim();
      const password = String(fd.get("password") || "");
      const btn = form.querySelector('button[type="submit"]');
      btn.disabled = true;
      try {
        await apiRequest("/api/auth/login", {
          method: "POST",
          json: { username, password },
          skipAuthRedirect: true,
        });
        emit("auth:logged-in");
      } catch (err) {
        errEl.textContent = err.message || "登录失败";
        errEl.hidden = false;
      } finally {
        btn.disabled = false;
      }
    });
  }

  refreshIcons();
}

export function bindForcePasswordModal(onLogout) {
  const form = $("#forcePasswordForm");
  const logoutBtn = $("#forcePasswordLogoutBtn");
  if (!form) return;

  logoutBtn.onclick = () => {
    closeModal("forcePasswordDialog");
    onLogout();
  };

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const errEl = $("#forcePasswordError");
    errEl.hidden = true;
    const fd = new FormData(form);
    const current_password = String(fd.get("current_password") || "");
    const new_password = String(fd.get("new_password") || "");
    const confirm_password = String(fd.get("confirm_password") || "");
    if (new_password !== confirm_password) {
      errEl.textContent = "两次输入的新密码不一致";
      errEl.hidden = false;
      return;
    }
    const submitBtn = form.querySelector('button[type="submit"]');
    submitBtn.disabled = true;
    try {
      const res = await apiRequest("/api/auth/password", {
        method: "POST",
        json: { current_password, new_password },
      });
      setAuthState({
        authenticated: true,
        needs_setup: false,
        user: res.user,
      });
      form.reset();
      closeModal("forcePasswordDialog");
      toast("新密码已保存");
      emit("user:updated");
    } catch (err) {
      errEl.textContent = err.message || "密码修改失败";
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  };
}

function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replaceAll("-", "+").replaceAll("_", "/");
  const raw = atob(base64);
  return Uint8Array.from([...raw].map((ch) => ch.charCodeAt(0)));
}

export async function openAccountSettingsDialog(onLogout) {
  const body = $("#accountSettingsBody");
  if (!body || !store.user) return;
  const currentTheme = localStorage.getItem("lab-theme") || "system";
  const permsCount = store.user.permissions?.length || 0;

  body.innerHTML = `
    <div class="form-stack">
      <div class="summary-strip">
        <div>
          <strong>${esc(store.user.display_name)}</strong>
          <span class="muted">（@${esc(store.user.username)}）</span>
        </div>
        <span class="badge ${store.user.is_admin ? "primary" : ""}">
          ${store.user.is_admin ? "超级管理员" : store.user.template_name ? `模板：${esc(store.user.template_name)}` : `已授权 ${permsCount} 项权限`}
        </span>
      </div>

      <section>
        <h3 style="margin:0 0 8px;font-size:14.5px">界面外观</h3>
        <label class="field-block">
          <span>主题模式</span>
          <select id="settingsThemeSelect">
            <option value="system" ${currentTheme === "system" ? "selected" : ""}>跟随系统自动切换</option>
            <option value="light" ${currentTheme === "light" ? "selected" : ""}>浅色模式</option>
            <option value="dark" ${currentTheme === "dark" ? "selected" : ""}>深色模式</option>
          </select>
        </label>
      </section>

      <section style="border-top:1px solid var(--line);padding-top:14px">
        <h3 style="margin:0 0 8px;font-size:14.5px">修改登录密码</h3>
        <form id="selfPasswordForm" class="form-stack">
          <div class="form-grid" style="margin-bottom:0">
            <label class="field-block">
              <span>当前密码</span>
              <input type="password" name="current_password" autocomplete="current-password" required>
            </label>
            <label class="field-block">
              <span>新密码（至少 8 位）</span>
              <input type="password" name="new_password" minlength="8" maxlength="128" autocomplete="new-password" required>
            </label>
          </div>
          <p id="selfPwdMsg" class="notice" hidden></p>
          <div><button type="submit" class="secondary">更新密码</button></div>
        </form>
      </section>

      <section style="border-top:1px solid var(--line);padding-top:14px">
        <h3 style="margin:0 0 6px;font-size:14.5px">低库存后台推送通知</h3>
        <p class="muted small-text" style="margin:0 0 8px">开启后本设备可接收通用低库存提醒（需可信 HTTPS 与浏览器授权）。设备编号：<code>${esc(getDeviceId().slice(0, 12))}</code></p>
        <div class="row-actions">
          <button type="button" id="subscribePushBtn" class="secondary">订阅本设备通知</button>
          ${can("admin:system") ? '<button type="button" id="testPushBtn" class="quiet">发送测试推送</button>' : ""}
        </div>
        <p id="pushStatusMsg" class="small-text muted" style="margin:6px 0 0"></p>
      </section>

      ${
        can("admin:system")
          ? `<section style="border-top:1px solid var(--line);padding-top:14px">
              <h3 style="margin:0 0 6px;font-size:14.5px">AI 模型网关状态（系统运维）</h3>
              <div class="row-actions">
                <button type="button" id="checkAiGatewayBtn" class="secondary">检测学校模型连接</button>
                <span id="aiGatewayBadge" class="badge">点击检测</span>
              </div>
            </section>`
          : ""
      }

      <div style="border-top:1px solid var(--line);padding-top:14px;display:flex;justify-content:space-between;align-items:center">
        <span class="muted small-text">退出后将销毁当前浏览器的登录会话</span>
        <button type="button" id="settingsLogoutBtn" class="danger-btn">退出登录</button>
      </div>
    </div>
  `;

  $("#settingsThemeSelect", body).onchange = (ev) => {
    globalThis.applyLabTheme?.(ev.target.value);
  };

  $("#settingsLogoutBtn", body).onclick = () => {
    closeModal("accountSettingsDialog");
    onLogout();
  };

  $("#selfPasswordForm", body).onsubmit = async (ev) => {
    ev.preventDefault();
    const form = ev.currentTarget;
    const msgEl = $("#selfPwdMsg", body);
    msgEl.hidden = true;
    const fd = new FormData(form);
    const btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      await apiRequest("/api/auth/password", {
        method: "POST",
        json: {
          current_password: String(fd.get("current_password") || ""),
          new_password: String(fd.get("new_password") || ""),
        },
      });
      form.reset();
      msgEl.className = "notice ok";
      msgEl.textContent = "密码已更新，其他设备上的旧会话已自动下线。";
      msgEl.hidden = false;
    } catch (err) {
      msgEl.className = "notice danger";
      msgEl.textContent = err.message || "更新失败";
      msgEl.hidden = false;
    } finally {
      btn.disabled = false;
    }
  };

  $("#subscribePushBtn", body).onclick = async () => {
    const statusEl = $("#pushStatusMsg", body);
    try {
      if (!("serviceWorker" in navigator) || !("PushManager" in globalThis)) {
        throw new Error("当前浏览器不支持 Web Push 后台通知");
      }
      const cfg = await apiRequest("/api/notifications/config");
      if (!cfg.configured || !cfg.public_key) {
        throw new Error("服务器尚未配置 VAPID 推送密钥或 HTTPS 域名");
      }
      const perm = await Notification.requestPermission();
      if (perm !== "granted") throw new Error("未授予浏览器通知权限");
      const reg = await navigator.serviceWorker.register("/sw.js");
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(cfg.public_key),
      });
      await apiRequest("/api/notifications/subscribe", {
        method: "POST",
        json: sub.toJSON(),
        requestId: newRequestId(),
      });
      statusEl.textContent = "已成功订阅本设备后台低库存提醒。";
    } catch (err) {
      statusEl.textContent = err.message || "订阅失败";
    }
  };

  const testPushBtn = $("#testPushBtn", body);
  if (testPushBtn) {
    testPushBtn.onclick = async () => {
      try {
        await apiRequest("/api/notifications/test", { method: "POST" });
        toast("测试推送已加入发送队列");
      } catch (err) {
        toast(err.message || "测试推送失败");
      }
    };
  }

  const checkAiBtn = $("#checkAiGatewayBtn", body);
  if (checkAiBtn) {
    checkAiBtn.onclick = async () => {
      const badge = $("#aiGatewayBadge", body);
      checkAiBtn.disabled = true;
      badge.textContent = "正在探测…";
      try {
        const res = await apiRequest("/api/ai/check", { method: "POST" });
        badge.className = `badge ${res.status === "available" ? "ok" : "danger"}`;
        badge.textContent = res.status === "available" ? "连接正常" : res.detail || "不可用";
      } catch (err) {
        badge.className = "badge danger";
        badge.textContent = err.message || "探测失败";
      } finally {
        checkAiBtn.disabled = false;
      }
    };
  }

  openModal("accountSettingsDialog");
}
