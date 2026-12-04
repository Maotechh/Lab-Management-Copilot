/* Module 3: Workflows & Ledger History (History/Undo, Loans/Returns, Teaching Checklists/Schedules, Purchasing). */

import { apiRequest, previewAndConfirm } from "./api.js";
import { can, canAny, store } from "./state.js";
import {
  $,
  closeModal,
  defaultFutureLocal,
  esc,
  fmtDate,
  fmtDelta,
  fmtQty,
  openModal,
  refreshIcons,
  showGlobalError,
  tableHtml,
  toast,
  toShanghaiIso,
} from "./utils.js";

const wfState = {
  mounted: false,
  activeTab: "",
  overview: { loans: [], schedules: [], purchases: [], templates: [] },
  itemsCache: [],
  preparePreview: null,
  prepareSelected: new Set(),
};

function getSubtabs() {
  const tabs = [];
  if (can("workflow:read")) {
    tabs.push({ id: "history", label: "库存操作流水" });
  }
  if (canAny("workflow:read", "stock:borrow", "stock:return")) {
    tabs.push({ id: "loans", label: "借用与归还" });
  }
  if (canAny("lesson:prepare", "lesson:schedule", "workflow:read")) {
    tabs.push({ id: "teaching", label: "清单核对与排课" });
  }
  if (canAny("purchase:request", "purchase:receive", "workflow:read")) {
    tabs.push({ id: "purchasing", label: "采购与到货" });
  }
  return tabs;
}

export function mountWorkflowsView() {
  if (wfState.mounted) return;
  const root = $("#view-workflows");
  if (!root) return;
  root.innerHTML = `
    <div class="page-intro">
      <span class="eyebrow">业务与台账</span>
      <h2>业务单据与操作流水</h2>
      <p>查询与冲正库存操作记录，办理仪器耗材借还、课程实验清单排课预留及采购到货验收。</p>
    </div>
    <div id="wfSubtabs" class="subtabs"></div>
    <div id="wfTabContent"></div>
  `;
  $("#wfSubtabs", root).addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-wf-tab]");
    if (!btn) return;
    wfState.activeTab = btn.dataset.wfTab;
    void refreshWorkflowsView();
  });
  wfState.mounted = true;
}

export async function refreshWorkflowsView() {
  mountWorkflowsView();
  const tabs = getSubtabs();
  const subtabsEl = $("#wfSubtabs");
  const contentEl = $("#wfTabContent");
  if (!subtabsEl || !contentEl) return;

  if (!tabs.length) {
    subtabsEl.innerHTML = "";
    contentEl.innerHTML = `<div class="surface"><p class="muted">当前账号未开通业务单据与流水查询权限。</p></div>`;
    return;
  }

  if (!tabs.some((t) => t.id === wfState.activeTab)) {
    wfState.activeTab = tabs[0].id;
  }

  subtabsEl.innerHTML = tabs
    .map(
      (t) =>
        `<button type="button" class="subtab-btn ${t.id === wfState.activeTab ? "active" : ""}" data-wf-tab="${t.id}">${esc(t.label)}</button>`
    )
    .join("");

  if (wfState.activeTab === "history") {
    await renderHistoryTab(contentEl);
  } else if (wfState.activeTab === "loans") {
    await renderLoansTab(contentEl);
  } else if (wfState.activeTab === "teaching") {
    await renderTeachingTab(contentEl);
  } else if (wfState.activeTab === "purchasing") {
    await renderPurchasingTab(contentEl);
  }
  refreshIcons();
}

async function ensureItemsCache() {
  if (wfState.itemsCache.length || !can("inventory:read")) return wfState.itemsCache;
  const res = await apiRequest("/api/items/search?limit=500");
  wfState.itemsCache = res.rows || [];
  return wfState.itemsCache;
}

