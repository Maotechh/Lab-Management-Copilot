/* Module 1: Inventory Search & Inline Quick Inbound/Outbound Workbench (Default Landing View). */

import { apiRequest, previewAndConfirm } from "./api.js";
import { can, store } from "./state.js";
import {
  $,
  closeModal,
  defaultFutureLocal,
  esc,
  fmtDelta,
  fmtQty,
  openModal,
  refreshIcons,
  showGlobalError,
  tableHtml,
  toShanghaiIso,
} from "./utils.js";

const invState = {
  mounted: false,
  rows: [],
  rowCount: 0,
  locationCount: 0,
  quantityByUnit: {},
  offset: 0,
  hasMore: false,
  loading: false,
  locationsDetailsMap: new Map(),
};

export function mountInventoryView() {
  if (invState.mounted) return;
  const root = $("#view-inventory");
  if (!root) return;

  root.innerHTML = `
    <div id="invMetricsRow" class="metrics-row"></div>

    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>库存查询与日常出入库</h2>
          <p class="muted small-text" style="margin:2px 0 0">支持耗材名称、别名、规格或柜位检索；点击行内按钮即可快速登记入库或消耗出库。</p>
        </div>
        <div class="row-actions" id="invTopActions"></div>
      </div>

      <form id="invFilterForm" class="filter-bar">
        <input id="invQueryInput" class="search-grow" type="search" placeholder="输入耗材名称、规格（如 100mL 烧杯）或柜位编号…">
        <select id="invRoomSelect" aria-label="实验室房间"><option value="">全部房间</option></select>
        <select id="invCategorySelect" aria-label="所属科目"><option value="">全部科目</option></select>
        <label class="inline-check"><input type="checkbox" id="invLowStockCheck">只看预警</label>
        <label class="inline-check"><input type="checkbox" id="invNoThresholdCheck">未设阈值</label>
        <button type="submit" class="primary">
          <i data-lucide="search" class="icon-sm" aria-hidden="true"></i>
          <span>查询</span>
        </button>
        <button type="button" id="invResetBtn" class="quiet">重置</button>
      </form>

      <details id="invTimeDetails" style="margin-bottom:12px">
        <summary class="small-text muted" style="cursor:pointer">高级筛选：按实验排课时间段核算可用量 / 查看历史参考位置</summary>
        <div class="form-grid" style="margin-top:10px">
          <label class="field-block">
            <span>实验开始时间（上海时间）</span>
            <input type="datetime-local" id="invStartAt">
          </label>
          <label class="field-block">
            <span>实验结束时间（上海时间）</span>
            <input type="datetime-local" id="invEndAt">
          </label>
          <div style="display:flex;align-items:flex-end;gap:8px">
            <button type="button" id="invApplyTimeBtn" class="secondary">应用时段</button>
            <button type="button" id="invLoadRefBtn" class="quiet">查询历史参考位置</button>
          </div>
        </div>
        <div id="invRefBox" style="margin-top:8px" hidden></div>
      </details>

      <div id="invSummaryStrip" class="summary-strip">正在加载库存列表…</div>
      <div id="invTableContainer"></div>
      <div style="margin-top:14px;text-align:center">
        <button type="button" id="invLoadMoreBtn" class="secondary" hidden>加载更多耗材记录</button>
      </div>
    </div>
  `;

  $("#invFilterForm", root).addEventListener("submit", (ev) => {
    ev.preventDefault();
    void searchInventory(false);
  });

  $("#invRoomSelect", root).addEventListener("change", () => void searchInventory(false));
  $("#invCategorySelect", root).addEventListener("change", () => void searchInventory(false));
  $("#invLowStockCheck", root).addEventListener("change", () => void searchInventory(false));
  $("#invNoThresholdCheck", root).addEventListener("change", () => void searchInventory(false));
  $("#invApplyTimeBtn", root).addEventListener("click", () => void searchInventory(false));

  $("#invResetBtn", root).addEventListener("click", () => {
    $("#invQueryInput", root).value = "";
    $("#invRoomSelect", root).value = "";
    $("#invCategorySelect", root).value = "";
    $("#invLowStockCheck", root).checked = false;
    $("#invNoThresholdCheck", root).checked = false;
    $("#invStartAt", root).value = "";
    $("#invEndAt", root).value = "";
    $("#invRefBox", root).hidden = true;
    void searchInventory(false);
  });

  $("#invLoadMoreBtn", root).addEventListener("click", () => void searchInventory(true));
  $("#invLoadRefBtn", root).addEventListener("click", () => void loadReferencePositions());

  $("#invTableContainer", root).addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-inv-action]");
    if (!btn) return;
    const itemId = Number(btn.dataset.itemId);
    const row = invState.rows.find((r) => Number(r.id) === itemId);
    if (!row) return;
    const action = btn.dataset.invAction;
    if (action === "detail") {
      void openItemDetailModal(row);
    } else {
      openQuickStockModal(row, action);
    }
  });

  invState.mounted = true;
}

