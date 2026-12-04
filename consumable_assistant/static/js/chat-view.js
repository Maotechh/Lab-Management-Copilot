/* Module 2: Personal AI Assistant Workspace (Original DSH UI + Live Tool/Query Summary Streaming). */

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
  isDraftNew: true,
  messages: [],
  olderCursor: null,
  tasks: [],
  runs: [],
  activities: [],
  toolSteps: [],
  liveStream: {
    runId: null,
    phase: "",
    thinking: "",
    reply: "",
    steps: [],
  },
  activePlan: null,
  selectedFiles: [],
  sending: false,
  eventSource: null,
  voicePhase: "idle",
  voiceCapture: null,
  voiceAbort: null,
  voiceTimer: null,
};

function resetLiveStream(runId = null, initialSteps = []) {
  chatState.liveStream = {
    runId,
    phase: "",
    thinking: "",
    reply: "",
    steps: initialSteps.map((s) => ({ ...s })),
  };
}

export function bindSidebarChatControls(onSelectThread) {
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
      if (onSelectThread) {
        void onSelectThread(btn.dataset.threadId);
      } else {
        void selectConversationFromSidebar(btn.dataset.threadId);
      }
    };
  }
}

export async function loadSidebarConversationsOnly() {
  if (!can("ai:chat")) return;
  try {
    await loadConversationList(false);
  } catch {
    // non-fatal sidebar preload
  }
}

