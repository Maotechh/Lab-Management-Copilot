/* Module 2: Personal AI Assistant Workspace (Streaming SSE, Multimodal Attachments, PCM Voice, Plan Sidebar). */

import { apiRequest } from "./api.js";
import { can, emit, store } from "./state.js";
import {
  $,
  esc,
  fmtDate,
  fmtDelta,
  fmtQty,
  newRequestId,
  refreshIcons,
  renderPlanPreviewHtml,
  showGlobalError,
  tableHtml,
  toast,
  toShanghaiIso,
} from "./utils.js";

const chatState = {
  mounted: false,
  scope: "mine",
  conversations: [],
  nextCursor: null,
  activeConversationId: null,
  messages: [],
  olderCursor: null,
  tasks: [],
  runs: [],
  activities: [],
  activePlan: null,
  selectedFiles: [],
  sending: false,
  eventSource: null,
  voicePhase: "idle",
  voiceCapture: null,
  voiceAbort: null,
  voiceTimer: null,
};

export function mountChatView() {
  if (chatState.mounted) return;
  const root = $("#view-chat");
  if (!root) return;

  root.innerHTML = `
    <div id="chatWorkspaceGrid" class="chat-workspace">
      <div class="chat-main-col">
        <div id="chatScrollArea" class="chat-scroll-area">
          <div style="max-width:820px;margin:0 auto 10px;text-align:center">
            <button type="button" id="chatLoadOlderBtn" class="quiet btn-xs" hidden>查看更早的消息</button>
          </div>
          <div id="chatTranscript" class="chat-transcript" aria-live="polite"></div>
          <div id="chatRunIndicator" style="max-width:820px;margin:10px auto 0"></div>
        </div>

        <div class="chat-composer-wrap">
          <div id="chatPendingPlanBanner" style="max-width:820px;margin:0 auto 8px" hidden></div>
          <div id="chatComposerBox" class="chat-composer-box">
            <div id="chatAttachmentStrip" class="attachment-strip" hidden></div>
            <textarea id="chatInput" rows="2" placeholder="输入问题或要办理的操作（如：查一下 307 房间 100mL 烧杯有多少？或上传实验清单核对）"></textarea>
            <div class="chat-composer-toolbar">
              <div class="row-actions">
                <label class="secondary btn-xs" for="chatFileInput" style="cursor:pointer" title="添加 Excel/CSV 表格或清单照片">
                  <i data-lucide="paperclip" class="icon-xs" aria-hidden="true"></i>
                  <span>附件</span>
                </label>
                <input id="chatFileInput" type="file" multiple accept=".xlsx,.xls,.csv,.jpg,.jpeg,.png,.webp,.heic,.heif" hidden>
                <button type="button" id="chatVoiceBtn" class="secondary btn-xs" title="语音输入">
                  <i data-lucide="mic" class="icon-xs" aria-hidden="true"></i>
                  <span id="chatVoiceLabel">语音</span>
                </button>
                <button type="button" id="chatVoiceStopBtn" class="warn-outline btn-xs" hidden>停止并转文字</button>
                <button type="button" id="chatVoiceCancelBtn" class="quiet btn-xs" hidden>取消录音</button>
                <span id="chatVoiceStatus" class="small-text muted"></span>
              </div>
              <div class="row-actions">
                <button type="button" id="chatStopRunBtn" class="danger-btn btn-xs" hidden>
                  <i data-lucide="square" class="icon-xs" aria-hidden="true"></i>
                  <span>停止运行</span>
                </button>
                <button type="button" id="chatSendBtn" class="primary btn-xs" style="min-height:32px;padding:0 14px">
                  <i data-lucide="send" class="icon-xs" aria-hidden="true"></i>
                  <span>发送</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <aside id="chatPlanAside" class="chat-plan-aside" hidden aria-label="变更预览确认面板">
        <header class="dialog-header" style="padding:14px 16px">
          <div>
            <span class="eyebrow">待确认变更计划</span>
            <h3 style="margin:2px 0 0;font-size:15.5px" id="chatPlanTitle">请核对本次变更</h3>
          </div>
          <button type="button" id="chatClosePlanAsideBtn" class="icon-only quiet" aria-label="收起面板">
            <i data-lucide="x" class="icon-sm" aria-hidden="true"></i>
          </button>
        </header>
        <div id="chatPlanBody" class="chat-plan-body"></div>
        <footer class="chat-plan-footer">
          <button type="button" id="chatCancelPlanBtn" class="secondary">取消计划</button>
          <button type="button" id="chatConfirmPlanBtn" class="primary">确认执行</button>
        </footer>
      </aside>
    </div>
  `;

  bindSidebarControls();
  bindComposerAndTranscript(root);
  chatState.mounted = true;
}