export function applyLowStockFilterAndLoad() {
  mountInventoryView();
  const check = $("#invLowStockCheck");
  if (check) check.checked = true;
  return refreshInventoryView();
}

function renderTopActions() {
  const wrap = $("#invTopActions");
  if (!wrap) return;
  const buttons = [];
  if (can("catalog:write")) {
    buttons.push(
      `<button type="button" id="invCreateItemBtn" class="primary"><i data-lucide="plus" class="icon-sm"></i><span>新建耗材</span></button>`
    );
  }
  if (can("data:export")) {
    buttons.push(
      `<button type="button" id="invExportBtn" class="secondary"><i data-lucide="download" class="icon-sm"></i><span>导出 Excel</span></button>`
    );
  }
  wrap.innerHTML = buttons.join("");

  const createBtn = $("#invCreateItemBtn", wrap);
  if (createBtn) {
    createBtn.onclick = () => openCreateItemModal();
  }
  const exportBtn = $("#invExportBtn", wrap);
  if (exportBtn) {
    exportBtn.onclick = () => {
      const params = new URLSearchParams();
      const q = $("#invQueryInput")?.value.trim() || "";
      const lab = $("#invRoomSelect")?.value || "";
      const cat = $("#invCategorySelect")?.value || "";
      if (q) params.set("q", q);
      if (lab) params.set("lab", lab);
      if (cat) params.set("category", cat);
      const qs = params.toString();
      globalThis.location.href = `/api/export/inventory${qs ? "?" + qs : ""}`;
    };
  }
  refreshIcons();
}

export async function refreshInventoryView() {
  if (!can("inventory:read")) return;
  mountInventoryView();
  renderTopActions();

  try {
    const [statsData, roomsData] = await Promise.all([
      apiRequest("/api/stats"),
      apiRequest("/api/rooms"),
    ]);
    store.stats = statsData;
    store.rooms = roomsData.rooms || [];
    store.categories = roomsData.categories || [];
    renderMetrics(statsData, roomsData);
    populateFilterOptions(roomsData);
    updateHeaderAlertBadge(statsData.low_stock_count || 0);
    await searchInventory(false);
  } catch (err) {
    showGlobalError(err.message || "加载库存数据失败");
  }
}

export function updateHeaderAlertBadge(lowCount) {
  const btn = $("#lowStockQuickBtn");
  const txt = $("#lowStockQuickCount");
  if (!btn || !txt) return;
  if (lowCount > 0 && can("inventory:read")) {
    txt.textContent = `${lowCount} 项低库存预警`;
    btn.hidden = false;
  } else {
    btn.hidden = true;
  }
}

function renderMetrics(stats, roomsData) {
  const row = $("#invMetricsRow");
  if (!row) return;
  const lowCount = Number(stats.low_stock_count || 0);
  row.innerHTML = `
    <div class="metric-card clickable" id="metricAllCard" title="点击显示全部耗材">
      <div>
        <span>在库耗材档案</span>
        <strong>${esc(stats.item_count ?? 0)}</strong>
      </div>
      <span class="badge primary">点击看全部</span>
    </div>
    <div class="metric-card clickable" id="metricLowCard" title="点击筛选低库存预警耗材">
      <div>
        <span>低库存预警条目</span>
        <strong style="color:${lowCount > 0 ? "var(--warn)" : "inherit"}">${esc(lowCount)}</strong>
      </div>
      <span class="badge ${lowCount > 0 ? "warn" : "ok"}">${lowCount > 0 ? "点击筛选" : "全部充足"}</span>
    </div>
    <div class="metric-card">
      <div>
        <span>覆盖房间 / 科目</span>
        <strong>${esc((roomsData.rooms || []).length)} 间 / ${esc((roomsData.categories || []).length)} 类</strong>
      </div>
      <span class="badge">实时账本</span>
    </div>
  `;

  $("#metricAllCard", row).onclick = () => {
    $("#invLowStockCheck").checked = false;
    $("#invNoThresholdCheck").checked = false;
    void searchInventory(false);
  };
  $("#metricLowCard", row).onclick = () => {
    $("#invLowStockCheck").checked = true;
    void searchInventory(false);
  };
}