export function mountChatView() {
  if (chatState.mounted) return;
  const root = $("#view-chat");
  if (!root) return;

  const modelLabel = esc(store.config?.model || "deepseek-flash");

  root.innerHTML = `
    <div class="chat-layout" id="chatWorkspaceGrid">
      <div class="conversation-main" id="conversationMain" data-phase="hero">
        <div class="thread-scroll" id="chatScrollArea">
          <div class="thread-content">
            <button type="button" id="chatLoadOlderBtn" class="quiet older-messages" hidden>查看更早的消息</button>
            <div id="chatTranscript" class="chat-transcript" aria-live="polite" aria-relevant="additions text"></div>
            <div id="chatRunIndicator" class="run-list" aria-live="polite"></div>
          </div>
        </div>

        <button id="toLatestMessage" class="to-latest icon-only" type="button" aria-label="返回最新消息" title="返回最新消息" hidden>
          <i data-lucide="arrow-down" aria-hidden="true"></i>
        </button>

        <div class="composer-area" id="composerArea">
          <div class="hero-content">
            <div class="hero-headline">
              <i data-lucide="flask-conical" aria-hidden="true"></i>
              <h2 id="chatHeroHeadline">有什么可以帮您？</h2>
            </div>
            <div class="hero-workspace" style="justify-content:center">
              <svg aria-hidden="true"><use href="/static/dsh/icons.svg#folder-open-outline"/></svg>
              <span id="chatHeroWorkspace">个人工作空间</span>
            </div>
          </div>

          <button id="chatPendingPlanBanner" type="button" class="task-banner" hidden>
            <i data-lucide="clipboard-check" aria-hidden="true"></i>
            <span>
              <strong id="taskBannerTitle">有一项变更需要确认</strong>
              <small id="taskBannerDetail">点击展开完整预览后核对执行</small>
            </span>
            <svg aria-hidden="true"><use href="/static/dsh/icons.svg#chevron-right-outline"/></svg>
          </button>

          <div class="composer" id="chatComposerBox">
            <div id="chatAttachmentStrip" class="attachment-previews"></div>
            <label for="chatText" class="sr-only">向耗材助手发送消息</label>
            <textarea id="chatText" rows="1" placeholder="询问耗材位置，或说明需要处理的事情" enterkeyhint="enter"></textarea>
            <div class="composer-toolbar">
              <div class="composer-tools">
                <label class="attachment-button" for="chatFileInput" tabindex="0" role="button" aria-label="添加表格或照片" title="添加表格或照片">
                  <svg aria-hidden="true"><use href="/static/dsh/icons.svg#plus-outline"/></svg>
                </label>
                <input id="chatFileInput" class="sr-only" type="file" multiple accept=".xlsx,.xls,.csv,.jpg,.jpeg,.png,.webp,.heic,.heif">
                <button id="chatVoiceBtn" type="button" class="quiet icon-only" aria-label="语音输入" title="语音输入">
                  <i data-lucide="mic" aria-hidden="true"></i>
                </button>
                <button id="chatVoiceStopBtn" type="button" class="record-stop" hidden>停止并识别</button>
                <button id="chatVoiceCancelBtn" type="button" class="quiet" hidden>取消</button>
              </div>
              <div class="composer-trailing">
                <span class="composer-model" id="chatModelBadge" title="校内模型网关">${modelLabel}</span>
                <button id="chatStopRunBtn" type="button" class="icon-only quiet" aria-label="停止当前运行" title="停止当前运行" hidden>
                  <i data-lucide="square" aria-hidden="true"></i>
                </button>
                <button id="chatSendBtn" type="button" class="primary send-button" aria-label="发送消息" title="发送消息" disabled>
                  <svg aria-hidden="true"><use href="/static/dsh/icons.svg#send-outline"/></svg>
                </button>
              </div>
            </div>
          </div>

          <p id="chatVoiceStatus" role="status" class="voice-status"></p>
          <div class="composer-caption">
            <span>变更前会请您核对并确认</span>
            <span id="sendHint">Enter 发送，Shift＋Enter 换行</span>
          </div>

          <div class="quick-prompts" id="quickPrompts">
            <button type="button" class="quiet" data-quick-prompt="查询 100mL 烧杯的位置和可用数量。">
              <svg aria-hidden="true"><use href="/static/dsh/icons.svg#search-outline"/></svg>查找耗材
            </button>
            <button type="button" class="quiet" data-quick-prompt="请根据附件准备一次实验。请先询问实验时间、人数与组数，再核对耗材规格和用量，预览预留与采购草案。">
              <i data-lucide="clipboard-list" aria-hidden="true"></i>准备实验
            </button>
            <button type="button" class="quiet" data-quick-prompt="我要登记耗材入库，请帮助我核对物品、规格、位置和数量。">
              <i data-lucide="package-plus" aria-hidden="true"></i>登记入库
            </button>
          </div>
        </div>
      </div>

      <aside class="plan-panel" id="chatPlanAside" aria-labelledby="chatPlanTitle" hidden>
        <header class="plan-heading">
          <div><h2 id="chatPlanTitle" tabindex="-1">核对本次变更</h2></div>
          <button type="button" id="chatClosePlanAsideBtn" class="icon-only quiet" aria-label="关闭预览">
            <svg aria-hidden="true"><use href="/static/dsh/icons.svg#close-outline"/></svg>
          </button>
        </header>
        <p id="chatPlanMeta" class="plan-meta">确认前不会修改数据库记录，请仔细核对数量与柜位。</p>
        <div id="chatPlanBody" class="preview"></div>
        <footer class="plan-footer">
          <button type="button" id="chatConfirmPlanBtn" class="primary">确认执行变更</button>
          <div id="chatTaskActions">
            <button type="button" id="chatCancelPlanBtn">取消此计划</button>
          </div>
        </footer>
      </aside>
    </div>
  `;

  bindComposerAndTranscript(root);
  chatState.mounted = true;
}

function syncSendButtonState() {
  const input = $("#chatText");
  const sendBtn = $("#chatSendBtn");
  if (!input || !sendBtn) return;
  const hasContent = Boolean(input.value.trim() || chatState.selectedFiles.length);
  sendBtn.disabled = chatState.sending || !hasContent;
  sendBtn.setAttribute("aria-busy", String(chatState.sending));
}

function autoResizeTextarea(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
}

