"""Human-readable summaries of AI agent tool calls, query filters, and returned results."""
from __future__ import annotations

from typing import Any

_WORKFLOW_KIND_LABELS: dict[str, str] = {
    "loans": "借用与归还记录",
    "schedules": "实验排课安排",
    "preparations": "课堂实验准备单",
    "purchases": "已建档耗材采购单",
    "procurement": "新耗材采购需求",
    "templates": "课程实验模板",
    "counts": "实物清点记录",
    "alerts": "低库存预警",
    "upload_batches": "表格上传批次",
    "upload_batch": "上传批次明细",
    "reference_files": "历史参考附件",
    "archived_items": "已停用耗材档案",
}

_IMPORT_MODE_LABELS: dict[str, str] = {
    "add": "新购累加导入",
    "count": "部分实盘核对",
    "count_full": "整柜表外归零实盘",
    "reference": "历史参考位置导入",
}

_STOCK_ACTION_LABELS: dict[str, str] = {
    "inbound": "常规入库",
    "consume": "消耗出库",
    "borrow": "登记借出",
    "return": "登记归还",
    "adjust": "数量修正",
    "count": "实物清点",
    "threshold": "设置预警阈值",
    "transfer": "跨柜转移",
    "state": "状态转换",
}

_BUSINESS_KIND_LABELS: dict[str, str] = {
    "stock": "单品库存变更",
    "bulk": "批量库存变更",
    "mixed": "组合业务变更",
    "return_loan": "借用归还登记",
    "create_item": "新建耗材档案",
    "metadata": "修改耗材资料",
    "schedule": "新建实验排课预留",
    "execute_schedule": "执行实验排课扣减",
    "cancel_schedule": "取消实验排课",
    "purchase": "发起耗材采购单",
    "procurement": "登记新耗材采购需求",
    "receive_purchase": "采购到货验收",
    "cancel_purchase": "取消采购单",
    "import": "确认表格批量导入",
    "prepare": "课堂实验清单领用",
    "location_move": "整柜位置迁移",
    "location_delete": "停用空置柜位",
    "undo": "撤销历史操作",
    "undo_batch": "撤回整批上传",
    "restore_item": "恢复已停用耗材",
}