function populateFilterOptions(roomsData) {
  const roomSel = $("#invRoomSelect");
  const catSel = $("#invCategorySelect");
  if (roomSel) {
    const prevRoom = roomSel.value;
    roomSel.innerHTML =
      `<option value="">全部房间</option>` +
      (roomsData.rooms || [])
        .map((r) => `<option value="${esc(r)}">${esc(r)} 房间</option>`)
        .join("");
    if ([...roomSel.options].some((o) => o.value === prevRoom)) roomSel.value = prevRoom;
  }
  if (catSel) {
    const prevCat = catSel.value;
    catSel.innerHTML =
      `<option value="">全部科目</option>` +
      (roomsData.categories || [])
        .map((c) => `<option value="${esc(c)}">${esc(c)}</option>`)
        .join("");
    if ([...catSel.options].some((o) => o.value === prevCat)) catSel.value = prevCat;
  }
}

async function searchInventory(append = false) {
  if (invState.loading) return;
  invState.loading = true;
  try {
    if (!append) invState.offset = 0;
    const params = new URLSearchParams();
    params.set("q", $("#invQueryInput")?.value.trim() || "");
    params.set("lab", $("#invRoomSelect")?.value || "");
    params.set("category", $("#invCategorySelect")?.value || "");
    params.set("low_stock", String(Boolean($("#invLowStockCheck")?.checked)));
    params.set("missing_threshold", String(Boolean($("#invNoThresholdCheck")?.checked)));
    params.set("limit", "60");
    params.set("offset", String(invState.offset));

    const startVal = $("#invStartAt")?.value || "";
    const endVal = $("#invEndAt")?.value || "";
    if (startVal || endVal) {
      if (!startVal || !endVal) throw new Error("按时段核算可用量时，请同时填写开始与结束时间");
      params.set("starts_at", toShanghaiIso(startVal));
      params.set("ends_at", toShanghaiIso(endVal));
    }

    const data = await apiRequest(`/api/items/search?${params.toString()}`);
    invState.rows = append ? [...invState.rows, ...(data.rows || [])] : data.rows || [];
    invState.offset = Number(data.offset || 0) + Number(data.displayed_count || 0);
    invState.rowCount = Number(data.row_count || 0);
    invState.locationCount = Number(data.location_count || 0);
    invState.quantityByUnit = data.quantity_by_unit || {};
    invState.hasMore = Boolean(data.has_more);

    renderInventorySummary();
    renderInventoryTable();
  } catch (err) {
    showGlobalError(err.message || "查询失败");
  } finally {
    invState.loading = false;
  }
}

function renderInventorySummary() {
  const strip = $("#invSummaryStrip");
  if (!strip) return;
  if (!invState.rowCount) {
    strip.innerHTML = `<span>未找到匹配的耗材记录，请尝试缩短关键词或切换房间/科目筛选。</span>`;
    return;
  }
  const unitSummary = Object.entries(invState.quantityByUnit)
    .filter(([u]) => u)
    .slice(0, 6)
    .map(([u, qty]) => fmtQty(qty, u))
    .join("、");
  strip.innerHTML = `
    <span>共匹配 <strong>${invState.rowCount}</strong> 条记录（分布在 ${invState.locationCount} 个柜位），当前已展示 ${invState.rows.length} 条。</span>
    ${unitSummary ? `<span class="small-text">可用量小计：${unitSummary}</span>` : ""}
  `;
}