function bindComposerAndTranscript(root) {
  const input = $("#chatText", root);
  const fileInput = $("#chatFileInput", root);
  const sendBtn = $("#chatSendBtn", root);
  const box = $("#chatComposerBox", root);
  const scrollArea = $("#chatScrollArea", root);
  const toLatest = $("#toLatestMessage", root);

  input.addEventListener("input", () => {
    autoResizeTextarea(input);
    syncSendButtonState();
  });

  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
      if (matchMedia("(min-width: 768px)").matches) {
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

  scrollArea.addEventListener("scroll", () => {
    const dist = scrollArea.scrollHeight - scrollArea.scrollTop - scrollArea.clientHeight;
    toLatest.hidden = dist < 140;
  });
  toLatest.onclick = () => {
    scrollArea.scrollTo({ top: scrollArea.scrollHeight, behavior: "smooth" });
  };

  $("#chatLoadOlderBtn", root).onclick = () => void loadOlderMessages();
  $("#chatStopRunBtn", root).onclick = () => void cancelActiveRun();
  $("#chatPendingPlanBanner", root).onclick = () => togglePlanAside(true);
  $("#chatClosePlanAsideBtn", root).onclick = () => togglePlanAside(false);
  $("#chatCancelPlanBtn", root).onclick = () => void cancelActivePlan();
  $("#chatConfirmPlanBtn", root).onclick = () => void confirmActivePlan();

  $("#chatVoiceBtn", root).onclick = () => void startVoiceRecording();
  $("#chatVoiceStopBtn", root).onclick = () => void stopAndTranscribeVoice();
  $("#chatVoiceCancelBtn", root).onclick = () => void cancelVoiceRecording();

  $("#quickPrompts", root).addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-quick-prompt]");
    if (!btn) return;
    input.value = btn.dataset.quickPrompt;
    autoResizeTextarea(input);
    syncSendButtonState();
    input.focus();
  });

  const handleTranscriptActions = async (ev) => {
    const copyBtn = ev.target.closest("[data-copy-msg]");
    if (copyBtn) {
      const msg = chatState.messages.find((m) => String(m.id) === copyBtn.dataset.copyMsg);
      const text = msg?.content || msg?.result?.reply || "";
      if (text && navigator.clipboard) {
        await navigator.clipboard.writeText(text);
        toast("已复制回复内容");
      }
      return;
    }
    const cancelBtn = ev.target.closest("[data-cancel-run]");
    if (cancelBtn) {
      await cancelActiveRun();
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
  };

  $("#chatTranscript", root).addEventListener("click", handleTranscriptActions);
  $("#chatRunIndicator", root).addEventListener("click", handleTranscriptActions);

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
  updateHeroGreeting();

  await loadConversationList(false);
  if (!chatState.activeConversationId) {
    if (!chatState.isDraftNew && chatState.conversations.length > 0) {
      await selectConversationFromSidebar(chatState.conversations[0].id);
    } else {
      await createNewConversation();
    }
  } else {
    await refreshActiveConversation();
    if (!chatState.eventSource) {
      connectConversationEvents(chatState.activeConversationId);
    }
  }
}

function updateHeroGreeting() {
  const ws = $("#chatHeroWorkspace");
  if (ws && store.user) {
    ws.textContent = `${store.user.display_name} · 个人对话空间`;
  }
  const badge = $("#chatModelBadge");
  if (badge && store.config?.model) {
    badge.textContent = store.config.model;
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
    (c.title || "新的对话").toLowerCase().includes(q)
  );
  if (!filtered.length) {
    listEl.innerHTML = `<p class="muted small-text" style="padding:6px 12px;margin:0">暂无对话记录</p>`;
    return;
  }
  listEl.innerHTML = filtered
    .map((c) => {
      const active = c.id === chatState.activeConversationId;
      const prefix = c.owner_name && chatState.scope === "all" ? `[${c.owner_name}] ` : "";
      const titleText = prefix + (c.title || "新的对话").replace(/\s+/g, " ").slice(0, 44);
      return `
        <button type="button" class="conversation-entry" aria-current="${active ? "true" : "false"}" data-thread-id="${esc(c.id)}" title="${esc(titleText)}">
          <strong>${esc(titleText)}</strong>
        </button>`;
    })
    .join("");
}

export async function createNewConversation() {
  mountChatView();
  updateHeroGreeting();
  teardownChatStream();
  chatState.isDraftNew = true;
  chatState.activeConversationId = null;
  chatState.messages = [];
  chatState.olderCursor = null;
  chatState.tasks = [];
  chatState.runs = [];
  chatState.activities = [];
  chatState.toolSteps = [];
  chatState.activePlan = null;
  resetLiveStream(null, []);
  const olderBtn = $("#chatLoadOlderBtn");
  if (olderBtn) olderBtn.hidden = true;
  renderSidebarThreadList();
  updateConversationPhase();
  renderTranscript(false);
  renderRunStatus(false);
  syncActivePlanPanel();
  $("#chatText")?.focus();
}