// 1. 操作流水与冲正撤销
async function renderHistoryTab(container) {
  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>库存操作历史流水</h2>
          <p class="muted small-text" style="margin:2px 0 0">记录每一次经过确认的入库、消耗、借还、清点与冲正撤销记录。</p>
        </div>
        ${can("data:export") ? '<button type="button" id="wfExportHistoryBtn" class="secondary"><i data-lucide="download" class="icon-sm"></i><span>导出流水 Excel</span></button>' : ""}
      </div>

      <form id="wfHistoryFilterForm" class="filter-bar">
        <input id="wfHistQ" class="search-grow" type="search" placeholder="耗材名称、位置或备注关键词…">
        <input id="wfHistActor" type="text" placeholder="操作人姓名" style="width:130px">
        <select id="wfHistAction">
          <option value="">全部动作</option>
          <option value="inbound">常规入库</option>
          <option value="consume">消耗出库</option>
          <option value="borrow">借出</option>
          <option value="return">归还</option>
          <option value="count">实物清点</option>
          <option value="adjust">数量修正</option>
          <option value="transfer_out">跨柜转移</option>
          <option value="undo">冲正撤销</option>
        </select>
        <input id="wfHistFrom" type="date" aria-label="起始日期">
        <input id="wfHistTo" type="date" aria-label="截止日期">
        <button type="submit" class="primary">筛选</button>
      </form>

      <div id="wfHistoryTableBox">正在加载流水…</div>
    </div>
  `;

  const loadRows = async () => {
    const params = new URLSearchParams({ limit: "80" });
    const q = $("#wfHistQ", container)?.value.trim();
    const actor = $("#wfHistActor", container)?.value.trim();
    const action = $("#wfHistAction", container)?.value;
    const fromDate = $("#wfHistFrom", container)?.value;
    const toDate = $("#wfHistTo", container)?.value;
    if (q) params.set("q", q);
    if (actor) params.set("actor", actor);
    if (action) params.set("action", action);
    if (fromDate) params.set("from_date", fromDate);
    if (toDate) params.set("to_date", toDate);

    try {
      const res = await apiRequest(`/api/transactions?${params.toString()}`);
      const rows = res.rows || [];
      const tableBox = $("#wfHistoryTableBox", container);
      tableBox.innerHTML = tableHtml(
        ["时间", "操作人", "动作", "耗材与位置", "数量变动", "操作后余量", "备注 / 操作"],
        rows.map((r) => {
          const allowUndo =
            r.can_undo &&
            (can("history:undo") ||
              (can("history:undo_own") &&
                r.actor_user_id != null &&
                Number(r.actor_user_id) === Number(store.user?.id) &&
                ["inbound", "consume"].includes(r.action)));

          return [
            fmtDate(r.created_at),
            esc(r.actor || "—"),
            `<span class="badge">${esc(r.action_label || r.action)}</span>`,
            `<strong>${esc(r.item_name)}</strong> ${esc(r.spec || "")}<div class="muted small-text">${esc([r.category, r.lab, r.location_code].filter(Boolean).join(" · "))}</div>`,
            `<strong>${fmtDelta(r.delta_quantity, r.unit)}</strong>`,
            fmtQty(r.quantity_after, r.unit),
            `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
               <span class="small-text muted">${esc(r.note || "—")}</span>
               ${allowUndo ? `<button type="button" class="btn-xs secondary" data-undo-event="${r.id}" data-undo-ver="${r.version}">撤销</button>` : r.undone_by ? '<span class="badge">已撤销</span>' : ""}
             </div>`,
          ];
        }),
        "暂无符合条件的历史操作记录"
      );
    } catch (err) {
      $("#wfHistoryTableBox", container).innerHTML = `<p class="notice danger">${esc(err.message)}</p>`;
    }
  };

  $("#wfHistoryFilterForm", container).onsubmit = (ev) => {
    ev.preventDefault();
    void loadRows();
  };

  const exportBtn = $("#wfExportHistoryBtn", container);
  if (exportBtn) {
    exportBtn.onclick = () => {
      const params = new URLSearchParams();
      for (const [key, sel] of [
        ["q", "#wfHistQ"],
        ["actor", "#wfHistActor"],
        ["action", "#wfHistAction"],
        ["from_date", "#wfHistFrom"],
        ["to_date", "#wfHistTo"],
      ]) {
        const val = $(sel, container)?.value.trim();
        if (val) params.set(key, val);
      }
      const qs = params.toString();
      globalThis.location.href = `/api/export/history${qs ? "?" + qs : ""}`;
    };
  }

  container.onclick = async (ev) => {
    const btn = ev.target.closest("[data-undo-event]");
    if (!btn) return;
    const eventId = Number(btn.dataset.undoEvent);
    const ver = Number(btn.dataset.undoVer || 0);
    await previewAndConfirm(
      "undo",
      { version: ver },
      {
        title: `冲正撤销记录 #${eventId}`,
        customPath: `/api/transactions/${eventId}/undo`,
      }
    );
    await loadRows();
  };

  await loadRows();
}