def _clean_str(val: Any, max_len: int = 48) -> str:
    text = str(val or "").strip()
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def summarize_tool_call(
    name: str,
    arguments: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    res = result if isinstance(result, dict) else None
    err = _clean_str(res.get("error"), 120) if res and res.get("error") else None

    label = f"调用工具 {name}"
    query_parts: list[str] = []
    result_summary = ""

    if name == "inventory_search":
        label = "查询耗材库存"
        q = _clean_str(args.get("query") or args.get("q"))
        if q:
            query_parts.append(f"关键词「{q}」")
        if args.get("category"):
            query_parts.append(f"科目 {_clean_str(args['category'], 24)}")
        if args.get("lab"):
            query_parts.append(f"房间 {_clean_str(args['lab'], 24)}")
        if args.get("location_code"):
            query_parts.append(f"柜位 {_clean_str(args['location_code'], 24)}")
        if args.get("summary"):
            query_parts.append("按单位汇总")
        if args.get("starts_at") or args.get("ends_at"):
            query_parts.append("按实验时段核算可用量")
        if not query_parts:
            query_parts.append("查询全部在库耗材")

        if res is not None and not err:
            if res.get("type") == "inventory_summary":
                total_items = res.get("total_items", res.get("row_count", 0))
                result_summary = f"汇总统计 {total_items} 条在库耗材档案"
            else:
                rows = res.get("rows") if isinstance(res.get("rows"), list) else []
                total = int(res.get("total_count", len(rows)) or 0)
                if total == 0:
                    ref_rows = res.get("reference_positions") or []
                    result_summary = (
                        f"未找到在库记录（附 {len(ref_rows)} 条历史参考位置）"
                        if ref_rows
                        else "未找到匹配的库存记录"
                    )
                else:
                    samples: list[str] = []
                    for r in rows[:3]:
                        if not isinstance(r, dict):
                            continue
                        nm = _clean_str(r.get("item_name"), 20)
                        spec = _clean_str(r.get("spec"), 14)
                        loc = "·".join(
                            p for p in (_clean_str(r.get("lab"), 12), _clean_str(r.get("location_code"), 12)) if p
                        )
                        avail = r.get("available_quantity", r.get("ready", ""))
                        unit = _clean_str(r.get("unit"), 8)
                        piece = nm + (f"({spec})" if spec else "")
                        if loc:
                            piece += f" @{loc}"
                        if avail != "":
                            piece += f" 可用 {avail}{unit}"
                        samples.append(piece)
                    sample_str = "；".join(samples)
                    if total > len(samples) and sample_str:
                        sample_str += " 等"
                    result_summary = f"匹配 {total} 条库存" + (f"：{sample_str}" if sample_str else "")

    elif name == "workflow_query":
        kind = str(args.get("kind") or "")
        kind_label = _WORKFLOW_KIND_LABELS.get(kind, kind or "业务单据")
        label = f"查询{kind_label}"
        q = _clean_str(args.get("query"))
        if q:
            query_parts.append(f"筛选「{q}」")
        if args.get("overdue_only"):
            query_parts.append("仅看已逾期")
        if args.get("batch_id"):
            query_parts.append(f"批次 {_clean_str(args['batch_id'], 20)}")
        if not query_parts:
            query_parts.append(f"查看{kind_label}")

        if res is not None and not err:
            rows = res.get("rows") if isinstance(res.get("rows"), list) else []
            total = int(res.get("total_count", len(rows)) or 0)
            if kind == "loans" and "open_count" in res:
                result_summary = f"返回 {total} 条借用记录（当前未归还 {res['open_count']} 笔）"
            elif total == 0:
                result_summary = f"暂无匹配的{kind_label}"
            else:
                result_summary = f"返回 {total} 条{kind_label}"

    elif name == "history_search":
        label = "查询库存操作流水"
        q = _clean_str(args.get("q") or args.get("query"))
        if q:
            query_parts.append(f"关键词「{q}」")
        if args.get("actor"):
            query_parts.append(f"操作人 {_clean_str(args['actor'], 20)}")
        if args.get("action"):
            act = str(args["action"])
            query_parts.append(f"动作 {_STOCK_ACTION_LABELS.get(act, act)}")
        if args.get("from_date") or args.get("to_date"):
            query_parts.append(
                f"日期 {_clean_str(args.get('from_date') or '起', 12)} ~ {_clean_str(args.get('to_date') or '今', 12)}"
            )
        if not query_parts:
            query_parts.append("查看最近操作流水")

        if res is not None and not err:
            rows = res.get("rows") if isinstance(res.get("rows"), list) else []
            result_summary = f"查出 {len(rows)} 条操作流水"

    elif name == "read_attachment":
        label = "读取对话附件"
        fname = _clean_str((res or {}).get("filename") or args.get("attachment_id"), 36)
        query_parts.append(f"附件「{fname}」" if fname else "读取上传附件")
        if res is not None and not err:
            if res.get("type") == "image_attachment":
                result_summary = f"已载入图片「{_clean_str(res.get('filename'), 32)}」准备识别"
            else:
                sheets = res.get("sheets") if isinstance(res.get("sheets"), list) else []
                result_summary = f"已解析表格「{_clean_str(res.get('filename'), 32)}」（共 {len(sheets)} 个工作表）"

    elif name == "prepare_attachment":
        label = "核对实验耗材清单"
        if args.get("course"):
            query_parts.append(f"课程「{_clean_str(args['course'], 28)}」")
        scope = "·".join(
            _clean_str(args.get(k), 16) for k in ("category", "lab", "location_code") if args.get(k)
        )
        if scope:
            query_parts.append(f"范围 {scope}")
        if not query_parts:
            query_parts.append("匹配附件清单与库存")
        if res is not None and not err:
            cnt = res.get("row_count", len(res.get("rows") or []))
            shortage = res.get("shortage_count")
            result_summary = f"核对完成：共 {cnt} 项清单条目" + (
                f"（其中 {shortage} 项库存不足需采购）" if shortage else ""
            )

    elif name == "inventory_import_preview":
        mode = str(args.get("mode") or "add")
        mode_label = _IMPORT_MODE_LABELS.get(mode, mode)
        label = f"预览表格导入（{mode_label}）"
        scope = "·".join(
            _clean_str(args.get(k), 16) for k in ("category", "lab", "location_code") if args.get(k)
        )
        query_parts.append(f"范围 {scope}" if scope else mode_label)
        if res is not None and not err:
            cnt = res.get("row_count", len(res.get("rows") or []))
            result_summary = f"已解析 {cnt} 行表格导入预览"

    elif name == "business_preview":
        kind = str(args.get("kind") or "")
        payload = args.get("payload") if isinstance(args.get("payload"), dict) else {}
        if kind == "stock":
            act = str(payload.get("action") or "")
            act_label = _STOCK_ACTION_LABELS.get(act, act or "库存变更")
            label = f"生成变更预览：{act_label}"
            item_hint = _clean_str(payload.get("item_name") or (f"耗材 #{payload['item_id']}" if payload.get("item_id") else ""), 24)
            qty = payload.get("quantity")
            if item_hint:
                query_parts.append(item_hint)
            if qty is not None and qty != "":
                query_parts.append(f"数量 {qty}")
        elif kind in {"mixed", "bulk"}:
            ops = payload.get("operations") if isinstance(payload.get("operations"), list) else []
            label = f"生成{_BUSINESS_KIND_LABELS.get(kind, '批量变更')}预览"
            query_parts.append(f"包含 {len(ops)} 项子操作")
        else:
            label = f"生成预览：{_BUSINESS_KIND_LABELS.get(kind, kind or '业务变更')}"
            if payload.get("item_name"):
                query_parts.append(_clean_str(payload["item_name"], 28))
            elif payload.get("name"):
                query_parts.append(_clean_str(payload["name"], 28))

        if not query_parts:
            query_parts.append("构建两阶段待确认计划")

        if res is not None and not err:
            st = res.get("status")
            preview_obj = res.get("preview") if isinstance(res.get("preview"), dict) else {}
            changes = preview_obj.get("changes") if isinstance(preview_obj.get("changes"), list) else []
            if st == "pending_confirmation":
                if changes:
                    first_name = _clean_str(changes[0].get("item_name"), 20)
                    result_summary = f"已生成待确认计划（涉及 {first_name} 等 {len(changes)} 项库存变动）"
                else:
                    result_summary = "已生成待确认变更计划，等待您核对确认"
            elif st == "awaiting_details":
                result_summary = "存在多个候选位置或待补充字段，等待确认选择"
            else:
                result_summary = _clean_str(res.get("reply") or "预览处理完成", 60)

    elif name == "analyze_attachments":
        label = "运行附件分析脚本"
        att_ids = args.get("attachment_ids") if isinstance(args.get("attachment_ids"), list) else []
        query_parts.append(f"分析 {len(att_ids)} 个附件" if att_ids else "执行受限数据分析")
        if res is not None and not err:
            result_summary = "附件数据分析完成"

    elif name in {"export_inventory", "export_history", "export_task"}:
        export_labels = {
            "export_inventory": "导出库存 Excel 表格",
            "export_history": "导出操作流水 Excel 表格",
            "export_task": "导出任务清单表格",
        }
        label = export_labels.get(name, "导出数据文件")
        q = _clean_str(args.get("query") or args.get("q"))
        if q:
            query_parts.append(f"筛选「{q}」")
        if args.get("lab"):
            query_parts.append(f"房间 {_clean_str(args['lab'], 16)}")
        if not query_parts:
            query_parts.append("生成下载工作簿")
        if res is not None and not err:
            fname = _clean_str(res.get("filename") or "Excel", 32)
            result_summary = f"已生成文件「{fname}」"

    else:
        if args:
            query_parts.append(_clean_str(str(args), 60))
        if res is not None and not err:
            result_summary = "调用完成"

    if err:
        result_summary = err

    return {
        "name": name,
        "label": label,
        "query_summary": " · ".join(query_parts),
        "result_summary": result_summary,
        "error": err,
    }