function renderInventoryTable() {
  const container = $("#invTableContainer");
  const moreBtn = $("#invLoadMoreBtn");
  if (!container) return;

  const headers = ["科目", "房间与柜位", "耗材名称与规格", "可用与库存明细", "预警状态", "操作"];
  const tableRows = invState.rows.map((row) => {
    const aliases =
      row.aliases && row.aliases.length
        ? `<div class="muted small-text">别名：${row.aliases.slice(0, 3).map(esc).join("、")}</div>`
        : "";
    const specText = row.spec ? `<span class="badge">${esc(row.spec)}</span>` : "";

    const secondaryStates = [];
    if (Number(row.borrowed_quantity || 0) > 0) secondaryStates.push(`借出 ${esc(row.borrowed_quantity)}`);
    if (Number(row.reserved_quantity || 0) > 0) secondaryStates.push(`预留 ${esc(row.reserved_quantity)}`);
    if (Number(row.cleaning || 0) > 0) secondaryStates.push(`待洗 ${esc(row.cleaning)}`);
    if (Number(row.repair || 0) > 0) secondaryStates.push(`维修 ${esc(row.repair)}`);
    if (Number(row.quarantine || 0) > 0) secondaryStates.push(`隔离 ${esc(row.quarantine)}`);

    const statusBadge = row.review_reason
      ? `<span class="badge danger">${esc(row.review_reason)}</span>`
      : Number(row.threshold || 0) <= 0
      ? `<span class="badge">未设阈值</span>`
      : row.low_stock
      ? `<span class="badge warn">低于阈值 (${fmtQty(row.threshold_text ?? row.threshold, row.unit)})</span>`
      : `<span class="badge ok">充足 (阈值 ${fmtQty(row.threshold_text ?? row.threshold, row.unit)})</span>`;

    const latestNote = row.latest_transaction
      ? `<div class="muted small-text" style="margin-top:3px">最近：${esc(row.latest_transaction.action_label)} ${fmtDelta(row.latest_transaction.delta_quantity, row.unit)}</div>`
      : "";

    const actions = [];
    if (row.review_reason) {
      if (can("stock:adjust")) {
        actions.push(
          `<button type="button" class="btn-xs warn-outline" data-inv-action="count" data-item-id="${row.id}">实物清点</button>`
        );
      }
    } else {
      if (can("stock:inbound")) {
        actions.push(
          `<button type="button" class="btn-xs success-outline" data-inv-action="inbound" data-item-id="${row.id}">+ 入库</button>`
        );
      }
      if (can("stock:consume")) {
        actions.push(
          `<button type="button" class="btn-xs primary-soft-btn" data-inv-action="consume" data-item-id="${row.id}">- 出库</button>`
        );
      }
      if (can("stock:borrow")) {
        actions.push(
          `<button type="button" class="btn-xs secondary" data-inv-action="borrow" data-item-id="${row.id}">借出</button>`
        );
      }
    }
    actions.push(
      `<button type="button" class="btn-xs quiet" data-inv-action="detail" data-item-id="${row.id}">详情</button>`
    );

    return [
      esc(row.category || "未分类"),
      `<strong>${esc(row.physical_room || row.lab || "—")}</strong> · ${esc(row.location_code || "—")}
       <div class="muted small-text">${esc(row.count_status || "")}${row.shared_location_quantity ? " · 多柜合计" : ""}</div>`,
      `<div><button type="button" class="item-title-btn" data-inv-action="detail" data-item-id="${row.id}">${esc(row.item_name)}</button> ${specText}</div>${aliases}`,
      `<div class="qty-primary">可用 ${fmtQty(row.available_quantity, row.unit)}</div>
       <div class="muted small-text">总拥有 ${fmtQty(row.owned_quantity, row.unit)}${secondaryStates.length ? " · " + secondaryStates.join(" / ") : ""}</div>`,
      `${statusBadge}${latestNote}`,
      `<div class="row-actions">${actions.join("")}</div>`,
    ];
  });

  container.innerHTML = tableHtml(headers, tableRows, "没有找到符合筛选条件的耗材");
  if (moreBtn) moreBtn.hidden = !invState.hasMore;
  refreshIcons();
}

async function loadReferencePositions() {
  const box = $("#invRefBox");
  if (!box) return;
  box.hidden = false;
  box.innerHTML = `<p class="muted small-text">正在读取历史参考表位置…</p>`;
  try {
    const params = new URLSearchParams({
      q: $("#invQueryInput")?.value.trim() || "",
      lab: $("#invRoomSelect")?.value || "",
      category: $("#invCategorySelect")?.value || "",
    });
    const res = await apiRequest(`/api/reference-positions?${params.toString()}`);
    const rows = res.rows || [];
    box.innerHTML = rows.length
      ? tableHtml(
          ["科目", "耗材", "规格", "参考房间与柜位", "实盘状态", "原始表来源"],
          rows.map((r) => [
            esc(r.category || "—"),
            esc(r.item_name),
            esc(r.spec || "—"),
            esc(`${r.lab || ""} ${r.location_code || ""}`.trim() || "—"),
            r.counted ? '<span class="badge ok">已实盘</span>' : '<span class="badge warn">待实盘核对</span>',
            esc(`${r.filename || ""} 第 ${r.source_row || "?"} 行`),
          ])
        )
      : `<p class="muted small-text">无匹配的历史参考位置记录。</p>`;
  } catch (err) {
    box.innerHTML = `<p class="notice danger">${esc(err.message)}</p>`;
  }
}

