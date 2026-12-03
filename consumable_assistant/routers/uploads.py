from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile

from ..auth import COUNT_IMPORT_MODES, AuthUser, ensure_permission
from ..domain.catalog import (
    archived_items,
    preview_reference,
    reference_files,
    references,
)
from ..domain.checklists import (
    batch_detail,
    batches,
    preparation,
    preview_import,
)
from .deps import (
    db_connect,
    require_permission,
    require_user,
    save_uploaded_sheet,
)

router = APIRouter()


@router.post("/api/import/upload")
@router.post("/api/import/preview")
async def upload_inventory(
    file: Annotated[UploadFile, File()],
    mode: str = Form("add"),
    category: str = Form(""),
    lab: str = Form(""),
    location_code: str = Form(""),
    sum_parts: bool = Form(False),
    user: AuthUser = Depends(require_user),
):
    if mode in COUNT_IMPORT_MODES:
        ensure_permission(user, "import:stocktake")
    else:
        ensure_permission(user, "import:add")
    path = await save_uploaded_sheet(file)
    try:
        with db_connect() as conn:
            if mode == "reference":
                return preview_reference(conn, path, file.filename, category, lab)
            return preview_import(
                conn,
                path,
                file.filename,
                mode,
                category,
                lab=lab,
                location_code=location_code,
                sum_parts=sum_parts,
            )
    finally:
        path.unlink(missing_ok=True)


@router.post("/api/import/seed")
def seed(_user: AuthUser = Depends(require_permission("import:add"))):
    raise ValueError("已有库存请使用上传预览及确认，不能直接重新导入原始附件")


@router.post("/api/prepare/preview")
async def prepare(
    file: Annotated[UploadFile, File()],
    course: str = Form(""),
    category: str = Form(""),
    lab: str = Form(""),
    location_code: str = Form(""),
    _user: AuthUser = Depends(require_permission("lesson:prepare")),
):
    path = await save_uploaded_sheet(file)
    try:
        with db_connect() as conn:
            return preparation(
                conn,
                path,
                course,
                filename=file.filename,
                scope={
                    "category": category,
                    "lab": lab,
                    "location_code": location_code,
                },
            )
    finally:
        path.unlink(missing_ok=True)


@router.get("/api/uploads/batches")
def upload_batches(_user: AuthUser = Depends(require_permission("workflow:read"))):
    with db_connect() as conn:
        return {"rows": batches(conn)}


@router.get("/api/uploads/batches/{batch_id}")
def upload_batch(
    batch_id: str,
    _user: AuthUser = Depends(require_permission("workflow:read")),
):
    with db_connect() as conn:
        return {"rows": batch_detail(conn, batch_id)}


@router.get("/api/uploads/archived-items")
def get_archived_items(
    q: str = "",
    _user: AuthUser = Depends(require_permission("workflow:read")),
):
    with db_connect() as conn:
        return {"rows": archived_items(conn, q)}


@router.get("/api/reference-files")
def get_reference_files(
    _user: AuthUser = Depends(require_permission("inventory:read")),
):
    with db_connect() as conn:
        return {"rows": reference_files(conn)}


@router.get("/api/reference-positions")
def reference_positions(
    category: str = "",
    q: str = "",
    lab: str = "",
    location_code: str = "",
    _user: AuthUser = Depends(require_permission("inventory:read")),
):
    with db_connect() as conn:
        return {"rows": references(conn, category, q, lab, location_code)}