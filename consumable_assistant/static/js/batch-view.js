/* Module 4: Batch Inventory Operations, Spreadsheet Stocktake/Import, Cabinet Moves, and Batch Rollback. */

import { apiRequest, previewAndConfirm } from "./api.js";
import { can, canAny } from "./state.js";
import {
  $,
  esc,
  fmtDate,
  fmtQty,
  newRequestId,
  refreshIcons,
  showGlobalError,
  tableHtml,
  toast,
} from "./utils.js";

const batchState = {
  mounted: false,
  activeTab: "",
  importPreview: null,
  multiRows: [],
  multiSelected: new Map(), // item_id -> quantity string
  locationPreview: null,
};

function getBatchSubtabs() {
  const tabs = [];
  if (canAny("import:add", "import:stocktake")) {
    tabs.push({ id: "sheet", label: "Excel/CSV 批量导入与实盘" });
  }
  if (canAny("stock:adjust", "stock:inbound", "stock:consume")) {
    tabs.push({ id: "multi", label: "勾选批量修改库存" });
  }
  if (can("location:write")) {
    tabs.push({ id: "locations", label: "柜位照片与整柜转移" });
  }
  if (canAny("history:undo", "import:add", "catalog:write")) {
    tabs.push({ id: "recovery", label: "上传批次撤回与停用恢复" });
  }
  return tabs;
}

export function mountBatchView() {
  if (batchState.mounted) return;
  const root = $("#view-batch");
  if (!root) return;
  root.innerHTML = `
    <div class="page-intro">
      <span class="eyebrow">库房与台账维护</span>
      <h2>批量库存与柜位维护</h2>
      <p>导入 Excel/CSV 实盘或新购表、多选批量修改库存、管理房间与柜位照片以及回滚上传批次。</p>
    </div>
    <div id="batchSubtabs" class="subtabs"></div>
    <div id="batchTabBody"></div>
  `;
  $("#batchSubtabs", root).addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-batch-tab]");
    if (!btn) return;
    batchState.activeTab = btn.dataset.batchTab;
    void refreshBatchView();
  });
  batchState.mounted = true;
}

export async function refreshBatchView() {
  mountBatchView();
  const tabs = getBatchSubtabs();
  const subEl = $("#batchSubtabs");
  const bodyEl = $("#batchTabBody");
  if (!subEl || !bodyEl) return;

  if (!tabs.length) {
    subEl.innerHTML = "";
    bodyEl.innerHTML = `<div class="surface"><p class="muted">当前账号未开通批量库存与柜位维护权限。</p></div>`;
    return;
  }

  if (!tabs.some((t) => t.id === batchState.activeTab)) {
    batchState.activeTab = tabs[0].id;
  }

  subEl.innerHTML = tabs
    .map(
      (t) =>
        `<button type="button" class="subtab-btn ${t.id === batchState.activeTab ? "active" : ""}" data-batch-tab="${t.id}">${esc(t.label)}</button>`
    )
    .join("");

  if (batchState.activeTab === "sheet") {
    renderSheetImportTab(bodyEl);
  } else if (batchState.activeTab === "multi") {
    await renderMultiBulkTab(bodyEl);
  } else if (batchState.activeTab === "locations") {
    await renderLocationsTab(bodyEl);
  } else if (batchState.activeTab === "recovery") {
    await renderRecoveryTab(bodyEl);
  }
  refreshIcons();
}