// 2. 借用与归还
async function renderLoansTab(container) {
  let loans = [];
  if (can("workflow:read")) {
    const wf = await apiRequest("/api/workflows");
    wfState.overview = wf;
    loans = wf.loans || [];
  }

  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>借用与归还登记</h2>
          <p class="muted small-text" style="margin:2px 0 0">管理借出中的仪器与耗材，支持部分归还及待清洗/送修/破损登记。</p>
        </div>
        <label class="inline-check"><input type="checkbox" id="wfOverdueOnlyCheck">只看逾期未还</label>
      </div>
      <div id="wfLoansTableBox"></div>
    </div>
  `;

  const renderTable = () => {
    const overdueOnly = Boolean($("#wfOverdueOnlyCheck", container)?.checked);
    const nowIso = new Date().toISOString();
    const filtered = loans.filter((l) => {
      const isOpen = Number(l.outstanding || 0) > 0;
      const isOverdue = isOpen && l.due_at && l.due_at < nowIso;
      return overdueOnly ? isOverdue : true;
    });

    $("#wfLoansTableBox", container).innerHTML = can("workflow:read")
      ? tableHtml(
          ["单号", "耗材与来源", "借用人与去向", "借出 / 未归还", "预计归还", "状态", "操作"],
          filtered.map((l) => {
            const isOpen = Number(l.outstanding || 0) > 0;
            const isOverdue = isOpen && l.due_at && l.due_at < nowIso;
            return [
              `#${l.id}`,
              `<strong>${esc(l.item?.item_name || "—")}</strong> ${esc(l.item?.spec || "")}<div class="muted small-text">${esc([l.item?.lab, l.item?.location_code].filter(Boolean).join(" · "))}</div>`,
              `${esc(l.borrower)}<div class="muted small-text">${esc(l.purpose)} · ${esc(l.destination)}</div>`,
              `${fmtQty(l.quantity, l.item?.unit)} / <strong>${fmtQty(l.outstanding, l.item?.unit)}</strong>`,
              fmtDate(l.due_at),
              isOverdue
                ? '<span class="badge danger">已逾期未还</span>'
                : isOpen
                ? '<span class="badge warn">在借中</span>'
                : '<span class="badge ok">已结清</span>',
              isOpen && can("stock:return")
                ? `<button type="button" class="btn-xs primary" data-return-loan="${l.id}">办理归还</button>`
                : "—",
            ];
          }),
          "暂无借用记录（新建借出可在「库存与出入库」行内点击借出）"
        )
      : `<p class="muted">当前账号可登记借还，查看全局借单需开通「查看业务单据与流水（workflow:read）」权限。</p>`;
  };

  $("#wfOverdueOnlyCheck", container).onchange = renderTable;
  renderTable();

  container.onclick = (ev) => {
    const btn = ev.target.closest("[data-return-loan]");
    if (!btn) return;
    const loan = loans.find((l) => Number(l.id) === Number(btn.dataset.returnLoan));
    if (loan) openReturnLoanModal(loan, () => renderLoansTab(container));
  };
}