export function openQuickStockModal(item, actionType) {
  const eyebrow = $("#stockActionEyebrow");
  const title = $("#stockActionTitle");
  const body = $("#stockActionFormBody");
  const errEl = $("#stockActionError");
  const form = $("#stockActionForm");
  if (!body || !form) return;

  errEl.hidden = true;
  const metaHeader = `
    <div class="summary-strip" style="margin-bottom:14px">
      <div>
        <strong>${esc(item.item_name)}</strong> ${item.spec ? `<span class="muted">(${esc(item.spec)})</span>` : ""}
        <div class="small-text muted">位置：${esc([item.category, item.lab, item.location_code].filter(Boolean).join(" · "))}</div>
      </div>
      <div style="text-align:right">
        <span class="badge primary">当前可用：${fmtQty(item.available_quantity, item.unit)}</span>
      </div>
    </div>
  `;

  const titles = {
    inbound: ["日常入库登记", `入库：${item.item_name}`],
    consume: ["日常消耗出库", `消耗出库：${item.item_name}`],
    borrow: ["耗材/仪器借出", `登记借出：${item.item_name}`],
    count: ["实物清点校准", `实物清点：${item.item_name}`],
    adjust: ["库存数量修正", `数量修正：${item.item_name}`],
    state: ["库存状态转换", `状态转换：${item.item_name}`],
    transfer: ["跨房间/柜位转移", `转移库存：${item.item_name}`],
    threshold: ["低库存预警设置", `预警阈值：${item.item_name}`],
    metadata: ["编辑耗材档案", `修改资料：${item.item_name}`],
  };
  const [eyebrowText, titleText] = titles[actionType] || ["库存变更", item.item_name];
  eyebrow.textContent = eyebrowText;
  title.textContent = titleText;

  if (actionType === "inbound" || actionType === "consume") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-stack">
        <label class="field-block">
          <span>${actionType === "inbound" ? "本次入库数量" : "本次出库/消耗数量"}（单位：${esc(item.unit)}）</span>
          <input type="number" name="quantity" min="0.0001" step="any" inputmode="decimal" placeholder="请输入正数数量" required autofocus>
        </label>
        <label class="field-block">
          <span>备注说明（选填，如实验名称或领用用途）</span>
          <input type="text" name="note" maxlength="300" placeholder="${actionType === "inbound" ? "例如：新到货补充入库" : "例如：有机化学实验领用"}">
        </label>
      </div>
    `;
  } else if (actionType === "borrow") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-grid">
        <label class="field-block">
          <span>借出数量（${esc(item.unit)}）</span>
          <input type="number" name="quantity" min="0.0001" step="any" inputmode="decimal" required autofocus>
        </label>
        <label class="field-block">
          <span>借用人姓名</span>
          <input type="text" name="borrower" value="${esc(store.user?.display_name || "")}" required>
        </label>
        <label class="field-block">
          <span>借用用途 / 课程</span>
          <input type="text" name="purpose" placeholder="例如：分析化学实验" required>
        </label>
        <label class="field-block">
          <span>使用地点 / 目标房间</span>
          <input type="text" name="destination" placeholder="例如：305 实验室" required>
        </label>
        <label class="field-block">
          <span>预计归还时间（上海时间）</span>
          <input type="datetime-local" name="due_at" value="${defaultFutureLocal(7)}" required>
        </label>
        <label class="field-block">
          <span>补充备注（选填）</span>
          <input type="text" name="note" maxlength="200">
        </label>
      </div>
    `;
  } else if (actionType === "count" || actionType === "adjust") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-stack">
        <label class="field-block">
          <span>本柜实盘清点后实际可用数量（${esc(item.unit)}）</span>
          <input type="number" name="quantity" min="0" step="any" inputmode="decimal" value="${esc(item.ready_quantity ?? item.quantity ?? 0)}" required autofocus>
        </label>
        <label class="field-block">
          <span>清点或修正原因（必填）</span>
          <input type="text" name="note" maxlength="300" placeholder="例如：期末开柜实物清点核准" required>
        </label>
      </div>
    `;
  } else if (actionType === "state") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-grid">
        <label class="field-block">
          <span>原库存状态</span>
          <select name="from_state" required>
            <option value="ready">可用就绪 (${esc(item.ready_quantity || "0")})</option>
            <option value="cleaning">待清洗 (${esc(item.cleaning || "0")})</option>
            <option value="repair">维修中 (${esc(item.repair || "0")})</option>
            <option value="quarantine">待核对 (${esc(item.quarantine || "0")})</option>
          </select>
        </label>
        <label class="field-block">
          <span>目标状态</span>
          <select name="to_state" required>
            <option value="cleaning">待清洗</option>
            <option value="ready">可用就绪（清洗/修复完毕）</option>
            <option value="repair">送修</option>
            <option value="damaged">破损报废（核减总拥有量）</option>
            <option value="lost">遗失核销（核减总拥有量）</option>
          </select>
        </label>
        <label class="field-block">
          <span>转换数量（${esc(item.unit)}）</span>
          <input type="number" name="quantity" min="0.0001" step="any" inputmode="decimal" required>
        </label>
        <label class="field-block">
          <span>说明备注</span>
          <input type="text" name="note" placeholder="状态变更说明">
        </label>
      </div>
    `;
  } else if (actionType === "transfer") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-grid">
        <label class="field-block">
          <span>转移数量（${esc(item.unit)}）</span>
          <input type="number" name="quantity" min="0.0001" step="any" inputmode="decimal" required>
        </label>
        <label class="field-block">
          <span>转移来源状态</span>
          <select name="state">
            <option value="ready">可用就绪 (${esc(item.ready_quantity || "0")})</option>
            <option value="cleaning">待清洗 (${esc(item.cleaning || "0")})</option>
          </select>
        </label>
        <label class="field-block">
          <span>目标实验室房间</span>
          <input type="text" name="target_lab" value="${esc(item.lab || "")}" required>
        </label>
        <label class="field-block">
          <span>目标柜位编号</span>
          <input type="text" name="target_location" placeholder="例如：B2" required>
        </label>
        <label class="field-block">
          <span>转移说明</span>
          <input type="text" name="note" placeholder="跨柜调拨备注">
        </label>
      </div>
    `;
  } else if (actionType === "threshold") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-stack">
        <label class="field-block">
          <span>低库存预警阈值（${esc(item.unit)}，设为 0 关闭预警）</span>
          <input type="number" name="threshold" min="0" step="any" inputmode="decimal" value="${esc(item.threshold_text ?? item.threshold ?? 0)}" required autofocus>
        </label>
      </div>
    `;
  } else if (actionType === "metadata") {
    body.innerHTML = `
      ${metaHeader}
      <div class="form-grid">
        <label class="field-block">
          <span>耗材名称</span>
          <input type="text" name="item_name" value="${esc(item.item_name)}" required>
        </label>
        <label class="field-block">
          <span>规格型号</span>
          <input type="text" name="spec" value="${esc(item.spec || "")}">
        </label>
        <label class="field-block">
          <span>品牌</span>
          <input type="text" name="brand" value="${esc(item.brand || "")}">
        </label>
        <label class="field-block">
          <span>所属科目</span>
          <input type="text" name="category" value="${esc(item.category || "")}">
        </label>
        <label class="field-block">
          <span>实验室房间</span>
          <input type="text" name="lab" value="${esc(item.lab || "")}" required>
        </label>
        <label class="field-block">
          <span>柜位编号</span>
          <input type="text" name="location_code" value="${esc(item.location_code || "")}" required>
        </label>
        <label class="field-block">
          <span>使用属性</span>
          <select name="usage_type">
            <option value="unclassified" ${item.usage_type === "unclassified" ? "selected" : ""}>未分类</option>
            <option value="consumable" ${item.usage_type === "consumable" ? "selected" : ""}>一次性消耗品</option>
            <option value="reusable" ${item.usage_type === "reusable" ? "selected" : ""}>可循环借还仪器</option>
          </select>
        </label>
        <label class="field-block">
          <span>备注信息</span>
          <input type="text" name="remark" value="${esc(item.remark || "")}">
        </label>
      </div>
    `;
  }

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    errEl.hidden = true;
    const submitBtn = $("#stockActionSubmitBtn");
    submitBtn.disabled = true;
    try {
      const fd = new FormData(form);
      let kind = "stock";
      let payload = {};
      let customPath = null;

      if (actionType === "inbound" || actionType === "consume") {
        payload = {
          item_id: item.id,
          version: item.version,
          action: actionType,
          quantity: String(fd.get("quantity") || "").trim(),
          unit: item.unit,
          category: item.category || undefined,
          lab: item.lab || undefined,
          location_code: item.location_code || undefined,
          note: String(fd.get("note") || "").trim() || undefined,
        };
      } else if (actionType === "borrow") {
        payload = {
          item_id: item.id,
          version: item.version,
          action: "borrow",
          quantity: String(fd.get("quantity") || "").trim(),
          unit: item.unit,
          category: item.category || undefined,
          lab: item.lab || undefined,
          location_code: item.location_code || undefined,
          borrower: String(fd.get("borrower") || "").trim(),
          purpose: String(fd.get("purpose") || "").trim(),
          destination: String(fd.get("destination") || "").trim(),
          due_at: toShanghaiIso(fd.get("due_at")),
          note: String(fd.get("note") || "").trim() || undefined,
        };
      } else if (actionType === "count" || actionType === "adjust") {
        payload = {
          item_id: item.id,
          version: item.version,
          action: actionType,
          quantity: String(fd.get("quantity") || "").trim(),
          unit: item.unit,
          note: String(fd.get("note") || "").trim(),
        };
      } else if (actionType === "state") {
        payload = {
          item_id: item.id,
          version: item.version,
          action: "state",
          from_state: String(fd.get("from_state") || ""),
          to_state: String(fd.get("to_state") || ""),
          quantity: String(fd.get("quantity") || "").trim(),
          unit: item.unit,
          note: String(fd.get("note") || "").trim() || undefined,
        };
      } else if (actionType === "transfer") {
        kind = "transfer";
        payload = {
          item_id: item.id,
          version: item.version,
          state: String(fd.get("state") || "ready"),
          quantity: String(fd.get("quantity") || "").trim(),
          target_lab: String(fd.get("target_lab") || "").trim(),
          target_location: String(fd.get("target_location") || "").trim(),
          note: String(fd.get("note") || "").trim() || undefined,
        };
      } else if (actionType === "threshold") {
        customPath = `/api/items/${item.id}/threshold`;
        payload = {
          threshold: String(fd.get("threshold") || "0").trim(),
          version: item.version,
        };
      } else if (actionType === "metadata") {
        kind = "metadata";
        payload = {
          item_id: item.id,
          version: item.version,
          item_name: String(fd.get("item_name") || "").trim(),
          spec: String(fd.get("spec") || "").trim(),
          brand: String(fd.get("brand") || "").trim(),
          category: String(fd.get("category") || "").trim(),
          lab: String(fd.get("lab") || "").trim(),
          location_code: String(fd.get("location_code") || "").trim(),
          usage_type: String(fd.get("usage_type") || "unclassified"),
          remark: String(fd.get("remark") || "").trim(),
        };
      }

      closeModal("stockActionDialog");
      closeModal("itemDetailDialog");
      await previewAndConfirm(kind, payload, {
        title: titleText,
        customPath,
      });
    } catch (err) {
      openModal("stockActionDialog");
      errEl.textContent = err.message || "生成预览失败";
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  };

  openModal("stockActionDialog");
}