// 1. Excel / CSV 批量导入与实盘清点
function renderSheetImportTab(container) {
  const modeOptions = [];
  if (can("import:add")) {
    modeOptions.push(["add", "新购累加导入：表内数量累加至现有库存"]);
    modeOptions.push(["reference", "保存历史参考表：仅记录参考位置，不入账"]);
  }
  if (can("import:stocktake")) {
    modeOptions.push(["count", "部分实盘清点：仅将表内耗材校准为实盘数"]);
    modeOptions.push(["count_full", "整柜完全实盘：表外同科目本柜耗材自动归零"]);
  }

  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>上传 Excel / CSV 批量更新库存</h2>
          <p class="muted small-text" style="margin:2px 0 0">表格至少包含「耗材名称」与「数量」列，建议同时包含科目、实验室、位置、规格与单位。先解析预览，核对无误后再确认落库。</p>
        </div>
      </div>

      <form id="batchSheetForm" class="form-grid">
        <label class="field-block">
          <span>选择表格文件（.xlsx / .xls / .csv）</span>
          <input type="file" id="bsFile" accept=".xlsx,.xls,.csv" required>
        </label>
        <label class="field-block">
          <span>导入或清点模式</span>
          <select id="bsMode">
            ${modeOptions.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join("")}
          </select>
        </label>
        <label class="field-block">
          <span>所属科目（整柜实盘必填）</span>
          <input type="text" id="bsCategory" placeholder="例如：有机化学">
        </label>
        <label class="field-block">
          <span>所属实验室房间</span>
          <input type="text" id="bsLab" placeholder="例如：307">
        </label>
        <label class="field-block">
          <span>所属柜位编号</span>
          <input type="text" id="bsLocation" placeholder="例如：A1">
        </label>
        <div style="display:flex;align-items:flex-end;gap:10px">
          <label class="inline-check"><input type="checkbox" id="bsSumParts">同表同名多行按合计累加</label>
          <button type="submit" class="primary">1. 解析并生成表格预览</button>
        </div>
      </form>

      <div id="bsPreviewContainer"></div>
    </div>
  `;

  $("#batchSheetForm", container).onsubmit = async (ev) => {
    ev.preventDefault();
    const file = $("#bsFile", container)?.files?.[0];
    if (!file) return;
    const mode = $("#bsMode", container).value;
    const fd = new FormData();
    fd.append("file", file);
    fd.append("mode", mode);
    fd.append("category", $("#bsCategory", container).value.trim());
    fd.append("lab", $("#bsLab", container).value.trim());
    fd.append("location_code", $("#bsLocation", container).value.trim());
    fd.append("sum_parts", String($("#bsSumParts", container).checked));

    const previewBox = $("#bsPreviewContainer", container);
    previewBox.innerHTML = `<p class="muted">正在解析并校验表格数据…</p>`;
    try {
      const res = await apiRequest("/api/import/preview", { method: "POST", body: fd });
      batchState.importPreview = { ...res, isReference: mode === "reference" };
      renderSheetPreviewResult(previewBox);
    } catch (err) {
      previewBox.innerHTML = `<p class="notice danger">${esc(err.message)}</p>`;
    }
  };
}

function renderSheetPreviewResult(previewBox) {
  const data = batchState.importPreview;
  if (!data) return;
  const rows = data.rows || [];
  const errors = data.errors || [];
  const affected = data.affected || [];
  const canCommit = (rows.length > 0 || affected.length > 0) && errors.length === 0;

  previewBox.innerHTML = `
    <div class="summary-strip" style="margin-top:12px">
      <span>解析结果：共 <strong>${rows.length}</strong> 条有效行，<strong>${errors.length}</strong> 条需修正错误${data.duplicate_file ? "（检测到曾上传过相同摘要文件）" : ""}。</span>
      <div class="row-actions">
        ${data.duplicate_file ? '<label class="inline-check"><input type="checkbox" id="bsAllowDup">确认再次导入相同表格</label>' : ""}
        <input type="text" id="bsCommitNote" placeholder="本次批量登记说明（选填）" style="width:200px;min-height:32px">
        <button type="button" id="bsCommitBtn" class="primary" ${canCommit ? "" : "disabled"}>2. 生成二次确认计划</button>
      </div>
    </div>
    ${
      errors.length
        ? `<div class="notice danger">请先修正原表格中的以下问题后再重新上传：</div>` +
          tableHtml(
            ["工作表与行号", "错误原因"],
            errors.map((e) => [
              esc(`${e.source_sheet || ""} 第 ${e.source_row ?? e.row_number} 行`),
              esc(e.error),
            ])
          )
        : ""
    }
    ${
      rows.length
        ? tableHtml(
            ["来源行", "耗材与规格", "科目与位置", "当前数量", "表格数量", "处理方式"],
            rows.slice(0, 100).map((r) => [
              esc(`${r.source_sheet || ""} #${r.source_row ?? r.row_number}`),
              `<strong>${esc(r.item_name || r.name)}</strong> ${esc(r.spec || "")}`,
              esc([r.category, r.lab, r.location_code].filter(Boolean).join(" · ")),
              fmtQty(r.before ?? "—", r.unit),
              `<strong>${fmtQty(r.count_total ?? r.quantity, r.unit)}</strong>`,
              esc(!r.item_id ? "新建耗材并入账" : data.isReference ? "保存参考" : "更新库存"),
            ])
          )
        : ""
    }
  `;

  const commitBtn = $("#bsCommitBtn", previewBox);
  if (commitBtn) {
    commitBtn.onclick = async () => {
      const kind = data.isReference ? "save_reference" : "import";
      const payload = data.isReference
        ? { preview_id: data.preview_id }
        : {
            preview_id: data.preview_id,
            allow_duplicate: Boolean($("#bsAllowDup", previewBox)?.checked),
            note: $("#bsCommitNote", previewBox)?.value.trim() || undefined,
          };
      const res = await previewAndConfirm(kind, payload, { title: "确认导入库存表格" });
      if (!res.cancelled) {
        batchState.importPreview = null;
        previewBox.innerHTML = `<p class="notice ok">表格批量变更已确认生效！</p>`;
      }
    };
  }
}

// 2. 勾选式批量修改库存（支持管理员一次勾选多行执行清点/修正/出入库）
async function renderMultiBulkTab(container) {
  const actionChoices = [];
  if (can("stock:adjust")) {
    actionChoices.push(["count", "批量实盘清点（将选中项更新为所填实有数）"]);
    actionChoices.push(["adjust", "批量数量修正（直接校准选中项可用数）"]);
  }
  if (can("stock:inbound")) actionChoices.push(["inbound", "批量常规入库（增加所填数量）"]);
  if (can("stock:consume")) actionChoices.push(["consume", "批量消耗出库（扣减所填数量）"]);

  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>勾选多项耗材批量修改库存</h2>
          <p class="muted small-text" style="margin:2px 0 0">检索并勾选需要调整的多条耗材，填写各行目标数量后合并为一个原子事务预览并执行。</p>
        </div>
      </div>

      <form id="multiSearchForm" class="filter-bar">
        <input id="multiQ" class="search-grow" type="search" placeholder="按名称、房间或柜位筛选要批量修改的耗材…">
        <button type="submit" class="secondary">检索耗材</button>
      </form>

      <div class="filter-bar" style="background:var(--surface-soft);padding:10px 12px;border-radius:8px">
        <label class="inline-check" style="color:var(--text);font-weight:600">批量动作：
          <select id="multiActionSelect">
            ${actionChoices.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join("")}
          </select>
        </label>
        <input type="text" id="multiBatchNote" class="search-grow" placeholder="批量操作原因/备注（清点与修正必填）">
        <button type="button" id="multiSubmitBtn" class="primary">生成批量变更预览（已选 <span id="multiSelCount">0</span> 项）</button>
      </div>

      <div id="multiTableBox"></div>
    </div>
  `;

  const loadCandidates = async () => {
    const q = $("#multiQ", container)?.value.trim() || "";
    const res = await apiRequest(`/api/items/search?limit=100&q=${encodeURIComponent(q)}`);
    batchState.multiRows = res.rows || [];
    renderMultiTable(container);
  };

  $("#multiSearchForm", container).onsubmit = (ev) => {
    ev.preventDefault();
    void loadCandidates();
  };

  $("#multiSubmitBtn", container).onclick = async () => {
    if (!batchState.multiSelected.size) {
      toast("请先勾选至少一项耗材并填写数量");
      return;
    }
    const action = $("#multiActionSelect", container).value;
    const note = $("#multiBatchNote", container).value.trim();
    if (["count", "adjust"].includes(action) && !note) {
      toast("批量实盘清点或数量修正必须填写原因说明");
      return;
    }
    const operations = [];
    for (const [itemId, entry] of batchState.multiSelected.entries()) {
      operations.push({
        item_id: itemId,
        version: entry.item.version,
        action,
        quantity: String(entry.quantity).trim(),
        unit: entry.item.unit,
        category: entry.item.category || undefined,
        lab: entry.item.lab || undefined,
        location_code: entry.item.location_code || undefined,
        note: note || "批量库存操作",
      });
    }
    try {
      const res = await previewAndConfirm(
        "bulk",
        { operations },
        {
          title: `批量库存变更（共 ${operations.length} 项）`,
          customPath: "/api/transactions/commit_bulk",
        }
      );
      if (!res.cancelled) {
        batchState.multiSelected.clear();
        await loadCandidates();
      }
    } catch (err) {
      showGlobalError(err.message);
    }
  };

  await loadCandidates();
}