function bindSidebarControls() {
  const newBtn = $("#newChatBtn");
  if (newBtn) {
    newBtn.onclick = () => void createNewConversation();
  }
  const moreBtn = $("#moreChatsBtn");
  if (moreBtn) {
    moreBtn.onclick = () => void loadConversationList(true);
  }
  const searchInput = $("#chatSearchInput");
  if (searchInput) {
    searchInput.oninput = () => renderSidebarThreadList();
  }
  const scopeBar = $("#chatScopeBar");
  if (scopeBar) {
    scopeBar.onclick = (ev) => {
      const btn = ev.target.closest("[data-chat-scope]");
      if (!btn) return;
      chatState.scope = btn.dataset.chatScope;
      scopeBar.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
      $("#chatListHeading").textContent = chatState.scope === "all" ? "全局对话巡检" : "我的对话";
      void loadConversationList(false);
    };
  }
  const listEl = $("#chatThreadList");
  if (listEl) {
    listEl.onclick = (ev) => {
      const btn = ev.target.closest("[data-thread-id]");
      if (!btn) return;
      void selectConversation(btn.dataset.threadId);
    };
  }
}

function bindComposerAndTranscript(root) {
  const input = $("#chatInput", root);
  const fileInput = $("#chatFileInput", root);
  const sendBtn = $("#chatSendBtn", root);
  const box = $("#chatComposerBox", root);

  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
      if (matchMedia("(min-width: 960px)").matches) {
        ev.preventDefault();
        void sendMessage();
      }
    }
  });

  fileInput.addEventListener("change", () => {
    addFiles([...fileInput.files]);
    fileInput.value = "";
  });

  box.addEventListener("dragover", (ev) => {
    if ([...(ev.dataTransfer?.types || [])].includes("Files")) ev.preventDefault();
  });
  box.addEventListener("drop", (ev) => {
    ev.preventDefault();
    if (ev.dataTransfer?.files?.length) addFiles([...ev.dataTransfer.files]);
  });

  sendBtn.onclick = () => void sendMessage();

  $("#chatLoadOlderBtn", root).onclick = () => void loadOlderMessages();
  $("#chatStopRunBtn", root).onclick = () => void cancelActiveRun();
  $("#chatClosePlanAsideBtn", root).onclick = () => togglePlanAside(false);
  $("#chatCancelPlanBtn", root).onclick = () => void cancelActivePlan();
  $("#chatConfirmPlanBtn", root).onclick = () => void confirmActivePlan();

  $("#chatVoiceBtn", root).onclick = () => void startVoiceRecording();
  $("#chatVoiceStopBtn", root).onclick = () => void stopAndTranscribeVoice();
  $("#chatVoiceCancelBtn", root).onclick = () => void cancelVoiceRecording();

  $("#chatTranscript", root).addEventListener("click", async (ev) => {
    const promptBtn = ev.target.closest("[data-quick-prompt]");
    if (promptBtn) {
      input.value = promptBtn.dataset.quickPrompt;
      input.focus();
      return;
    }
    const retryBtn = ev.target.closest("[data-retry-run]");
    if (retryBtn) {
      retryBtn.disabled = true;
      try {
        await apiRequest(`/api/chat/runs/${retryBtn.dataset.retryRun}/retry`, { method: "POST" });
        await refreshActiveConversation();
      } catch (err) {
        showGlobalError(err.message);
      } finally {
        retryBtn.disabled = false;
      }
      return;
    }
    const openPlanBtn = ev.target.closest("[data-open-plan]");
    if (openPlanBtn) {
      togglePlanAside(true);
    }
  });

  // Inline checklist form submission inside chat messages
  $("#chatTranscript", root).addEventListener("submit", async (ev) => {
    const form = ev.target.closest(".chat-inline-checklist-form");
    if (!form) return;
    ev.preventDefault();
    await submitInlineChecklistForm(form);
  });
}