function openReturnLoanModal(loan, onDone) {
  const eyebrow = $("#stockActionEyebrow");
  const title = $("#stockActionTitle");
  const body = $("#stockActionFormBody");
  const errEl = $("#stockActionError");
  const form = $("#stockActionForm");
  if (!body || !form) return;

  eyebrow.textContent = `借单 #${loan.id} · 借用人：${loan.borrower}`;
  title.textContent = `办理归还：${loan.item?.item_name || ""}`;
  errEl.hidden = true;

  body.innerHTML = `
    <div class="form-grid">
      <label class="field-block">
        <span>本次归还数量（未还 ${esc(loan.outstanding)} ${esc(loan.item?.unit || "")}）</span>
        <input type="number" name="quantity" min="0.0001" max="${esc(loan.outstanding)}" step="any" value="${esc(loan.outstanding)}" required autofocus>
      </label>
      <label class="field-block">
        <span>归还后物品状态</span>
        <select name="return_state" required>
          <option value="ready">完好可用（直接恢复可用库存）</option>
          <option value="cleaning">待清洗</option>
          <option value="repair">需维修</option>
          <option value="damaged">破损报废（核减总拥有量）</option>
          <option value="lost">遗失核销（核减总拥有量）</option>
        </select>
      </label>
      <label class="field-block" style="grid-column:1/-1">
        <span>归还说明（选填）</span>
        <input type="text" name="note" placeholder="完好归还或破损说明">
      </label>
    </div>
  `;

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    errEl.hidden = true;
    const btn = $("#stockActionSubmitBtn");
    btn.disabled = true;
    try {
      const fd = new FormData(form);
      closeModal("stockActionDialog");
      const res = await previewAndConfirm(
        "stock",
        {
          item_id: loan.item_id,
          version: loan.item?.version,
          action: "return",
          loan_id: loan.id,
          quantity: String(fd.get("quantity") || "").trim(),
          unit: loan.item?.unit,
          return_state: String(fd.get("return_state") || "ready"),
          note: String(fd.get("note") || "").trim() || undefined,
        },
        { title: `归还登记：${loan.item?.item_name}` }
      );
      if (!res.cancelled && onDone) await onDone();
    } catch (err) {
      openModal("stockActionDialog");
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      btn.disabled = false;
    }
  };

  openModal("stockActionDialog");
}