function openCreateItemModal() {
  const eyebrow = $("#stockActionEyebrow");
  const title = $("#stockActionTitle");
  const body = $("#stockActionFormBody");
  const errEl = $("#stockActionError");
  const form = $("#stockActionForm");
  if (!body || !form) return;

  eyebrow.textContent = "新增耗材档案";
  title.textContent = "新建耗材建档";
  errEl.hidden = true;

  body.innerHTML = `
    <p class="muted small-text" style="margin:0 0 12px">新建耗材初始库存为 0，建档确认后可立即在行内点击「+ 入库」登记实有数量。</p>
    <div class="form-grid">
      <label class="field-block">
        <span>耗材名称（必填）</span>
        <input type="text" name="item_name" placeholder="例如：无水乙醇" required autofocus>
      </label>
      <label class="field-block">
        <span>规格型号</span>
        <input type="text" name="spec" placeholder="例如：500mL / AR">
      </label>
      <label class="field-block">
        <span>计量单位（必填）</span>
        <input type="text" name="unit" value="个" required>
      </label>
      <label class="field-block">
        <span>所属科目</span>
        <input type="text" name="category" placeholder="例如：有机化学">
      </label>
      <label class="field-block">
        <span>实验室房间（必填）</span>
        <input type="text" name="lab" placeholder="例如：307" required>
      </label>
      <label class="field-block">
        <span>具体柜位编号（必填）</span>
        <input type="text" name="location_code" placeholder="例如：A1" required>
      </label>
      <label class="field-block">
        <span>低库存预警阈值</span>
        <input type="number" name="threshold" min="0" step="any" value="0">
      </label>
      <label class="field-block">
        <span>品牌 / 备注</span>
        <input type="text" name="remark" placeholder="选填">
      </label>
    </div>
  `;

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    errEl.hidden = true;
    const submitBtn = $("#stockActionSubmitBtn");
    submitBtn.disabled = true;
    try {
      const fd = new FormData(form);
      const payload = {
        item_name: String(fd.get("item_name") || "").trim(),
        spec: String(fd.get("spec") || "").trim() || undefined,
        unit: String(fd.get("unit") || "").trim(),
        category: String(fd.get("category") || "").trim() || undefined,
        lab: String(fd.get("lab") || "").trim(),
        location_code: String(fd.get("location_code") || "").trim(),
        threshold: String(fd.get("threshold") || "0").trim(),
        remark: String(fd.get("remark") || "").trim() || undefined,
      };
      closeModal("stockActionDialog");
      await previewAndConfirm("create_item", payload, { title: `新建耗材：${payload.item_name}` });
    } catch (err) {
      openModal("stockActionDialog");
      errEl.textContent = err.message || "建档预览失败";
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  };

  openModal("stockActionDialog");
}