export async function refreshChatView() {
  if (!can("ai:chat")) return;
  mountChatView();
  const scopeBar = $("#chatScopeBar");
  if (scopeBar) scopeBar.hidden = !can("admin:users");

  await loadConversationList(false);
  if (!chatState.activeConversationId) {
    if (chatState.conversations.length > 0) {
      await selectConversation(chatState.conversations[0].id);
    } else {
      await createNewConversation();
    }
  } else {
    await refreshActiveConversation();
  }
}

export function teardownChatStream() {
  if (chatState.eventSource) {
    chatState.eventSource.close();
    chatState.eventSource = null;
  }
}

async function loadConversationList(append = false) {
  const params = new URLSearchParams({ scope: chatState.scope, limit: "40" });
  if (append && chatState.nextCursor) params.set("before", String(chatState.nextCursor));
  const data = await apiRequest(`/api/chat/conversations?${params.toString()}`);
  const incoming = data.conversations || [];
  chatState.conversations = append ? [...chatState.conversations, ...incoming] : incoming;
  chatState.nextCursor = data.next_before;
  const moreBtn = $("#moreChatsBtn");
  if (moreBtn) moreBtn.hidden = !chatState.nextCursor;
  renderSidebarThreadList();
}

function renderSidebarThreadList() {
  const listEl = $("#chatThreadList");
  if (!listEl) return;
  const q = ($("#chatSearchInput")?.value || "").trim().toLowerCase();
  const filtered = chatState.conversations.filter((c) =>
    (c.title || "新对话").toLowerCase().includes(q)
  );
  if (!filtered.length) {
    listEl.innerHTML = `<p class="muted small-text" style="padding:8px">暂无对话记录</p>`;
    return;
  }
  listEl.innerHTML = filtered
    .map(
      (c) => `
      <button type="button" class="chat-thread-btn ${c.id === chatState.activeConversationId ? "active" : ""}" data-thread-id="${esc(c.id)}">
        <strong>${esc((c.title || "新的对话").slice(0, 42))}</strong>
        <small>${c.owner_name ? esc(c.owner_name) + " · " : ""}${fmtDate(c.updated_at)}</small>
      </button>`
    )
    .join("");
}

export async function createNewConversation() {
  try {
    const res = await apiRequest("/api/chat/conversations", { method: "POST" });
    await loadConversationList(false);
    await selectConversation(res.conversation_id);
    $("#chatInput")?.focus();
  } catch (err) {
    showGlobalError(err.message || "新建对话失败");
  }
}

async function selectConversation(conversationId) {
  if (!conversationId) return;
  teardownChatStream();
  chatState.activeConversationId = conversationId;
  chatState.olderCursor = null;
  renderSidebarThreadList();
  await refreshActiveConversation();
  connectConversationEvents(conversationId);
}

function connectConversationEvents(conversationId) {
  teardownChatStream();
  const es = new EventSource(`/api/chat/conversations/${encodeURIComponent(conversationId)}/events`);
  const refreshDebounced = () => {
    clearTimeout(connectConversationEvents.timer);
    connectConversationEvents.timer = setTimeout(() => {
      if (chatState.activeConversationId === conversationId && store.activeModule === "chat") {
        void refreshActiveConversation();
      }
    }, 180);
  };
  for (const kind of ["message", "run", "task", "tool"]) {
    es.addEventListener(kind, refreshDebounced);
  }
  chatState.eventSource = es;
}

async function refreshActiveConversation() {
  const cid = chatState.activeConversationId;
  if (!cid) return;
  const view = await apiRequest(`/api/chat/conversations/${encodeURIComponent(cid)}?limit=80`);
  chatState.messages = view.messages || [];
  chatState.olderCursor = view.next_before;
  chatState.tasks = view.tasks || [];
  chatState.runs = view.runs || [];
  chatState.activities = view.activities || [];

  const olderBtn = $("#chatLoadOlderBtn");
  if (olderBtn) olderBtn.hidden = !chatState.olderCursor;

  renderTranscript();
  renderRunStatus();
  syncActivePlanPanel();
}