function renderMultiTable(container) {
  const box = $("#multiTableBox", container);
  const updateCount = () => {
    const c = $("#multiSelCount", container);
    if (c) c.textContent = String(batchState.multiSelected.size);
  };
  updateCount();

  box.innerHTML = tableHtml(
    ["勾选", "科目与位置", "耗材与规格", "当前可用", "本次操作数量"],
    batchState.multiRows.map((r) => {
      const saved = batchState.multiSelected.get(Number(r.id));
      return [
        `<input type="checkbox" data-multi-check="${r.id}" ${saved ? "checked" : ""}>`,
        esc([r.category, r.lab, r.location_code].filter(Boolean).join(" · ")),
        `<strong>${esc(r.item_name)}</strong> ${esc(r.spec || "")}`,
        fmtQty(r.available_quantity, r.unit),
        `<div style="display:flex;align-items:center;gap:6px">
           <input type="number" min="0" step="any" data-multi-qty="${r.id}" value="${esc(saved?.quantity ?? r.ready_quantity ?? 0)}" style="width:105px;min-height:30px">
           <span class="muted small-text">${esc(r.unit)}</span>
         </div>`,
      ];
    })
  );

  box.onchange = (ev) => {
    const cb = ev.target.closest("[data-multi-check]");
    const qtyInput = ev.target.closest("[data-multi-qty]");
    if (cb) {
      const id = Number(cb.dataset.multiCheck);
      const item = batchState.multiRows.find((x) => Number(x.id) === id);
      const qVal = box.querySelector(`[data-multi-qty="${id}"]`)?.value || "0";
      if (cb.checked && item) batchState.multiSelected.set(id, { item, quantity: qVal });
      else batchState.multiSelected.delete(id);
      updateCount();
    } else if (qtyInput) {
      const id = Number(qtyInput.dataset.multiQty);
      const item = batchState.multiRows.find((x) => Number(x.id) === id);
      const checkEl = box.querySelector(`[data-multi-check="${id}"]`);
      if (item) {
        if (checkEl) checkEl.checked = true;
        batchState.multiSelected.set(id, { item, quantity: qtyInput.value });
        updateCount();
      }
    }
  };
}