export async function selectConversationFromSidebar(conversationId) {
  if (!conversationId) return;
  mountChatView();
  updateHeroGreeting();
  teardownChatStream();
  chatState.isDraftNew = false;
  chatState.activeConversationId = conversationId;
  chatState.olderCursor = null;
  resetLiveStream(null, []);
  renderSidebarThreadList();
  await refreshActiveConversation();
  connectConversationEvents(conversationId);
}

function upsertLiveToolStep(stepPayload) {
  if (!stepPayload || !stepPayload.name) return;
  const runId = stepPayload.run_id;
  if (chatState.liveStream.runId && runId && chatState.liveStream.runId !== runId) {
    resetLiveStream(runId, []);
  } else if (!chatState.liveStream.runId && runId) {
    chatState.liveStream.runId = runId;
  }

  const steps = chatState.liveStream.steps;
  let targetIdx = -1;
  if (stepPayload.call_id) {
    targetIdx = steps.findIndex((s) => s.call_id && s.call_id === stepPayload.call_id);
  }
  if (targetIdx === -1 && stepPayload.status !== "running") {
    // Match the most recent running step of the same tool name
    for (let i = steps.length - 1; i >= 0; i--) {
      if (steps[i].name === stepPayload.name && steps[i].status === "running") {
        targetIdx = i;
        break;
      }
    }
  }
  if (targetIdx === -1 && stepPayload.status === "running") {
    // Avoid duplicate running entries when both delta and pre-exec emit for the same tool
    for (let i = steps.length - 1; i >= 0; i--) {
      if (steps[i].name === stepPayload.name && steps[i].status === "running") {
        targetIdx = i;
        break;
      }
    }
  }

  if (targetIdx >= 0) {
    steps[targetIdx] = {
      ...steps[targetIdx],
      ...stepPayload,
      query_summary: stepPayload.query_summary || steps[targetIdx].query_summary || "",
      result_summary: stepPayload.result_summary || steps[targetIdx].result_summary || "",
    };
  } else {
    steps.push({ ...stepPayload });
  }
}

function connectConversationEvents(conversationId) {
  teardownChatStream();
  const es = new EventSource(`/api/chat/conversations/${encodeURIComponent(conversationId)}/events`);

  const refreshDebounced = (reloadSidebar = false) => {
    clearTimeout(connectConversationEvents.timer);
    connectConversationEvents.timer = setTimeout(() => {
      if (chatState.activeConversationId === conversationId && store.activeModule === "chat") {
        void refreshActiveConversation();
        if (reloadSidebar) void loadConversationList(false);
      }
    }, 150);
  };

  es.addEventListener("tool_step", (ev) => {
    try {
      const data = JSON.parse(ev.data || "{}");
      upsertLiveToolStep(data);
      updateConversationPhase();
      renderRunStatus(true);
    } catch {
      // ignore malformed SSE frame
    }
  });

  es.addEventListener("stream", (ev) => {
    try {
      const data = JSON.parse(ev.data || "{}");
      if (data.run_id && chatState.liveStream.runId !== data.run_id) {
        chatState.liveStream.runId = data.run_id;
      }
      if (data.phase) chatState.liveStream.phase = data.phase;
      if (typeof data.thinking === "string" && data.thinking) {
        chatState.liveStream.thinking = data.thinking;
      }
      if (typeof data.reply === "string") {
        chatState.liveStream.reply = data.reply;
      }
      updateConversationPhase();
      renderRunStatus(true);
    } catch {
      // ignore malformed SSE frame
    }
  });

  es.addEventListener("message", () => refreshDebounced(true));
  es.addEventListener("run", () => refreshDebounced(false));
  es.addEventListener("task", () => refreshDebounced(false));
  chatState.eventSource = es;
}