// 3. 教学实验清单核对与排课预留
async function renderTeachingTab(container) {
  let schedules = [];
  if (can("workflow:read")) {
    const wf = await apiRequest("/api/workflows");
    wfState.overview = wf;
    schedules = wf.schedules || [];
  }
  const items = can("lesson:schedule") ? await ensureItemsCache() : [];

  container.innerHTML = `
    ${
      can("lesson:prepare")
        ? `<div class="surface">
            <div class="surface-header">
              <div>
                <h2>课程实验清单上传核对与扣减</h2>
                <p class="muted small-text" style="margin:2px 0 0">上传 Excel 实验耗材清单自动匹配库存、核算缺口并勾选扣减课堂消耗。</p>
              </div>
            </div>
            <form id="wfPrepareUploadForm" class="filter-bar">
              <input type="file" id="wfPrepFile" accept=".xlsx,.xls" required>
              <input type="text" id="wfPrepCourse" placeholder="课程名称（如：普通化学实验）">
              <input type="text" id="wfPrepCat" placeholder="限定科目（选填）" style="width:130px">
              <input type="text" id="wfPrepLab" placeholder="限定房间（选填）" style="width:120px">
              <button type="submit" class="primary">解析并比对库存</button>
              <button type="button" id="wfPrepConsumeBtn" class="success-outline" disabled>扣减已勾选条目</button>
              ${can("data:export") ? '<button type="button" id="wfPrepExportBtn" class="secondary" disabled>导出核对表</button>' : ""}
            </form>
            <div id="wfPrepareResultBox"></div>
          </div>`
        : ""
    }

    ${
      can("lesson:schedule")
        ? `<div class="surface">
            <div class="surface-header">
              <h2>新建实验排课库存预留</h2>
            </div>
            <form id="wfScheduleForm" class="form-grid">
              <label class="field-block"><span>实验名称</span><input name="name" placeholder="例如：酸碱滴定" required></label>
              <label class="field-block"><span>所属课程</span><input name="course" placeholder="例如：分析化学实验" required></label>
              <label class="field-block"><span>实验场地</span><input name="venue" placeholder="例如：305 实验室" required></label>
              <label class="field-block"><span>开始时间</span><input type="datetime-local" name="starts_at" value="${defaultFutureLocal(1)}" required></label>
              <label class="field-block"><span>结束时间</span><input type="datetime-local" name="ends_at" value="${defaultFutureLocal(2)}" required></label>
              <label class="field-block"><span>选择预留耗材</span>
                <select name="item_id" required>
                  <option value="">请选择耗材</option>
                  ${items.slice(0, 300).map((it) => `<option value="${it.id}">${esc(it.item_name)} ${esc(it.spec || "")} (${esc(it.lab || "")} ${esc(it.location_code || "")} · 可用 ${esc(it.available_quantity)}${esc(it.unit)})</option>`).join("")}
                </select>
              </label>
              <label class="field-block"><span>预留总数量</span><input type="number" name="quantity" min="0.0001" step="any" required></label>
              <label class="field-block"><span>取用方式</span><select name="action"><option value="consume">课堂消耗</option><option value="borrow">课后归还（借用）</option></select></label>
              <div style="display:flex;align-items:flex-end"><button type="submit" class="primary">预览实验预留</button></div>
            </form>
          </div>`
        : ""
    }

    ${
      can("workflow:read")
        ? `<div class="surface">
            <div class="surface-header"><h2>实验排课预留列表</h2></div>
            ${tableHtml(
              ["编号", "实验与课程", "场地", "时段", "状态", "操作"],
              schedules.map((s) => [
                `#${s.id}`,
                `<strong>${esc(s.name)}</strong><div class="muted small-text">${esc(s.course)}</div>`,
                esc(s.venue),
                `${fmtDate(s.starts_at)} ~ ${fmtDate(s.ends_at)}`,
                `<span class="badge ${s.status === "reserved" ? "primary" : ""}">${esc(s.status === "reserved" ? "已预留" : s.status === "executed" ? "已执行" : "已取消")}</span>`,
                s.status === "reserved" && can("lesson:schedule")
                  ? `<div class="row-actions">
                       <button type="button" class="btn-xs primary" data-exec-sched="${s.id}" data-sched-ver="${s.version}">执行领用</button>
                       <button type="button" class="btn-xs quiet" data-cancel-sched="${s.id}" data-sched-ver="${s.version}">取消</button>
                     </div>`
                  : "—",
              ]),
              "暂无实验排课预留记录"
            )}
          </div>`
        : ""
    }
  `;

  const prepForm = $("#wfPrepareUploadForm", container);
  if (prepForm) {
    prepForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const file = $("#wfPrepFile", container)?.files?.[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      fd.append("course", $("#wfPrepCourse", container)?.value.trim() || "");
      fd.append("category", $("#wfPrepCat", container)?.value.trim() || "");
      fd.append("lab", $("#wfPrepLab", container)?.value.trim() || "");
      try {
        const res = await apiRequest("/api/prepare/preview", { method: "POST", body: fd });
        wfState.preparePreview = res;
        wfState.prepareSelected = new Set(
          (res.rows || [])
            .filter((r) => Number(r.missing_quantity || 0) <= 0 && r.locations?.length)
            .map((r) => Number(r.row_number))
        );
        renderPreparePreviewTable(container);
      } catch (err) {
        showGlobalError(err.message);
      }
    };

    $("#wfPrepConsumeBtn", container).onclick = async () => {
      if (!wfState.preparePreview || !wfState.prepareSelected.size) return;
      const selected_rows = [...wfState.prepareSelected];
      const res = await previewAndConfirm(
        "prepare",
        {
          preview_id: wfState.preparePreview.preview_id,
          selected_rows,
        },
        { title: "扣减实验清单已选耗材", customPath: "/api/prepare/consume" }
      );
      if (!res.cancelled) {
        wfState.preparePreview = null;
        $("#wfPrepareResultBox", container).innerHTML = `<p class="notice ok">已完成所选实验清单耗材扣减。</p>`;
        $("#wfPrepConsumeBtn", container).disabled = true;
      }
    };

    const expBtn = $("#wfPrepExportBtn", container);
    if (expBtn) {
      expBtn.onclick = async () => {
        if (!wfState.preparePreview?.rows?.length) return;
        const resp = await apiRequest("/api/prepare/export", {
          method: "POST",
          json: { rows: wfState.preparePreview.rows },
        });
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "prepare.xlsx";
        a.click();
        URL.revokeObjectURL(url);
      };
    }
  }

  const schedForm = $("#wfScheduleForm", container);
  if (schedForm) {
    schedForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const fd = new FormData(schedForm);
      const itemId = Number(fd.get("item_id"));
      const item = items.find((i) => Number(i.id) === itemId);
      if (!item) return;
      try {
        const res = await previewAndConfirm(
          "schedule",
          {
            name: String(fd.get("name") || "").trim(),
            course: String(fd.get("course") || "").trim(),
            venue: String(fd.get("venue") || "").trim(),
            starts_at: toShanghaiIso(fd.get("starts_at")),
            ends_at: toShanghaiIso(fd.get("ends_at")),
            people: 30,
            group_size: 2,
            lines: [
              {
                item_id: item.id,
                action: String(fd.get("action") || "consume"),
                quantity: String(fd.get("quantity") || "").trim(),
                unit: item.unit,
                category: item.category || undefined,
                lab: item.lab || undefined,
                location_code: item.location_code || undefined,
              },
            ],
          },
          { title: "实验排课库存预留" }
        );
        if (!res.cancelled) {
          schedForm.reset();
          await renderTeachingTab(container);
        }
      } catch (err) {
        showGlobalError(err.message);
      }
    };
  }

  container.onclick = async (ev) => {
    const execBtn = ev.target.closest("[data-exec-sched]");
    if (execBtn) {
      const sid = Number(execBtn.dataset.execSched);
      const ver = Number(execBtn.dataset.schedVer);
      await previewAndConfirm(
        "execute_schedule",
        { schedule_id: sid, version: ver, borrower: store.user?.display_name || "授课教师" },
        { title: `执行实验排课 #${sid}` }
      );
      await renderTeachingTab(container);
      return;
    }
    const cancelBtn = ev.target.closest("[data-cancel-sched]");
    if (cancelBtn) {
      const sid = Number(cancelBtn.dataset.cancelSched);
      const ver = Number(cancelBtn.dataset.schedVer);
      await previewAndConfirm(
        "cancel_schedule",
        { schedule_id: sid, version: ver },
        { title: `取消实验排课 #${sid}` }
      );
      await renderTeachingTab(container);
    }
  };
}