// 3. 柜位照片维护与整柜转移/停用
async function renderLocationsTab(container) {
  const locData = await apiRequest("/api/locations");
  const locations = locData.rows || [];

  container.innerHTML = `
    <div class="surface">
      <div class="surface-header">
        <div>
          <h2>整柜搬迁合并与停用位置</h2>
          <p class="muted small-text" style="margin:2px 0 0">选择现有房间与柜位，预览其中的耗材后可整柜迁移至新位置或停用旧柜位。</p>
        </div>
      </div>

      <div class="filter-bar">
        <select id="locSourceSelect" class="search-grow">
          <option value="">选择源房间与柜位…</option>
          ${locations
            .map(
              (l) =>
                `<option value="${esc(JSON.stringify({ lab: l.lab, location_code: l.location_code }))}">${esc(l.label)}（${l.item_count} 项耗材）</option>`
            )
            .join("")}
        </select>
        <button type="button" id="locPreviewBtn" class="secondary">查看柜内耗材</button>
      </div>

      <div class="filter-bar">
        <input type="text" id="locTargetLab" placeholder="目标实验室房间（迁移必填）">
        <input type="text" id="locTargetCode" placeholder="目标柜位编号（迁移必填）">
        <input type="text" id="locMoveNote" class="search-grow" placeholder="迁移或停用原因备注">
        <button type="button" id="locMoveBtn" class="primary" disabled>整柜迁移</button>
        <button type="button" id="locArchiveBtn" class="danger-btn" disabled>停用此柜位</button>
      </div>

      <div id="locPreviewBox"></div>
    </div>

    <div class="surface">
      <div class="surface-header"><h2>更新柜位文字说明与实景照片</h2></div>
      <form id="locPhotoForm" class="form-grid">
        <label class="field-block"><span>实验室房间</span><input name="lab" placeholder="例如：307" required></label>
        <label class="field-block"><span>柜位编号</span><input name="location_code" placeholder="例如：A1" required></label>
        <label class="field-block"><span>柜位文字说明</span><input name="description" placeholder="例如：靠窗通风橱下层酸碱柜"></label>
        <label class="field-block"><span>实景照片（选填）</span><input type="file" name="photo" accept="image/jpeg,image/png,image/webp"></label>
        <div style="display:flex;align-items:flex-end"><button type="submit" class="primary">预览并保存柜位资料</button></div>
      </form>
    </div>
  `;

  $("#locPreviewBtn", container).onclick = async () => {
    const raw = $("#locSourceSelect", container).value;
    if (!raw) return toast("请先选择源柜位");
    const parsed = JSON.parse(raw);
    const res = await apiRequest("/api/locations/preview", { method: "POST", json: parsed });
    batchState.locationPreview = res;
    const hasRows = Number(res.row_count || 0) > 0;
    $("#locMoveBtn", container).disabled = !hasRows;
    $("#locArchiveBtn", container).disabled = !hasRows;
    $("#locPreviewBox", container).innerHTML = tableHtml(
      ["耗材名称", "规格", "科目", "当前可用量"],
      (res.rows || []).map((r) => [
        `<strong>${esc(r.item_name)}</strong>`,
        esc(r.spec || "—"),
        esc(r.category || "—"),
        fmtQty(r.available_quantity ?? r.quantity, r.unit),
      ]),
      "该位置当前没有在用耗材"
    );
  };

  $("#locMoveBtn", container).onclick = async () => {
    const raw = $("#locSourceSelect", container).value;
    const target_lab = $("#locTargetLab", container).value.trim();
    const target_location = $("#locTargetCode", container).value.trim();
    if (!raw || !target_lab || !target_location) {
      return toast("请选择源位置并填写目标房间与目标柜位");
    }
    const src = JSON.parse(raw);
    await previewAndConfirm(
      "mixed",
      {
        source_lab: src.lab,
        source_location: src.location_code,
        target_lab,
        target_location,
        note: $("#locMoveNote", container).value.trim() || "整柜搬迁",
        confirmed: true,
      },
      { title: `整柜迁移：${src.lab} ${src.location_code} → ${target_lab} ${target_location}`, customPath: "/api/locations/move" }
    );
    await renderLocationsTab(container);
  };

  $("#locArchiveBtn", container).onclick = async () => {
    const raw = $("#locSourceSelect", container).value;
    if (!raw) return;
    const src = JSON.parse(raw);
    await previewAndConfirm(
      "archive_location",
      {
        source_lab: src.lab,
        source_location: src.location_code,
        confirmed: true,
        note: $("#locMoveNote", container).value.trim() || "柜位停用",
      },
      { title: `停用柜位：${src.lab} ${src.location_code}`, customPath: "/api/locations/delete" }
    );
    await renderLocationsTab(container);
  };

  $("#locPhotoForm", container).onsubmit = async (ev) => {
    ev.preventDefault();
    const form = ev.currentTarget;
    const fd = new FormData(form);
    const lab = String(fd.get("lab") || "").trim();
    const location_code = String(fd.get("location_code") || "").trim();
    const description = String(fd.get("description") || "").trim();
    const photo = form.querySelector('input[name="photo"]')?.files?.[0];

    try {
      if (photo) {
        const upFd = new FormData();
        upFd.append("file", photo);
        upFd.append("lab", lab);
        upFd.append("location_code", location_code);
        const plan = await apiRequest("/api/locations/photo", {
          method: "POST",
          body: upFd,
          requestId: newRequestId(),
        });
        if (plan.task_id) {
          const reqId = newRequestId();
          await apiRequest(`/api/chat/tasks/${plan.task_id}/confirm`, {
            method: "POST",
            json: { request_id: reqId, plan_hash: plan.plan_hash },
            requestId: reqId,
          });
          toast("柜位照片已更新");
        }
      }
      if (description) {
        const existing = locations.find((l) => l.lab === lab && l.location_code === location_code)?.details;
        await previewAndConfirm(
          "location_details",
          { lab, location_code, description, version: existing?.version || 0 },
          { title: `更新柜位说明：${lab} ${location_code}` }
        );
      }
      form.reset();
    } catch (err) {
      showGlobalError(err.message);
    }
  };
}