async function loadOlderMessages() {
  const cid = chatState.activeConversationId;
  if (!cid || !chatState.olderCursor) return;
  const view = await apiRequest(
    `/api/chat/conversations/${encodeURIComponent(cid)}?limit=60&before=${chatState.olderCursor}`
  );
  chatState.messages = [...(view.messages || []), ...chatState.messages];
  chatState.olderCursor = view.next_before;
  $("#chatLoadOlderBtn").hidden = !chatState.olderCursor;
  renderTranscript(false);
}

function renderTranscript(scrollToEnd = true) {
  const container = $("#chatTranscript");
  const scrollArea = $("#chatScrollArea");
  if (!container) return;

  if (!chatState.messages.length) {
    const prompts = [
      "查询 100mL 烧杯在哪些房间和柜位，可用数量多少？",
      "307 房间的无水乙醇刚入库了 4 瓶，帮我生成入库预览。",
      "307 房间 A1 柜的 100mL 烧杯实验消耗了 2 个，帮我登记。",
    ];
    container.innerHTML = `
      <div class="chat-welcome-card surface">
        <span class="eyebrow">AI 耗材管理助手</span>
        <h2>您好，${esc(store.user?.display_name || "老师")}！有什么可以帮您？</h2>
        <p class="muted">支持自然语言查库存、登记出入库、上传实验清单照片或 Excel 核对。所有业务修改均会先生成预览供您核对确认。</p>
        <div class="quick-prompt-grid">
          ${prompts
            .map(
              (p) =>
                `<button type="button" class="secondary btn-xs" data-quick-prompt="${esc(p)}">${esc(p.slice(0, 22))}…</button>`
            )
            .join("")}
        </div>
      </div>
    `;
    return;
  }

  const runByMsgId = new Map(chatState.runs.map((r) => [Number(r.message_id), r]));

  container.innerHTML = chatState.messages
    .map((msg) => {
      const isUser = msg.role === "user";
      const res = msg.result || {};
      const text = msg.content || res.reply || "";
      const renderedBody = isUser
        ? `<div style="white-space:pre-wrap">${esc(text)}</div>`
        : `<div class="dsh-md-markdown">${globalThis.LabMarkdown ? globalThis.LabMarkdown.render(text) : esc(text)}</div>`;

      const toolsHtml = (res.tool_results || []).map(renderChatToolOutput).join("");
      const failedRun =
        !isUser && ["failed", "cancelled"].includes(res.status) && res.run_id
          ? `<div style="margin-top:8px"><button type="button" class="secondary btn-xs" data-retry-run="${esc(res.run_id)}"><i data-lucide="rotate-cw" class="icon-xs"></i> 重新发送</button></div>`
          : "";
      const planChip =
        !isUser && res.status === "pending_confirmation"
          ? `<div class="notice warn" style="display:flex;justify-content:space-between;align-items:center;margin-top:10px">
               <span>已生成待确认业务预览，请核对右侧面板后点击确认执行。</span>
               <button type="button" class="primary btn-xs" data-open-plan="1">查看预览</button>
             </div>`
          : "";

      // Check if a user message's run failed without producing an assistant message
      const linkedRun = isUser ? runByMsgId.get(Number(msg.id)) : null;
      const orphanRetry =
        linkedRun && ["failed", "cancelled"].includes(linkedRun.status) && !linkedRun.result
          ? `<div style="margin-top:6px"><button type="button" class="secondary btn-xs" data-retry-run="${esc(linkedRun.run_id)}">重试此消息</button></div>`
          : "";

      return `
        <article class="chat-bubble ${isUser ? "user" : "assistant"}">
          <div class="chat-bubble-meta">
            <strong>${isUser ? esc(msg.actor || store.user?.display_name || "我") : "耗材助手"}</strong>
            <span>${fmtDate(msg.created_at)}</span>
          </div>
          ${renderedBody}
          ${toolsHtml}
          ${planChip}
          ${failedRun}
          ${orphanRetry}
        </article>
      `;
    })
    .join("");

  refreshIcons();
  if (scrollToEnd && scrollArea) {
    requestAnimationFrame(() => {
      scrollArea.scrollTop = scrollArea.scrollHeight;
    });
  }
}

