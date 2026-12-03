"""Fine-grained permission definitions and metadata for Lab-Management-Copilot."""
from __future__ import annotations

from collections.abc import Iterable
from typing import TypedDict


class PermissionMeta(TypedDict):
    code: str
    name: str
    description: str
    category: str
    category_label: str


PERMISSION_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("read_export", "查询与导出"),
    ("stock_daily", "日常出入库与借还"),
    ("teaching", "教学排课与清单准备"),
    ("purchasing", "采购管理"),
    ("stock_maint", "库存盘点、修正与批量导入"),
    ("catalog_loc", "耗材建档与柜位维护"),
    ("ai_admin", "AI 助手与系统管理"),
)

_CATEGORY_LABELS: dict[str, str] = dict(PERMISSION_CATEGORIES)


def _perm(code: str, name: str, description: str, category: str) -> PermissionMeta:
    return {
        "code": code,
        "name": name,
        "description": description,
        "category": category,
        "category_label": _CATEGORY_LABELS[category],
    }


PERMISSION_CATALOG: tuple[PermissionMeta, ...] = (
    # 1. 查询与导出
    _perm(
        "inventory:read",
        "查看库存与位置",
        "搜索耗材库存、查看柜位详情与实景照片、查看预警列表及历史参考位置",
        "read_export",
    ),
    _perm(
        "workflow:read",
        "查看业务单据与流水",
        "查看借还记录、实验排课、准备单、采购单、清点记录、上传批次与历史流水",
        "read_export",
    ),
    _perm(
        "data:export",
        "导出表格报表",
        "导出库存 Excel、历史操作流水 Excel、实验准备单与任务报告",
        "read_export",
    ),
    # 2. 日常出入库与借还
    _perm(
        "stock:inbound",
        "常规入库",
        "对已建档耗材执行日常入库登记（inbound）",
        "stock_daily",
    ),
    _perm(
        "stock:consume",
        "消耗出库",
        "对已建档耗材执行日常领用与消耗扣减（consume）",
        "stock_daily",
    ),
    _perm(
        "stock:borrow",
        "借出登记",
        "登记耗材或仪器借出（borrow，含借用人、用途、目标地点与归还期限）",
        "stock_daily",
    ),
    _perm(
        "stock:return",
        "归还登记",
        "办理借用归还及归还状态登记（return：完好、待清洗、维修、破损或遗失）",
        "stock_daily",
    ),
    # 3. 教学排课与清单准备
    _perm(
        "lesson:prepare",
        "清单核对与课堂耗用",
        "上传课程实验清单比对库存、映射耗材、创建准备单并按清单扣减课堂消耗",
        "teaching",
    ),
    _perm(
        "lesson:schedule",
        "实验排课与预留",
        "创建时段库存预留安排、执行或取消实验安排、保存与更新实验课程模板",
        "teaching",
    ),
    # 4. 采购管理
    _perm(
        "purchase:request",
        "采购申请与建单",
        "登记新耗材采购需求、创建或取消已建档耗材采购订单",
        "purchasing",
    ),
    _perm(
        "purchase:receive",
        "采购到货验收",
        "确认采购订单或采购需求到货并入账增加实际可用库存",
        "purchasing",
    ),
    # 5. 库存盘点、修正与批量导入
    _perm(
        "stock:adjust",
        "清点、修正与状态调整",
        "执行单品实盘清点（count）、直接修正数量（adjust）及待清洗/维修/隔离/报损状态变更",
        "stock_maint",
    ),
    _perm(
        "import:add",
        "表格批量入库与参考表",
        "通过 Excel/CSV 批量累加导入库存（add）及保存/移除历史参考位置表",
        "stock_maint",
    ),
    _perm(
        "import:stocktake",
        "表格批量实盘",
        "通过 Excel/CSV 执行部分实盘（count）或整柜表外归零实盘（count_full）",
        "stock_maint",
    ),
    _perm(
        "history:undo_own",
        "撤销本人出入库",
        "冲正撤销本人登记且尚无后续依赖的常规入库（inbound）或消耗出库（consume）记录",
        "stock_maint",
    ),
    _perm(
        "history:undo",
        "撤销任意流水与批次",
        "冲正撤销任意可撤销库存操作流水（undo）及整批回滚表格上传记录（undo_batch）",
        "stock_maint",
    ),
    # 6. 耗材建档与柜位维护
    _perm(
        "catalog:write",
        "耗材建档与资料修改",
        "新建耗材档案、修改耗材名称/规格/别名/包装换算、停用与恢复耗材",
        "catalog_loc",
    ),
    _perm(
        "location:write",
        "柜位维护与库存转移",
        "跨房间/跨柜位转移库存、整柜搬迁、上传柜位实景照片与说明、停用位置",
        "catalog_loc",
    ),
    _perm(
        "alert:write",
        "预警阈值与提醒处理",
        "设置或修改耗材低库存预警阈值（threshold）、确认或延后低库存告警",
        "catalog_loc",
    ),
    # 7. AI 助手与系统管理
    _perm(
        "ai:chat",
        "使用 AI 对话与识别",
        "使用 AI 对话助手、语音转写、清单附件识别与只读分析（可执行的业务变更受所持业务权限限制）",
        "ai_admin",
    ),
    _perm(
        "admin:users",
        "账号与权限管理",
        "创建与启停账号、重置密码、维护自定义权限模板、修改其他账号的细粒度权限及巡检全局任务",
        "ai_admin",
    ),
    _perm(
        "admin:system",
        "系统运维检查",
        "触发 AI 模型网关实时健康探测、设备通知推送测试等系统运维操作",
        "ai_admin",
    ),
)

PERMISSION_ORDER: dict[str, int] = {
    entry["code"]: index for index, entry in enumerate(PERMISSION_CATALOG)
}
PERMISSION_MAP: dict[str, PermissionMeta] = {
    entry["code"]: entry for entry in PERMISSION_CATALOG
}
ALL_PERMISSIONS: frozenset[str] = frozenset(PERMISSION_MAP.keys())

# 新建普通账号默认授予的极简出入库权限集
DEFAULT_USER_PERMISSIONS: frozenset[str] = frozenset(
    {
        "inventory:read",
        "stock:inbound",
        "stock:consume",
        "ai:chat",
    }
)


def normalize_permissions(values: Iterable[str]) -> list[str]:
    """Validate and return deduplicated permission codes in canonical catalog order."""
    cleaned: set[str] = set()
    invalid: list[str] = []
    for raw in values:
        code = str(raw or "").strip()
        if not code:
            continue
        if code not in PERMISSION_MAP:
            invalid.append(code)
        else:
            cleaned.add(code)
    if invalid:
        joined = "、".join(sorted(set(invalid)))
        raise ValueError(f"包含未知的权限标识：{joined}")
    return sorted(cleaned, key=lambda item: PERMISSION_ORDER[item])


def permission_label(code: str) -> str:
    meta = PERMISSION_MAP.get(code)
    return f"{meta['name']}（{code}）" if meta else code


def grouped_permission_catalog() -> list[dict[str, object]]:
    groups: list[dict[str, object]] = []
    for cat_key, cat_label in PERMISSION_CATEGORIES:
        items = [dict(item) for item in PERMISSION_CATALOG if item["category"] == cat_key]
        groups.append(
            {
                "category": cat_key,
                "label": cat_label,
                "permissions": items,
            }
        )
    return groups