// 4. 上传批次撤回与已停用耗材恢复
async function renderRecoveryTab(container) {
  const [batchesRes, archivedRes] = await Promise.all([
    can("workflow:read") ? apiRequest("/api/uploads/batches") : Promise.resolve({ rows: [] }),
    can("workflow:read") ? apiRequest("/api/uploads/archived-items") : Promise.resolve({ rows: [] }),
  ]);

  container.innerHTML = `
    ${
      can("history:undo")
        ? `<div class="surface">
            <div class="surface-header"><h2>历次表格上传批次与回滚</h2></div>
            ${tableHtml(
              ["上传时间", "文件名", "模式", "操作"],
              (batchesRes.rows || []).map((b) => [
                fmtDate(b.created_at),
                esc(b.filename),
                esc(b.mode),
                b.tracked
                  ? `<button type="button" class="btn-xs secondary" data-inspect-batch="${esc(b.id)}">查看明细并撤回</button>`
                  : '<span class="muted small-text">初始种子数据</span>',
              ]),
              "暂无表格上传批次"
            )}
            <div id="batchDetailDrawer" style="margin-top:12px"></div>
          </div>`
        : ""
    }

    ${
      can("catalog:write")
        ? `<div class="surface">
            <div class="surface-header"><h2>已停用耗材档案恢复</h2></div>
            ${tableHtml(
              ["耗材名称", "规格", "原位置", "单位", "操作"],
              (archivedRes.rows || []).map((a) => [
                `<strong>${esc(a.item_name)}</strong>`,
                esc(a.spec || "—"),
                esc([a.category, a.lab, a.location_code].filter(Boolean).join(" · ")),
                esc(a.unit),
                `<button type="button" class="btn-xs primary" data-restore-item="${a.id}">恢复启用</button>`,
              ]),
              "当前没有已停用的耗材记录"
            )}
          </div>`
        : ""
    }
  `;

  container.onclick = async (ev) => {
    const inspectBtn = ev.target.closest("[data-inspect-batch]");
    if (inspectBtn) {
      const bid = inspectBtn.dataset.inspectBatch;
      const detail = await apiRequest(`/api/uploads/batches/${encodeURIComponent(bid)}`);
      const eligible = (detail.rows || []).filter((r) => r.status === "可撤销");
      const drawer = $("#batchDetailDrawer", container);
      drawer.innerHTML =
        tableHtml(
          ["选择", "耗材", "位置", "上传前", "上传后", "可撤回状态"],
          (detail.rows || []).map((r) => [
            r.status === "可撤销"
              ? `<input type="checkbox" data-undo-bitem="${r.item_id}" checked>`
              : "",
            esc(r.item_name),
            esc(`${r.lab || ""} ${r.location_code || ""}`),
            esc(r.before),
            esc(r.after),
            esc(r.status),
          ])
        ) +
        (eligible.length
          ? `<div style="margin-top:10px;text-align:right"><button type="button" class="danger-btn" id="doUndoBatchBtn">预览撤回已勾选条目</button></div>`
          : "");
      const doBtn = $("#doUndoBatchBtn", drawer);
      if (doBtn) {
        doBtn.onclick = async () => {
          const item_ids = [...drawer.querySelectorAll("[data-undo-bitem]:checked")].map((i) =>
            Number(i.dataset.undoBitem)
          );
          if (!item_ids.length) return toast("请勾选要撤回的条目");
          await previewAndConfirm(
            "undo_batch",
            { batch_id: bid, item_ids },
            { title: "批量撤回上传批次条目" }
          );
          await renderRecoveryTab(container);
        };
      }
      return;
    }

    const restoreBtn = ev.target.closest("[data-restore-item]");
    if (restoreBtn) {
      const id = Number(restoreBtn.dataset.restoreItem);
      const note = globalThis.prompt("请输入恢复启用该耗材的原因：", "重新启用耗材档案");
      if (!note || !note.trim()) return;
      await previewAndConfirm("restore_item", { item_id: id, note: note.trim() }, { title: "恢复已停用耗材" });
      await renderRecoveryTab(container);
    }
  };
}