function renderChatToolOutput(entry) {
  const data = entry.result || {};
  if (data.error) {
    return `<div class="chat-tool-card"><span class="badge danger">工具提示</span> <span class="small-text">${esc(data.error)}</span></div>`;
  }
  if (data.type === "export" && data.url) {
    return `<div class="chat-tool-card"><a class="button secondary btn-xs" href="${esc(data.url)}"><i data-lucide="download" class="icon-xs"></i> 下载 ${esc(data.filename || "导出报表")}</a></div>`;
  }
  if (data.type === "inventory" && Array.isArray(data.rows) && data.rows.length) {
    return `<details class="chat-tool-card"><summary class="small-text" style="cursor:pointer">已查询库存明细（共 ${esc(data.total_count ?? data.rows.length)} 条）</summary><div style="margin-top:8px">${tableHtml(
      ["科目", "耗材与规格", "房间柜位", "可用数量"],
      data.rows.slice(0, 20).map((r) => [
        esc(r.category || "—"),
        `${esc(r.item_name)} ${esc(r.spec || "")}`,
        esc(`${r.physical_room || r.lab || ""} ${r.location_code || ""}`.trim()),
        fmtQty(r.available_quantity, r.unit),
      ])
    )}</div></details>`;
  }
  if (data.type === "history" && Array.isArray(data.rows)) {
    return `<details class="chat-tool-card"><summary class="small-text" style="cursor:pointer">已查询操作流水（${data.rows.length} 条）</summary><div style="margin-top:8px">${tableHtml(
      ["时间", "耗材", "动作", "变动", "操作人"],
      data.rows.slice(0, 15).map((r) => [
        fmtDate(r.created_at),
        esc(r.item_name),
        esc(r.action_label),
        fmtDelta(r.delta_quantity, r.unit),
        esc(r.actor),
      ])
    )}</div></details>`;
  }
  if (data.type === "preparation" && data.preview_id && can("lesson:prepare")) {
    return renderInlineChecklistCard(data);
  }
  return "";
}

function renderInlineChecklistCard(data) {
  const rows = data.rows || [];
  if (!rows.length) return "";
  return `
    <details class="chat-tool-card" open>
      <summary style="cursor:pointer;font-weight:600">实验清单核对（共 ${rows.length} 项）</summary>
      <form class="chat-inline-checklist-form" data-preview-id="${esc(data.preview_id)}" style="margin-top:10px">
        ${tableHtml(
          ["勾选", "耗材与规格", "需求量", "方式", "库存匹配状态"],
          rows.map((r) => [
            `<input type="checkbox" data-cl-row="${Number(r.row_number)}" ${r.status === "足够" ? "checked" : ""}>`,
            `${esc(r.name)} ${esc(r.spec || "")}`,
            `<input type="text" data-cl-qty="${Number(r.row_number)}" value="${esc(r.required_quantity ?? "")}" style="width:76px;min-height:28px"> ${esc(r.unit || "")}`,
            `<select data-cl-act="${Number(r.row_number)}" style="min-height:28px"><option value="consume" ${r.action !== "borrow" ? "selected" : ""}>消耗</option><option value="borrow" ${r.action === "borrow" ? "selected" : ""}>借用</option></select>`,
            esc(r.status || "待核对"),
          ])
        )}
        <div style="margin-top:10px;display:flex;justify-content:flex-end">
          <button type="submit" class="primary btn-xs">按勾选项生成扣减预览</button>
        </div>
      </form>
    </details>
  `;
}