function updateConversationPhase() {
  const main = $("#conversationMain");
  if (!main) return;
  const activeRun = chatState.runs.find((r) => ["queued", "running"].includes(r.status));
  const hasMessages = chatState.messages.length > 0 || Boolean(activeRun) || chatState.liveStream.steps.length > 0;
  main.dataset.phase = hasMessages ? "active" : "hero";

  const curConv = chatState.conversations.find((c) => c.id === chatState.activeConversationId);
  const titleEl = $("#conversationTitle");
  if (titleEl) {
    titleEl.textContent = (curConv?.title || chatState.messages[0]?.content || "新的对话").slice(0, 36);
  }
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
  chatState.toolSteps = view.tool_steps || [];

  const activeRun = chatState.runs.find((r) => ["queued", "running"].includes(r.status));
  if (activeRun) {
    const persistedSteps = chatState.toolSteps.filter((s) => s.run_id === activeRun.run_id);
    if (chatState.liveStream.runId !== activeRun.run_id) {
      resetLiveStream(activeRun.run_id, persistedSteps);
    } else {
      for (const st of persistedSteps) {
        upsertLiveToolStep(st);
      }
    }
  } else {
    resetLiveStream(null, []);
  }

  const olderBtn = $("#chatLoadOlderBtn");
  if (olderBtn) olderBtn.hidden = !chatState.olderCursor;

  updateConversationPhase();
  renderTranscript();
  renderRunStatus(false);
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

function renderToolStepsListHtml(steps) {
  if (!steps || !steps.length) return "";
  return `
    <div class="tool-step-list">
      ${steps
        .map((s) => {
          const st = s.status || (s.error ? "error" : "done");
          const resultText =
            s.result_summary ||
            (st === "running" ? "正在执行查询与数据校验…" : "");
          return `
            <div class="tool-step-item" data-step-status="${esc(st)}">
              <span class="tool-step-dot" aria-hidden="true"></span>
              <div class="tool-step-body">
                <div class="tool-step-head">
                  <strong>${esc(s.label || s.name)}</strong>
                  ${s.query_summary ? `<span class="tool-step-query">${esc(s.query_summary)}</span>` : ""}
                </div>
                ${resultText ? `<div class="tool-step-result">${esc(resultText)}</div>` : ""}
              </div>
            </div>
          `;
        })
        .join("")}
    </div>
  `;
}

function buildFallbackTraceFromToolResults(toolResults) {
  if (!Array.isArray(toolResults) || !toolResults.length) return [];
  const names = {
    inventory_search: "查询耗材库存",
    workflow_query: "查询业务单据",
    history_search: "查询库存操作流水",
    read_attachment: "读取对话附件",
    prepare_attachment: "核对实验耗材清单",
    inventory_import_preview: "预览表格批量导入",
    business_preview: "生成业务变更预览",
    analyze_attachments: "运行附件数据分析",
    export_inventory: "导出库存 Excel",
    export_history: "导出操作记录 Excel",
    export_task: "导出任务清单",
  };
  return toolResults.map((entry) => {
    const code = entry.tool || entry.name || "tool";
    const r = entry.result || {};
    return {
      name: code,
      label: names[code] || code,
      query_summary: r.search?.q ? `关键词「${r.search.q}」` : "",
      result_summary: r.error
        ? r.error
        : r.total_count !== undefined
        ? `共返回 ${r.total_count} 条记录`
        : "已完成处理",
      status: r.error ? "error" : "done",
    };
  });
}

function renderTranscript(scrollToEnd = true) {
  const container = $("#chatTranscript");
  const scrollArea = $("#chatScrollArea");
  if (!container) return;

  if (!chatState.messages.length) {
    container.innerHTML = "";
    refreshIcons();
    return;
  }

  const runByMsgId = new Map(chatState.runs.map((r) => [Number(r.message_id), r]));

  container.innerHTML = chatState.messages
    .map((msg) => {
      const isUser = msg.role === "user";
      const res = msg.result || {};
      const text = msg.content || res.reply || "";

      if (isUser) {
        const linkedRun = runByMsgId.get(Number(msg.id));
        const orphanRetry =
          linkedRun && ["failed", "cancelled"].includes(linkedRun.status) && !linkedRun.result
            ? `<div class="chat-message-actions"><button type="button" class="quiet" data-retry-run="${esc(linkedRun.run_id)}">重新发送</button></div>`
            : "";
        return `
          <article class="chat-message user">
            <div class="chat-message-body">${esc(text)}</div>
            <div class="chat-message-role">${esc(msg.actor || store.user?.display_name || "我")} · ${fmtDate(msg.created_at)}</div>
            ${orphanRetry}
          </article>
        `;
      }

      const trace =
        Array.isArray(res.tool_trace) && res.tool_trace.length
          ? res.tool_trace
          : buildFallbackTraceFromToolResults(res.tool_results);

      const traceSummaryLabels = [...new Set(trace.map((t) => t.label))].slice(0, 3).join("、");
      const traceHtml = trace.length
        ? `<details class="chat-tool-process">
             <summary>已调用 ${trace.length} 项工具（${esc(traceSummaryLabels)}${trace.length > 3 ? " 等" : ""}）</summary>
             <div class="chat-tool-details">
               ${renderToolStepsListHtml(trace)}
             </div>
           </details>`
        : "";

      const attachmentsHtml = (res.attachments || [])
        .map(
          (f) =>
            `<span class="chat-file-chip"><i data-lucide="paperclip" class="icon-sm"></i>${esc(f.filename)}</span>`
        )
        .join("");

      const renderedMd = globalThis.LabMarkdown
        ? globalThis.LabMarkdown.render(text)
        : esc(text);

      const toolsHtml = (res.tool_results || []).map(renderChatToolOutput).join("");

      const planNotice =
        res.status === "pending_confirmation"
          ? `<div class="chat-result"><p>已生成变更预览，请核对右侧计划中的数量、柜位与关联记录后确认执行。<button type="button" class="quiet btn-xs" style="margin-left:8px;color:var(--link)" data-open-plan="1">打开核对面板</button></p></div>`
          : "";

      const retryable = ["failed", "cancelled"].includes(res.status) && res.run_id;
      const retryBtn = retryable
        ? `<button type="button" class="quiet" data-retry-run="${esc(res.run_id)}">重新发送</button>`
        : "";

      return `
        <article class="chat-message assistant">
          ${attachmentsHtml}
          ${traceHtml}
          <div class="chat-message-body dsh-md-markdown"${res.status === "failed" ? ' data-result-status="failed"' : ""}>${renderedMd}</div>
          ${toolsHtml}
          ${planNotice}
          <div class="chat-message-actions">
            <button type="button" class="quiet icon-only" data-copy-msg="${esc(msg.id)}" aria-label="复制回复" title="复制回复">
              <svg aria-hidden="true"><use href="/static/dsh/icons.svg#copy-outline"/></svg>
            </button>
            ${retryBtn}
            <time>${fmtDate(msg.created_at)}</time>
          </div>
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
  if (data.type === "export" && data.url) {
    return `<div class="chat-result"><a class="button" href="${esc(data.url)}"><i data-lucide="download" class="icon-sm"></i><span>下载 ${esc(data.filename || "导出文件")}</span></a></div>`;
  }
  if (data.type === "inventory" && Array.isArray(data.rows) && data.rows.length) {
    return `<details class="chat-result"><summary>查看查询到的库存明细表（共 ${esc(data.total_count ?? data.rows.length)} 条）</summary>${tableHtml(
      ["科目", "耗材与规格", "房间柜位", "可用数量"],
      data.rows.slice(0, 20).map((r) => [
        esc(r.category || "—"),
        `${esc(r.item_name)} ${esc(r.spec || "")}`,
        esc(`${r.physical_room || r.lab || ""} ${r.location_code || ""}`.trim()),
        fmtQty(r.available_quantity, r.unit),
      ])
    )}</details>`;
  }
  if (data.type === "history" && Array.isArray(data.rows) && data.rows.length) {
    return `<details class="chat-result"><summary>查看查询到的操作流水（${data.rows.length} 条）</summary>${tableHtml(
      ["时间", "耗材", "动作", "变动", "操作人"],
      data.rows.slice(0, 15).map((r) => [
        fmtDate(r.created_at),
        esc(r.item_name),
        esc(r.action_label),
        fmtDelta(r.delta_quantity, r.unit),
        esc(r.actor),
      ])
    )}</details>`;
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
    <details class="chat-result" open>
      <summary style="font-weight:500">课程实验清单核对（共 ${rows.length} 项）</summary>
      <form class="chat-inline-checklist-form chat-checklist-form" data-preview-id="${esc(data.preview_id)}">
        ${tableHtml(
          ["选择", "耗材与规格", "需求量", "方式", "匹配状态"],
          rows.map((r) => [
            `<input type="checkbox" data-cl-row="${Number(r.row_number)}" ${r.status === "足够" ? "checked" : ""}>`,
            `${esc(r.name)} ${esc(r.spec || "")}`,
            `<input type="text" data-cl-qty="${Number(r.row_number)}" value="${esc(r.required_quantity ?? "")}" style="width:76px;min-height:30px"> ${esc(r.unit || "")}`,
            `<select data-cl-act="${Number(r.row_number)}" style="min-height:30px"><option value="consume" ${r.action !== "borrow" ? "selected" : ""}>消耗</option><option value="borrow" ${r.action === "borrow" ? "selected" : ""}>借用</option></select>`,
            esc(r.status || "待核对"),
          ])
        )}
        <div style="display:flex;justify-content:flex-end">
          <button type="submit" class="primary">按勾选项生成扣减预览</button>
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
    payload.due_at = toShanghaiIso(
      new Date(Date.now() + 7 * 86400_000 + 8 * 3600_000).toISOString().slice(0, 16)
    );
  }
  try {
    await apiRequest(
      `/api/chat/conversations/${encodeURIComponent(cid)}/checklists/${encodeURIComponent(previewId)}/plan`,
      {
        method: "POST",
        json: payload,
        requestId: newRequestId(),
      }
    );
    await refreshActiveConversation();
    togglePlanAside(true);
  } catch (err) {
    showGlobalError(err.message);
  }
}

function renderRunStatus(scrollIfNearEnd = false) {
  const indicator = $("#chatRunIndicator");
  const stopBtn = $("#chatStopRunBtn");
  const scrollArea = $("#chatScrollArea");
  const activeRun = chatState.runs.find((r) => ["queued", "running"].includes(r.status));
  if (stopBtn) stopBtn.hidden = !activeRun;
  if (!indicator) return;

  const hasLiveActivity =
    Boolean(activeRun) ||
    Boolean(chatState.liveStream.steps.length && chatState.sending);

  if (!hasLiveActivity) {
    indicator.innerHTML = "";
    return;
  }

  const nearEnd =
    scrollArea &&
    scrollArea.scrollHeight - scrollArea.scrollTop - scrollArea.clientHeight < 160;

  const steps = chatState.liveStream.steps || [];
  const thinking = chatState.liveStream.thinking || "";
  const liveReply = chatState.liveStream.reply || "";
  const runningStep = [...steps].reverse().find((s) => s.status === "running");

  let statusHeadline = "正在思考并分析问题…";
  if (activeRun?.cancel_requested) {
    statusHeadline = "正在取消当前运行…";
  } else if (activeRun?.status === "queued") {
    statusHeadline = "已加入队列，等待处理…";
  } else if (runningStep) {
    statusHeadline = `正在${runningStep.label}${runningStep.query_summary ? `（${runningStep.query_summary}）` : ""}…`;
  } else if (liveReply) {
    statusHeadline = "正在流式生成回复…";
  } else if (steps.length > 0) {
    statusHeadline = "工具结果已返回，正在整理答复…";
  }

  const processOpenBlock =
    steps.length > 0 || thinking
      ? `<details class="chat-tool-process" open>
           <summary>${steps.length > 0 ? `思考与工具调用摘要（已执行 ${steps.length} 步）` : "思考推理过程"}</summary>
           <div class="chat-tool-details">
             ${thinking ? `<div class="thinking-stream-quote">${esc(thinking)}</div>` : ""}
             ${renderToolStepsListHtml(steps)}
           </div>
         </details>`
      : "";

  const liveReplyHtml = liveReply
    ? `<div class="chat-message assistant streaming-live-message">
         <div class="chat-message-body dsh-md-markdown">${
           globalThis.LabMarkdown ? globalThis.LabMarkdown.render(liveReply) : esc(liveReply)
         }</div>
       </div>`
    : "";

  const runStatusAttr = activeRun?.status || "running";
  const cancelBtnHtml = activeRun
    ? `<button type="button" data-cancel-run="${esc(activeRun.run_id)}" ${activeRun.cancel_requested ? "disabled" : ""}>取消运行</button>`
    : "";

  indicator.innerHTML = `
    ${processOpenBlock}
    ${liveReplyHtml}
    <div class="run-status" data-status="${esc(runStatusAttr)}">
      <span>${esc(statusHeadline)}</span>
      ${cancelBtnHtml}
    </div>
  `;

  if (scrollIfNearEnd && nearEnd && scrollArea) {
    requestAnimationFrame(() => {
      scrollArea.scrollTop = scrollArea.scrollHeight;
    });
  }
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
  }
  togglePlanAside(true);
  refreshIcons();
}

function togglePlanAside(open) {
  const grid = $("#chatWorkspaceGrid");
  const aside = $("#chatPlanAside");
  if (!grid || !aside) return;
  const show = Boolean(open && chatState.activePlan);
  aside.hidden = !show;
  grid.classList.toggle("review-open", show);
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
  syncSendButtonState();
}

function renderAttachmentStrip() {
  const strip = $("#chatAttachmentStrip");
  if (!strip) return;
  if (!chatState.selectedFiles.length) {
    strip.innerHTML = "";
    return;
  }
  strip.innerHTML = chatState.selectedFiles
    .map(
      (f, idx) => `
      <figure>
        <figcaption>${esc(f.name)} (${Math.ceil(f.size / 1024)}KB)</figcaption>
        <button type="button" class="icon-only quiet" data-rm-file="${idx}" aria-label="移除附件">×</button>
      </figure>`
    )
    .join("");
  strip.querySelectorAll("[data-rm-file]").forEach((btn) => {
    btn.onclick = () => {
      chatState.selectedFiles.splice(Number(btn.dataset.rmFile), 1);
      renderAttachmentStrip();
      syncSendButtonState();
    };
  });
}

async function sendMessage() {
  if (chatState.sending) return;
  const input = $("#chatText");
  const text = (input?.value || "").trim();
  if (!text && !chatState.selectedFiles.length) {
    toast("请输入内容或选择附件");
    return;
  }
  chatState.sending = true;
  syncSendButtonState();

  let createdInThisSend = false;
  try {
    if (!chatState.activeConversationId) {
      const created = await apiRequest("/api/chat/conversations", { method: "POST" });
      chatState.activeConversationId = created.conversation_id;
      chatState.isDraftNew = false;
      createdInThisSend = true;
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

    resetLiveStream(null, []);
    const msgId = newRequestId();
    const queued = await apiRequest(`/api/chat/conversations/${encodeURIComponent(cid)}/messages`, {
      method: "POST",
      json: {
        message_id: msgId,
        text,
        attachments: attachmentIds,
        task_id: chatState.activePlan?.id || null,
        plan_hash: chatState.activePlan?.plan_hash || null,
      },
    });
    createdInThisSend = false;
    if (queued?.run_id) {
      chatState.liveStream.runId = queued.run_id;
    }

    input.value = "";
    autoResizeTextarea(input);
    chatState.selectedFiles = [];
    renderAttachmentStrip();
    await Promise.all([refreshActiveConversation(), loadConversationList(false)]);
  } catch (err) {
    if (createdInThisSend) {
      teardownChatStream();
      chatState.activeConversationId = null;
      chatState.isDraftNew = true;
    }
    showGlobalError(err.message || "发送消息失败");
  } finally {
    chatState.sending = false;
    syncSendButtonState();
  }
}

// In-memory 16kHz PCM WAV Voice Input
function setVoiceUi(phase, statusText = "") {
  chatState.voicePhase = phase;
  const box = $("#chatComposerBox");
  if (box) box.classList.toggle("recording", phase === "recording");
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
    const input = $("#chatText");
    input.value += (input.value ? "\n" : "") + (res.text || "");
    autoResizeTextarea(input);
    syncSendButtonState();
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
