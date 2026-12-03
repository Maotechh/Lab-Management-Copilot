/* Unified API client and decoupled two-phase confirmation modal controller. */

import { emit } from "./state.js";
import {
  $,
  closeModal,
  getDeviceId,
  newRequestId,
  openModal,
  renderPlanPreviewHtml,
  toast,
} from "./utils.js";

export async function apiRequest(path, options = {}) {
  const {
    method = "GET",
    json = undefined,
    body = undefined,
    headers: rawHeaders = {},
    requestId = undefined,
    skipAuthRedirect = false,
    signal = undefined,
  } = options;

  const headers = new Headers(rawHeaders);
  headers.set("X-Device-ID", getDeviceId());
  if (requestId) {
    headers.set("X-Request-ID", requestId);
  }

  let finalBody = body;
  if (json !== undefined) {
    headers.set("Content-Type", "application/json");
    finalBody = JSON.stringify(json);
  }

  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: finalBody,
      credentials: "same-origin",
      signal,
    });
  } catch (err) {
    if (err?.name === "AbortError") throw err;
    throw new Error("网络连接中断，请检查校园网或 VPN 连接后重试");
  }

  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    let code = "";
    let missingPermissions = [];
    let refreshedPlan = null;
    try {
      const errDoc = await response.json();
      detail = errDoc.detail || detail;
      code = errDoc.code || "";
      missingPermissions = errDoc.missing_permissions || [];
      refreshedPlan = errDoc.refreshed_plan || null;
    } catch {
      try {
        const txt = await response.text();
        if (txt) detail = txt;
      } catch {
        // ignore
      }
    }

    if (response.status === 401 && !skipAuthRedirect && !path.startsWith("/api/auth/login")) {
      emit("auth:expired", { detail });
    }

    const error = new Error(detail);
    error.status = response.status;
    error.code = code;
    error.missingPermissions = missingPermissions;
    error.refreshedPlan = refreshedPlan;
    throw error;
  }

  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    return await response.json();
  }
  return response;
}

let activeConfirmResolver = null;

/**
 * Execute a form mutation via the server's two-phase preview + optimistic-lock confirmation,
 * presenting a standalone confirmation modal without polluting the AI chat sidebar.
 */
export async function previewAndConfirm(kind, payload, options = {}) {
  const {
    title = "核对本次业务变更",
    summary = "请核对以下变更前后的库存数量与业务资料，确认无误后执行。",
    customPath = null,
  } = options;

  const previewReqId = newRequestId();
  const targetPath = customPath || `/api/actions/${encodeURIComponent(kind)}`;
  const previewRes = await apiRequest(targetPath, {
    method: "POST",
    json: payload,
    requestId: previewReqId,
  });

  if (previewRes.status === "completed") {
    emit("data:mutated", { kind, result: previewRes.result });
    return { cancelled: false, result: previewRes.result };
  }

  if (previewRes.status !== "pending_confirmation" || !previewRes.task_id) {
    emit("data:mutated", { kind, result: previewRes });
    return { cancelled: false, result: previewRes };
  }

  return await runConfirmModalLoop(previewRes, { title, summary, kind });
}

function runConfirmModalLoop(initialPlan, { title, summary, kind }) {
  return new Promise((resolve) => {
    let currentTaskId = initialPlan.task_id;
    let currentPlanHash = initialPlan.plan_hash;
    let confirmReqId = newRequestId();
    let settled = false;

    const dlg = $("#confirmPlanDialog");
    const titleEl = $("#confirmPlanTitle");
    const summaryEl = $("#confirmPlanSummary");
    const diffBody = $("#confirmPlanDiffBody");
    const errEl = $("#confirmPlanError");
    const cancelBtn = $("#confirmPlanCancelBtn");
    const submitBtn = $("#confirmPlanSubmitBtn");

    titleEl.textContent = title;
    summaryEl.textContent = summary;
    diffBody.innerHTML = renderPlanPreviewHtml(initialPlan.preview);
    errEl.hidden = true;
    submitBtn.disabled = false;

    const cleanup = () => {
      cancelBtn.onclick = null;
      submitBtn.onclick = null;
      dlg.onclose = null;
      activeConfirmResolver = null;
    };

    const handleCancel = async () => {
      if (settled) return;
      settled = true;
      cleanup();
      closeModal("confirmPlanDialog");
      if (currentTaskId && currentPlanHash) {
        try {
          await apiRequest(`/api/chat/tasks/${currentTaskId}/cancel`, {
            method: "POST",
            json: { plan_hash: currentPlanHash },
            requestId: newRequestId(),
          });
        } catch {
          // Best-effort cleanup of unconfirmed preview
        }
      }
      resolve({ cancelled: true, result: null });
    };

    const handleConfirm = async () => {
      errEl.hidden = true;
      submitBtn.disabled = true;
      try {
        const res = await apiRequest(`/api/chat/tasks/${currentTaskId}/confirm`, {
          method: "POST",
          json: { request_id: confirmReqId, plan_hash: currentPlanHash },
          requestId: confirmReqId,
        });
        settled = true;
        cleanup();
        closeModal("confirmPlanDialog");
        toast("变更已确认生效");
        emit("data:mutated", { kind, result: res.result });
        resolve({ cancelled: false, result: res.result });
      } catch (err) {
        if (err.refreshedPlan && err.refreshedPlan.status === "pending_confirmation") {
          currentTaskId = err.refreshedPlan.task_id;
          currentPlanHash = err.refreshedPlan.plan_hash;
          confirmReqId = newRequestId();
          diffBody.innerHTML = renderPlanPreviewHtml(err.refreshedPlan.preview);
          errEl.textContent = "提示：相关库存刚刚发生变化，已为您更新最新预览，请重新核对后确认。";
          errEl.hidden = false;
          submitBtn.disabled = false;
          return;
        }
        confirmReqId = newRequestId();
        errEl.textContent = err.message || "确认失败";
        errEl.hidden = false;
        submitBtn.disabled = false;
      }
    };

    activeConfirmResolver = handleCancel;
    cancelBtn.onclick = handleCancel;
    submitBtn.onclick = handleConfirm;
    dlg.onclose = () => {
      if (!settled) void handleCancel();
    };

    openModal("confirmPlanDialog");
  });
}

export function abortOpenConfirmModal() {
  if (activeConfirmResolver) activeConfirmResolver();
}