async function submitInlineChecklistForm(form) {
  const previewId = form.dataset.previewId;
  const cid = chatState.activeConversationId;
  const checked = [...form.querySelectorAll("[data-cl-row]:checked")];
  if (!checked.length) {
    toast("请至少勾选一项要处理的清单条目");
    return;
  }
  const selected_rows = [];
  const actions = {};
  const edits = {};
  let hasBorrow = false;
  for (const box of checked) {
    const rn = Number(box.dataset.clRow);
    selected_rows.push(rn);
    const act = form.querySelector(`[data-cl-act="${rn}"]`)?.value || "consume";
    const qty = form.querySelector(`[data-cl-qty="${rn}"]`)?.value.trim() || "";
    actions[String(rn)] = act;
    edits[String(rn)] = { required_quantity: qty };
    if (act === "borrow") hasBorrow = true;
  }
  const payload = { selected_rows, actions, edits };
  if (hasBorrow) {
    payload.borrower = store.user?.display_name || "授课教师";
    payload.purpose = "实验教学";
    payload.destination = "教学实验室";
    payload.due_at = toShanghaiIso(new Date(Date.now() + 7 * 86400_000 + 8 * 3600_000).toISOString().slice(0, 16));
  }
  try {
    await apiRequest(`/api/chat/conversations/${encodeURIComponent(cid)}/checklists/${encodeURIComponent(previewId)}/plan`, {
      method: "POST",
      json: payload,
      requestId: newRequestId(),
    });
    await refreshActiveConversation();
    togglePlanAside(true);
  } catch (err) {
    showGlobalError(err.message);
  }
}

function renderRunStatus() {
  const indicator = $("#chatRunIndicator");
  const stopBtn = $("#chatStopRunBtn");
  const activeRun = chatState.runs.find((r) => ["queued", "running"].includes(r.status));
  if (stopBtn) stopBtn.hidden = !activeRun;
  if (!indicator) return;
  if (!activeRun) {
    indicator.innerHTML = "";
    return;
  }
  const recentTools = chatState.activities
    .filter((a) => a.run_id === activeRun.run_id)
    .map((a) => a.name)
    .slice(-3)
    .join(" → ");
  indicator.innerHTML = `
    <div class="summary-strip">
      <span><span class="boot-spinner" style="display:inline-block;width:14px;height:14px;border-width:2px;vertical-align:-2px;margin-right:6px"></span>助手正在处理中${recentTools ? `（已执行：${esc(recentTools)}）` : "…"}</span>
    </div>
  `;
}

function syncActivePlanPanel() {
  const pending = chatState.tasks.find((t) =>
    ["pending_confirmation", "awaiting_details"].includes(t.status)
  );
  chatState.activePlan = pending || null;
  const banner = $("#chatPendingPlanBanner");
  if (!pending) {
    togglePlanAside(false);
    if (banner) banner.hidden = true;
    return;
  }
  $("#chatPlanBody").innerHTML = renderPlanPreviewHtml(pending.preview);
  if (banner) {
    banner.hidden = false;
    banner.innerHTML = `
      <div class="summary-strip" style="margin:0;border:1px solid var(--primary)">
        <span>当前对话有一项待确认变更计划</span>
        <button type="button" class="primary btn-xs" id="bannerOpenPlanBtn">展开核对并确认</button>
      </div>
    `;
    $("#bannerOpenPlanBtn", banner).onclick = () => togglePlanAside(true);
  }
  togglePlanAside(true);
}

function togglePlanAside(open) {
  const grid = $("#chatWorkspaceGrid");
  const aside = $("#chatPlanAside");
  if (!grid || !aside) return;
  const show = Boolean(open && chatState.activePlan);
  aside.hidden = !show;
  grid.classList.toggle("has-plan", show);
}

async function confirmActivePlan() {
  const plan = chatState.activePlan;
  if (!plan) return;
  const btn = $("#chatConfirmPlanBtn");
  btn.disabled = true;
  try {
    const reqId = newRequestId();
    await apiRequest(`/api/chat/tasks/${encodeURIComponent(plan.id)}/confirm`, {
      method: "POST",
      json: { request_id: reqId, plan_hash: plan.plan_hash },
      requestId: reqId,
    });
    toast("对话变更计划已确认执行");
    emit("data:mutated", { kind: plan.kind });
    await refreshActiveConversation();
  } catch (err) {
    showGlobalError(err.message || "确认计划失败");
    await refreshActiveConversation();
  } finally {
    btn.disabled = false;
  }
}

