/* Shared formatting, DOM utilities, modals, and structured business preview rendering. */

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

export function newRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  return [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function getDeviceId() {
  let id = localStorage.getItem("lab-device");
  if (!id) {
    id = newRequestId();
    localStorage.setItem("lab-device", id);
  }
  return id;
}

export function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

export function fmtQty(value, unit = "") {
  if (value === null || value === undefined || value === "") return "0" + (unit ? " " + esc(unit) : "");
  const num = Number(value);
  const text = Number.isFinite(num)
    ? Number.isInteger(num)
      ? String(num)
      : String(Number(num.toFixed(4)))
    : String(value);
  return `${esc(text)}${unit ? " " + esc(unit) : ""}`;
}

export function fmtDelta(value, unit = "") {
  const num = Number(value || 0);
  const prefix = num > 0 ? "+" : "";
  return `${prefix}${fmtQty(value, unit)}`;
}

export function fmtDate(value) {
  if (!value) return "—";
  const raw = String(value).trim();
  const iso = /Z$|[+-]\d\d:\d\d$/.test(raw) ? raw : raw.replace(" ", "T") + "Z";
  const date = new Date(iso);
  if (Number.isNaN(date.valueOf())) return esc(raw);
  return esc(
    date.toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    })
  );
}

export function toShanghaiIso(localDatetimeValue) {
  const cleaned = String(localDatetimeValue || "").trim();
  if (!cleaned) throw new Error("请填写完整的日期与时间");
  const withZone = /Z$|[+-]\d\d:\d\d$/.test(cleaned) ? cleaned : `${cleaned}+08:00`;
  const parsed = new Date(withZone);
  if (Number.isNaN(parsed.valueOf())) throw new Error("日期时间格式无效");
  return parsed.toISOString();
}

export function defaultFutureLocal(daysAhead = 7) {
  const dt = new Date(Date.now() + daysAhead * 86400_000 + 8 * 3600_000);
  return dt.toISOString().slice(0, 16);
}

let toastTimer = null;
export function toast(message) {
  const el = $("#toast");
  if (!el) return;
  el.textContent = String(message || "");
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2800);
}

export function showGlobalError(message) {
  const banner = $("#globalErrorBanner");
  const text = $("#globalErrorText");
  if (!banner || !text) return;
  text.textContent = String(message || "操作失败");
  banner.hidden = false;
}

export function clearGlobalError() {
  const banner = $("#globalErrorBanner");
  if (banner) banner.hidden = true;
}

export function refreshIcons() {
  globalThis.lucide?.createIcons();
}

export function openModal(id) {
  const dlg = document.getElementById(id);
  if (dlg && !dlg.open) dlg.showModal();
  refreshIcons();
}

export function closeModal(id) {
  const dlg = document.getElementById(id);
  if (dlg && dlg.open) dlg.close();
}