function renderPreparePreviewTable(container) {
  const data = wfState.preparePreview;
  const box = $("#wfPrepareResultBox", container);
  if (!data || !box) return;
  const rows = data.rows || [];
  $("#wfPrepConsumeBtn", container).disabled = wfState.prepareSelected.size === 0;
  const expBtn = $("#wfPrepExportBtn", container);
  if (expBtn) expBtn.disabled = rows.length === 0;

  box.innerHTML = tableHtml(
    ["选择", "课程 / 实验", "耗材与规格", "需求量", "当前可用", "需采购缺口", "状态"],
    rows.map((r) => {
      const rn = Number(r.row_number);
      const checked = wfState.prepareSelected.has(rn);
      return [
        `<input type="checkbox" data-prep-sel="${rn}" ${checked ? "checked" : ""}>`,
        `${esc(r.course || "")} · ${esc(r.experiment || "")}`,
        `<strong>${esc(r.name)}</strong> ${esc(r.spec || "")}`,
        fmtQty(r.required_quantity, r.unit),
        fmtQty(r.available_quantity, r.inventory_unit || r.unit),
        Number(r.missing_quantity || 0) > 0
          ? `<span class="badge warn">${fmtQty(r.missing_quantity, r.purchase_unit || r.unit)}</span>`
          : "0",
        esc(r.status || ""),
      ];
    })
  );

  box.querySelectorAll("[data-prep-sel]").forEach((cb) => {
    cb.onchange = () => {
      const rn = Number(cb.dataset.prepSel);
      if (cb.checked) wfState.prepareSelected.add(rn);
      else wfState.prepareSelected.delete(rn);
      $("#wfPrepConsumeBtn", container).disabled = wfState.prepareSelected.size === 0;
    };
  });
}