async function cancelActivePlan() {
  const plan = chatState.activePlan;
  if (!plan) return;
  try {
    await apiRequest(`/api/chat/tasks/${encodeURIComponent(plan.id)}/cancel`, {
      method: "POST",
      json: { plan_hash: plan.plan_hash },
      requestId: newRequestId(),
    });
    toast("已取消待确认计划");
    await refreshActiveConversation();
  } catch (err) {
    showGlobalError(err.message || "取消计划失败");
  }
}

async function cancelActiveRun() {
  const activeRun = chatState.runs.find((r) => ["queued", "running"].includes(r.status));
  if (!activeRun) return;
  try {
    await apiRequest(`/api/chat/runs/${encodeURIComponent(activeRun.run_id)}/cancel`, {
      method: "POST",
    });
    await refreshActiveConversation();
  } catch (err) {
    showGlobalError(err.message);
  }
}

function addFiles(files) {
  const merged = [...chatState.selectedFiles, ...files];
  if (merged.length > 8) {
    toast("单条消息最多添加 8 个附件");
    return;
  }
  if (merged.some((f) => f.size > 20 * 1024 * 1024)) {
    toast("单个附件大小不能超过 20 MB");
    return;
  }
  chatState.selectedFiles = merged;
  renderAttachmentStrip();
}

function renderAttachmentStrip() {
  const strip = $("#chatAttachmentStrip");
  if (!strip) return;
  if (!chatState.selectedFiles.length) {
    strip.hidden = true;
    strip.innerHTML = "";
    return;
  }
  strip.hidden = false;
  strip.innerHTML = chatState.selectedFiles
    .map(
      (f, idx) => `
      <span class="attachment-chip">
        <span>${esc(f.name)} (${Math.ceil(f.size / 1024)}KB)</span>
        <button type="button" class="icon-only quiet" style="width:18px;height:18px;min-width:18px;min-height:18px" data-rm-file="${idx}">×</button>
      </span>`
    )
    .join("");
  strip.querySelectorAll("[data-rm-file]").forEach((btn) => {
    btn.onclick = () => {
      chatState.selectedFiles.splice(Number(btn.dataset.rmFile), 1);
      renderAttachmentStrip();
    };
  });
}

async function sendMessage() {
  if (chatState.sending) return;
  const input = $("#chatInput");
  const text = (input?.value || "").trim();
  if (!text && !chatState.selectedFiles.length) {
    toast("请输入内容或选择附件");
    return;
  }
  chatState.sending = true;
  $("#chatSendBtn").disabled = true;

  try {
    if (!chatState.activeConversationId) {
      const created = await apiRequest("/api/chat/conversations", { method: "POST" });
      chatState.activeConversationId = created.conversation_id;
      connectConversationEvents(created.conversation_id);
    }
    const cid = chatState.activeConversationId;
    const attachmentIds = [];
    for (const file of chatState.selectedFiles) {
      const fd = new FormData();
      fd.append("file", file);
      const up = await apiRequest(`/api/chat/conversations/${encodeURIComponent(cid)}/attachments`, {
        method: "POST",
        body: fd,
      });
      attachmentIds.push(up.id);
    }

    const msgId = newRequestId();
    await apiRequest(`/api/chat/conversations/${encodeURIComponent(cid)}/messages`, {
      method: "POST",
      json: {
        message_id: msgId,
        text,
        attachments: attachmentIds,
        task_id: chatState.activePlan?.id || null,
        plan_hash: chatState.activePlan?.plan_hash || null,
      },
    });

    input.value = "";
    chatState.selectedFiles = [];
    renderAttachmentStrip();
    await Promise.all([refreshActiveConversation(), loadConversationList(false)]);
  } catch (err) {
    showGlobalError(err.message || "发送消息失败");
  } finally {
    chatState.sending = false;
    $("#chatSendBtn").disabled = false;
  }
}

// In-memory 16kHz PCM WAV Voice Input
function setVoiceUi(phase, statusText = "") {
  chatState.voicePhase = phase;
  $("#chatVoiceBtn").hidden = phase !== "idle";
  $("#chatVoiceStopBtn").hidden = phase !== "recording";
  $("#chatVoiceCancelBtn").hidden = phase === "idle";
  $("#chatVoiceStatus").textContent = statusText;
}