async function openItemDetailModal(summaryRow) {
  const title = $("#itemDetailTitle");
  const eyebrow = $("#itemDetailEyebrow");
  const body = $("#itemDetailBody");
  if (!body) return;

  eyebrow.textContent = [summaryRow.category || "未分科目", summaryRow.lab, summaryRow.location_code]
    .filter(Boolean)
    .join(" · ");
  title.textContent = `${summaryRow.item_name}${summaryRow.spec ? ` (${summaryRow.spec})` : ""}`;
  body.innerHTML = `<p class="muted">正在读取耗材完整状态…</p>`;
  openModal("itemDetailDialog");

  try {
    const [fullItem, locData] = await Promise.all([
      apiRequest(`/api/items/${summaryRow.id}`),
      apiRequest("/api/locations"),
    ]);
    const locMatch = (locData.rows || []).find(
      (l) => (l.lab || "") === (fullItem.lab || "") && (l.location_code || "") === (fullItem.location_code || "")
    );
    const locDetail = locMatch?.details || null;
    const conversions = Object.entries(fullItem.unit_conversions || {});

    const actionButtons = [];
    if (can("stock:inbound")) {
      actionButtons.push(`<button type="button" class="success-outline" data-detail-op="inbound">+ 登记入库</button>`);
    }
    if (can("stock:consume")) {
      actionButtons.push(`<button type="button" class="primary" data-detail-op="consume">- 消耗出库</button>`);
    }
    if (can("stock:borrow")) {
      actionButtons.push(`<button type="button" class="secondary" data-detail-op="borrow">登记借出</button>`);
    }
    if (can("stock:adjust")) {
      actionButtons.push(`<button type="button" class="secondary" data-detail-op="count">实物清点</button>`);
      actionButtons.push(`<button type="button" class="secondary" data-detail-op="state">状态流转</button>`);
    }
    if (can("location:write")) {
      actionButtons.push(`<button type="button" class="secondary" data-detail-op="transfer">跨柜转移</button>`);
    }
    if (can("alert:write")) {
      actionButtons.push(`<button type="button" class="secondary" data-detail-op="threshold">设预警阈值</button>`);
    }
    if (can("catalog:write")) {
      actionButtons.push(`<button type="button" class="secondary" data-detail-op="metadata">编辑资料</button>`);
      actionButtons.push(`<button type="button" class="danger-btn" data-detail-op="archive">停用耗材</button>`);
    }

    body.innerHTML = `
      ${fullItem.review_reason ? `<div class="notice danger">待实物清点原因：${esc(fullItem.review_reason)}</div>` : ""}
      <div class="kv-grid">
        <div class="kv-box"><span>当前可用量</span><strong>${fmtQty(fullItem.available_quantity, fullItem.unit)}</strong></div>
        <div class="kv-box"><span>总拥有量</span><strong>${fmtQty(fullItem.owned_quantity, fullItem.unit)}</strong></div>
        <div class="kv-box"><span>在库就绪</span><strong>${fmtQty(fullItem.ready_quantity, fullItem.unit)}</strong></div>
        <div class="kv-box"><span>已借出未还</span><strong>${fmtQty(fullItem.borrowed_quantity, fullItem.unit)}</strong></div>
        <div class="kv-box"><span>排课已预留</span><strong>${fmtQty(fullItem.reserved_quantity, fullItem.unit)}</strong></div>
        <div class="kv-box"><span>待清洗 / 维修 / 隔离</span><strong>${esc(fullItem.cleaning)} / ${esc(fullItem.repair)} / ${esc(fullItem.quarantine)}</strong></div>
      </div>

      <div class="summary-strip">
        <span>品牌：${esc(fullItem.brand || "未注明")} · 预警阈值：${fmtQty(fullItem.threshold_text, fullItem.unit)} · 备注：${esc(fullItem.remark || "无")}</span>
        ${conversions.length ? `<span class="small-text">换算：${conversions.map(([u, f]) => `1${esc(u)}=${esc(f)}${esc(fullItem.unit)}`).join("，")}</span>` : ""}
      </div>

      ${
        locDetail && (locDetail.description || locDetail.photo_path)
          ? `<div class="surface" style="padding:12px;margin-bottom:14px">
              <strong class="small-text">柜位说明：</strong>
              <span class="small-text muted">${esc(locDetail.description || "无文字说明")}</span>
              ${
                locDetail.photo_path
                  ? `<div style="margin-top:8px"><img src="/api/media/${encodeURIComponent(locDetail.photo_path.split("/").pop())}" alt="柜位实景照片" style="max-height:180px;border-radius:8px;border:1px solid var(--line)"></div>`
                  : ""
              }
            </div>`
          : ""
      }

      ${actionButtons.length ? `<div class="row-actions" style="padding-top:6px">${actionButtons.join("")}</div>` : ""}
    `;

    body.onclick = async (ev) => {
      const btn = ev.target.closest("[data-detail-op]");
      if (!btn) return;
      const op = btn.dataset.detailOp;
      if (op === "archive") {
        const reason = globalThis.prompt("请输入停用此条耗材记录的原因：", "耗材合并或不再使用");
        if (!reason || !reason.trim()) return;
        closeModal("itemDetailDialog");
        await previewAndConfirm(
          "archive_item",
          { item_id: fullItem.id, note: reason.trim() },
          { title: `停用耗材：${fullItem.item_name}` }
        );
      } else {
        openQuickStockModal({ ...summaryRow, ...fullItem }, op);
      }
    };
  } catch (err) {
    body.innerHTML = `<p class="notice danger">${esc(err.message || "读取详情失败")}</p>`;
  }
}