// 4. 采购订单与到货验收
async function renderPurchasingTab(container) {
  let purchases = [];
  if (can("workflow:read")) {
    const wf = await apiRequest("/api/workflows");
    wfState.overview = wf;
    purchases = wf.purchases || [];
  }
  const items = can("purchase:request") ? await ensureItemsCache() : [];

  container.innerHTML = `
    ${
      can("purchase:request")
        ? `<div class="surface">
            <div class="surface-header"><h2>发起耗材采购订单</h2></div>
            <form id="wfPurchaseForm" class="form-grid">
              <label class="field-block"><span>选择已建档耗材</span>
                <select name="item_id" required>
                  <option value="">请选择耗材</option>
                  ${items.slice(0, 300).map((it) => `<option value="${it.id}">${esc(it.item_name)} ${esc(it.spec || "")} (${esc(it.lab || "")} ${esc(it.location_code || "")})</option>`).join("")}
                </select>
              </label>
              <label class="field-block"><span>订购数量</span><input type="number" name="quantity" min="0.0001" step="any" required></label>
              <label class="field-block"><span>采购负责人</span><input type="text" name="owner" value="${esc(store.user?.display_name || "")}" required></label>
              <label class="field-block"><span>预计到货时间</span><input type="datetime-local" name="expected_at" value="${defaultFutureLocal(7)}"></label>
              <label class="field-block"><span>说明备注</span><input type="text" name="note" placeholder="供应商或用途说明"></label>
              <div style="display:flex;align-items:flex-end"><button type="submit" class="primary">预览采购订单</button></div>
            </form>
          </div>`
        : ""
    }

    ${
      can("workflow:read")
        ? `<div class="surface">
            <div class="surface-header"><h2>采购订单与到货验收</h2></div>
            ${tableHtml(
              ["单号", "耗材与目标位置", "负责人", "订购 / 已到货", "预计到货", "状态", "操作"],
              purchases.map((p) => {
                const openOrder = ["draft", "ordered", "partial"].includes(p.status);
                const remaining = Math.max(0, Number(p.quantity || 0) - Number(p.received || 0));
                return [
                  `#${p.id}`,
                  `<strong>${esc(p.item?.item_name || p.item_name || "—")}</strong> ${esc(p.item?.spec || p.spec || "")}<div class="muted small-text">${esc([p.item?.lab, p.item?.location_code].filter(Boolean).join(" · "))}</div>`,
                  esc(p.actor || "—"),
                  `${fmtQty(p.quantity, p.item?.unit || p.unit)} / <strong>${fmtQty(p.received, p.item?.unit || p.unit)}</strong>`,
                  fmtDate(p.expected_at),
                  `<span class="badge ${p.status === "received" ? "ok" : p.status === "cancelled" ? "" : "primary"}">${esc(p.status)}</span>`,
                  openOrder
                    ? `<div class="row-actions">
                         ${can("purchase:receive") && p.item_id ? `<button type="button" class="btn-xs success-outline" data-recv-order="${p.id}" data-recv-rem="${remaining}">到货入库</button>` : ""}
                         ${can("purchase:request") ? `<button type="button" class="btn-xs quiet" data-cancel-order="${p.id}">取消</button>` : ""}
                       </div>`
                    : "—",
                ];
              }),
              "暂无采购订单记录"
            )}
          </div>`
        : ""
    }
  `;

  const purForm = $("#wfPurchaseForm", container);
  if (purForm) {
    purForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const fd = new FormData(purForm);
      const itemId = Number(fd.get("item_id"));
      const item = items.find((i) => Number(i.id) === itemId);
      if (!item) return;
      try {
        const res = await previewAndConfirm(
          "purchase",
          {
            action: "order",
            item_id: item.id,
            quantity: String(fd.get("quantity") || "").trim(),
            unit: item.unit,
            owner: String(fd.get("owner") || "").trim(),
            expected_at: fd.get("expected_at") ? toShanghaiIso(fd.get("expected_at")) : undefined,
            note: String(fd.get("note") || "").trim() || undefined,
          },
          { title: `登记采购：${item.item_name}` }
        );
        if (!res.cancelled) {
          purForm.reset();
          await renderPurchasingTab(container);
        }
      } catch (err) {
        showGlobalError(err.message);
      }
    };
  }

  container.onclick = async (ev) => {
    const recvBtn = ev.target.closest("[data-recv-order]");
    if (recvBtn) {
      const order = purchases.find((p) => Number(p.id) === Number(recvBtn.dataset.recvOrder));
      if (!order) return;
      const qty = globalThis.prompt(
        `请输入采购单 #${order.id}（${order.item?.item_name || order.item_name}）本次实际到货数量：`,
        String(recvBtn.dataset.recvRem || order.quantity)
      );
      if (!qty || !qty.trim()) return;
      await previewAndConfirm(
        "purchase",
        {
          action: "receive",
          order_id: order.id,
          item_id: order.item_id,
          quantity: qty.trim(),
        },
        { title: `采购到货验收 #${order.id}` }
      );
      await renderPurchasingTab(container);
      return;
    }

    const cancelBtn = ev.target.closest("[data-cancel-order]");
    if (cancelBtn) {
      const order = purchases.find((p) => Number(p.id) === Number(cancelBtn.dataset.cancelOrder));
      if (!order) return;
      await previewAndConfirm(
        "purchase",
        { action: "cancel", order_id: order.id, item_id: order.item_id },
        { title: `取消采购单 #${order.id}` }
      );
      await renderPurchasingTab(container);
    }
  };
}