export function tableHtml(headers, rows, emptyText = "暂无匹配记录") {
  const head = headers.map((h) => `<th>${esc(h)}</th>`).join("");
  const body = rows.length
    ? rows
        .map(
          (cells) =>
            `<tr>${cells
              .map((cell, idx) => `<td data-label="${esc(headers[idx] || "")}">${cell ?? ""}</td>`)
              .join("")}</tr>`
        )
        .join("")
    : `<tr><td colspan="${headers.length}"><div class="empty-state">${esc(emptyText)}</div></td></tr>`;
  return `<div class="table-wrap responsive-cards"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

const KIND_LABELS = {
  stock: "单品库存变更",
  bulk: "批量库存变更",
  mixed: "组合业务变更",
  purchase: "采购单操作",
  procurement: "新耗材采购需求",
  schedule: "实验排课预留",
  execute_schedule: "执行实验安排",
  cancel_schedule: "取消实验安排",
  template: "保存课程模板",
  preparation: "创建实验准备任务",
  preparation_update: "更新实验准备任务",
  prepare: "按实验清单扣减库存",
  import: "导入库存表格",
  save_reference: "保存历史参考表",
  remove_reference: "移除历史参考表",
  create_item: "新建耗材建档",
  metadata: "修改耗材资料",
  archive_item: "停用耗材档案",
  restore_item: "恢复已停用耗材",
  transfer: "跨位置转移库存",
  location_details: "更新柜位说明/照片",
  archive_location: "停用柜位",
  alert: "处理低库存提醒",
  undo: "冲正撤销历史流水",
  undo_batch: "批量撤回表格上传",
};

const ACTION_VALUE_LABELS = {
  inbound: "常规入库",
  consume: "消耗出库",
  borrow: "借出登记",
  return: "归还登记",
  count: "实物清点",
  adjust: "数量修正",
  state: "状态流转",
  threshold: "修改预警阈值",
  ready: "可用就绪",
  cleaning: "待清洗",
  repair: "维修中",
  quarantine: "待核对",
  damaged: "破损报废",
  lost: "遗失核销",
  order: "直接订购",
  draft: "采购草案",
  place: "确认下单",
  receive: "到货验收",
  cancel: "取消单据",
};

const FIELD_LABELS = {
  action: "动作",
  quantity: "数量",
  unit: "单位",
  note: "备注说明",
  borrower: "借用人",
  purpose: "用途",
  destination: "目标地点",
  due_at: "预计归还时间",
  loan_id: "关联借单编号",
  return_state: "归还状态",
  from_state: "原状态",
  to_state: "目标状态",
  threshold: "预警阈值",
  item_name: "耗材名称",
  spec: "规格",
  brand: "品牌",
  category: "所属科目",
  lab: "实验室房间",
  location_code: "柜位编号",
  target_lab: "目标实验室",
  target_location: "目标柜位",
  owner: "采购负责人",
  expected_at: "预计到货时间",
  course: "课程名称",
  name: "名称",
  venue: "实验场地",
  starts_at: "开始时间",
  ends_at: "结束时间",
  people: "学生人数",
  group_size: "每组人数",
  description: "柜位说明",
  event_id: "原流水编号",
  batch_id: "上传批次编号",
};

function renderValueText(val) {
  if (val === null || val === undefined || val === "") return "—";
  if (typeof val === "boolean") return val ? "是" : "否";
  if (typeof val === "string") {
    if (ACTION_VALUE_LABELS[val]) return esc(ACTION_VALUE_LABELS[val]);
    if (/^\d{4}-\d{2}-\d{2}T/.test(val)) return fmtDate(val);
    return esc(val);
  }
  if (Array.isArray(val)) {
    return `${val.length} 项条目`;
  }
  if (typeof val === "object") {
    return esc(JSON.stringify(val));
  }
  return esc(String(val));
}

export function renderPlanPreviewHtml(preview) {
  if (!preview) return '<p class="muted">暂无预览内容</p>';
  const changes = preview.changes || [];
  const op = preview.operation || {};
  const kindLabel = KIND_LABELS[op.kind] || op.kind || "业务变更";

  let html = `<div class="summary-strip"><strong>操作类型：${esc(kindLabel)}</strong><span class="small-text">确认执行时将自动校验最新库存版本号</span></div>`;

  if (changes.length) {
    html += tableHtml(
      ["耗材与规格", "房间与柜位", "变更前可用", "执行后可用", "变更前总量", "执行后总量"],
      changes.map((c) => [
        `<strong>${esc(c.item_name)}</strong>${c.spec ? ` <span class="muted">${esc(c.spec)}</span>` : ""}`,
        esc([c.category, c.lab, c.location_code].filter(Boolean).join(" · ") || "—"),
        fmtQty(c.before?.available_quantity ?? "新建立", c.unit),
        `<strong>${fmtQty(c.after?.available_quantity ?? "已停用", c.unit)}</strong>`,
        fmtQty(c.before?.owned_quantity ?? "新建立", c.unit),
        fmtQty(c.after?.owned_quantity ?? "已停用", c.unit),
      ])
    );
  }

  const details = op.details || {};
  const detailPairs = Object.entries(details).filter(
    ([k, v]) =>
      !["version", "item_versions", "item_id", "preview_id", "photo_attachment_id"].includes(k) &&
      v !== null &&
      v !== undefined &&
      v !== ""
  );

  if (detailPairs.length) {
    html += `<div class="kv-grid" style="margin-top:12px">${detailPairs
      .slice(0, 10)
      .map(
        ([k, v]) =>
          `<div class="kv-box"><span>${esc(FIELD_LABELS[k] || k)}</span><strong style="font-size:13.5px">${renderValueText(v)}</strong></div>`
      )
      .join("")}</div>`;
  }

  return html;
}