async function releaseVoiceCapture() {
  clearInterval(chatState.voiceTimer);
  const cap = chatState.voiceCapture;
  chatState.voiceCapture = null;
  if (!cap) return null;
  cap.processor.disconnect();
  cap.source.disconnect();
  cap.stream.getTracks().forEach((t) => t.stop());
  await cap.context.close();
  return cap;
}

async function encodeWav16k(chunks, sampleRate) {
  const totalSamples = chunks.reduce((sum, c) => sum + c.length, 0);
  if (!totalSamples) throw new Error("未采集到有效语音");
  const targetFrames = Math.ceil((totalSamples * 16000) / sampleRate);
  const offline = new OfflineAudioContext(1, targetFrames, 16000);
  const buf = offline.createBuffer(1, totalSamples, sampleRate);
  const ch = buf.getChannelData(0);
  let offset = 0;
  for (const c of chunks) {
    ch.set(c, offset);
    offset += c.length;
  }
  const src = offline.createBufferSource();
  src.buffer = buf;
  src.connect(offline.destination);
  src.start();
  const rendered = (await offline.startRendering()).getChannelData(0);

  const out = new ArrayBuffer(44 + rendered.length * 2);
  const view = new DataView(out);
  const putStr = (pos, s) => [...s].forEach((c, i) => view.setUint8(pos + i, c.charCodeAt(0)));
  putStr(0, "RIFF");
  view.setUint32(4, out.byteLength - 8, true);
  putStr(8, "WAVE");
  putStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 16000, true);
  view.setUint32(28, 32000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  putStr(36, "data");
  view.setUint32(40, rendered.length * 2, true);
  for (let i = 0; i < rendered.length; i++) {
    const s = Math.max(-1, Math.min(1, rendered[i]));
    view.setInt16(44 + i * 2, Math.round(s * (s < 0 ? 32768 : 32767)), true);
  }
  return out;
}

async function startVoiceRecording() {
  if (!globalThis.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    toast("语音录入需要可信 HTTPS 环境与麦克风权限");
    return;
  }
  try {
    setVoiceUi("requesting", "正在请求麦克风…");
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    const context = new AudioContext();
    await context.resume();
    const source = context.createMediaStreamSource(stream);
    const processor = context.createScriptProcessor(4096, 1, 1);
    const chunks = [];
    processor.onaudioprocess = (e) => {
      chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
    };
    source.connect(processor);
    processor.connect(context.destination);
    chatState.voiceCapture = { stream, context, source, processor, chunks, sampleRate: context.sampleRate };
    let sec = 0;
    setVoiceUi("recording", "正在录音 00:00");
    chatState.voiceTimer = setInterval(() => {
      sec += 1;
      $("#chatVoiceStatus").textContent = `正在录音 ${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
      if (sec >= 118) void stopAndTranscribeVoice();
    }, 1000);
  } catch (err) {
    setVoiceUi("idle", "");
    toast(err.message || "无法启动麦克风录音");
  }
}

async function stopAndTranscribeVoice() {
  const cap = await releaseVoiceCapture();
  if (!cap) return;
  setVoiceUi("transcribing", "正在校内语音识别…");
  chatState.voiceAbort = new AbortController();
  try {
    const wav = await encodeWav16k(cap.chunks, cap.sampleRate);
    const res = await apiRequest("/api/voice/transcribe", {
      method: "POST",
      headers: { "Content-Type": "audio/wav" },
      body: wav,
      signal: chatState.voiceAbort.signal,
    });
    const input = $("#chatInput");
    input.value += (input.value ? "\n" : "") + (res.text || "");
    input.focus();
    setVoiceUi("idle", "");
    toast("语音已转为文字，请核对后发送");
  } catch (err) {
    setVoiceUi("idle", "");
    if (err?.name !== "AbortError") toast(err.message || "语音识别失败");
  }
}

async function cancelVoiceRecording() {
  chatState.voiceAbort?.abort();
  await releaseVoiceCapture();
  setVoiceUi("idle", "");
}
