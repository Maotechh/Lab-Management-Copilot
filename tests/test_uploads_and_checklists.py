from __future__ import annotations

import uuid

import pytest
from conftest import (
    make_item,
    operation,
    sheet,
    write,
)
from openpyxl import Workbook

from consumable_assistant import ledger as stock
from consumable_assistant import workflows as flow


def test_preparation_strict_spec_and_shared_allocation(db, tmp_path):
    make_item(db, quantity=100, spec="50mL")
    right = make_item(db, quantity=2, location="A2")
    path = tmp_path / "prepare.xlsx"
    sheet(
        path, ["耗材名称", "规格", "需求数量", "单位"], [["玻璃烧杯", "100mL", 3, "个"]]
    )
    result = flow.preparation(db, path)
    assert result["rows"][0]["available_quantity"] == "2"
    assert result["rows"][0]["missing_quantity"] == "1"
    assert {loc["item_id"] for loc in result["rows"][0]["locations"]} == {right}
    sheet(
        path,
        ["耗材名称", "规格", "需求数量", "单位", "使用方式"],
        [
            ["玻璃烧杯", "50mL", 80, "个", "消耗"],
            ["玻璃烧杯", "50mL", 80, "个", "消耗"],
        ],
    )
    result = flow.preparation(db, path)
    assert [row["missing_quantity"] for row in result["rows"]] == ["0", "60"]
    with pytest.raises(ValueError):
        write(
            db, "prepare", {"preview_id": result["preview_id"], "selected_rows": [2, 3]}
        )
    assert stock.view(db, right)["ready"] == "2"


def test_classroom_scope_shortage_never_spills(db, tmp_path):
    target = make_item(db, quantity=10)
    other = make_item(db, quantity=20, location="B1")
    db.execute("UPDATE inventory_items SET category='普通化学' WHERE id=?", (target,))
    db.execute("UPDATE inventory_items SET category='有机化学' WHERE id=?", (other,))
    path = tmp_path / "class.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "科目", "柜位", "使用方式"],
          [["玻璃烧杯", "100mL", 15, "个", "普通化学", "A1", "消耗"]])
    preview = flow.preparation(db, path)
    row = preview["rows"][0]
    assert (row["available_quantity"], row["missing_quantity"]) == ("10", "5")
    assert [item["id"] for item in row["candidates"]] == [target]
    with pytest.raises(ValueError, match="5"):
        write(db, "prepare", {"preview_id": preview["preview_id"], "selected_rows": [2]})
    with pytest.raises(ValueError):
        write(db, "prepare_remap", {"preview_id": preview["preview_id"], "row_number": 2, "item_id": other})
    assert [stock.view(db, key)["ready"] for key in (target, other)] == ["10", "20"]


def test_preparation_requires_explicit_usage(db, tmp_path):
    make_item(db)
    path = tmp_path / "prepare.xlsx"
    sheet(
        path, ["耗材名称", "规格", "需求数量", "单位"], [["玻璃烧杯", "100mL", 3, "个"]]
    )
    result = flow.preparation(db, path)
    payload = {"preview_id": result["preview_id"], "selected_rows": [2]}
    with pytest.raises(ValueError):
        write(db, "prepare", payload)
    assert write(db, "prepare", {**payload, "actions": {"2": "consume"}})["transaction_count"] == 1


def test_second_upload_detects_consumed_source_rows(db, tmp_path):
    item = make_item(db, quantity=20)
    path = tmp_path / "classroom.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "使用方式"],
          [["玻璃烧杯", "100mL", 2, "个", "消耗"], ["玻璃烧杯", "100mL", 1, "个", "消耗"]])
    first = flow.preparation(db, path)
    write(db, "prepare", {"preview_id": first["preview_id"], "selected_rows": [2]})
    second = flow.preparation(db, path)
    assert [row["previously_consumed"] for row in second["rows"]] == [True, False]
    payload = {"preview_id": second["preview_id"], "selected_rows": [2]}
    with pytest.raises(ValueError, match="已登记消耗"):
        write(db, "prepare", payload)
    assert stock.view(db, item)["ready"] == "18"
    write(db, "prepare", {**payload, "selected_rows": [3]})
    third = flow.preparation(db, path)
    result = write(db, "prepare", {"preview_id": third["preview_id"], "selected_rows": [2],
                                   "repeat_reason": "下一班实际取用"})
    event = db.execute("SELECT note FROM stock_events WHERE id=?", (result["transactions"][0]["id"],)).fetchone()
    assert stock.view(db, item)["ready"] == "15"
    assert "下一班实际取用" in event["note"]


def test_partial_count_and_safe_batch_correction(db, tmp_path):
    from consumable_assistant.teacher_uploads import batch_detail

    scope = {'category': '普通化学', 'lab': '实验室', 'location_code': 'A1'}
    existing = [flow.create_item(db, {**scope, 'item_name': name, 'brand': '甲', 'spec': '100mL', 'unit': '个'})
                for name in ('烧杯','量筒','漏斗')]
    for key in existing:
        db.execute("UPDATE inventory_items SET ready='2' WHERE id=?", (key,))
    db.execute("UPDATE inventory_items SET review_reason='待核对',ready='0',quarantine='4' WHERE id=?", (existing[0],))
    path = tmp_path/'count.xlsx'
    headers = ['耗材名称','规格','单位','数量']
    sheet(path, headers, [['烧杯','100mL','个',5],['烧杯','100mL','个',7],['量筒','100mL','个',0]])
    def preview(**kwargs):
        return flow.preview_import(db,path,path.name,'count',**scope,**kwargs)

    rejected = preview()
    assert rejected['errors'] and '重复' in rejected['errors'][0]['error']
    batch = preview(sum_parts=True)
    assert batch['rows'][0]['count_total']=='12'
    write(db,'import',{'preview_id':batch['preview_id']})
    assert [stock.view(db,key)['ready'] for key in existing] == ['12','0','2']
    assert not stock.view(db,existing[0])['review_reason']
    with pytest.raises(ValueError):
        write(db,'import',{'preview_id':batch['preview_id']})
    operation(db,existing[0],'consume',1)
    details = batch_detail(db,batch['preview_id'])
    assert [row['status'] for row in details] == ['需重新清点','可撤销']
    write(db,'undo_batch',{'batch_id':batch['preview_id'],'item_ids':[existing[1]]})
    assert [stock.view(db,key)['ready'] for key in existing] == ['11','2','2']
    assert batch_detail(db,batch['preview_id'])[1]['status']=='已撤销'
    sheet(path, headers, [['量筒','100mL','个',None]])
    assert preview()['errors']
    flow.create_item(db, {**scope, 'item_name':'烧杯','brand':'乙','spec':'100mL','unit':'个'})
    sheet(path, headers, [['烧杯','100mL','个',2]])
    assert '品牌' in preview()['errors'][0]['error']


def test_reference_positions_never_duplicate_old_total(db, tmp_path):
    from consumable_assistant.teacher_uploads import preview_reference, references

    path = tmp_path/'reference.xlsx'
    sheet(path,['名称','规格','房间','位置','单位','数量'],[['量筒','100mL','307','A1、A2','支',12]])
    preview = preview_reference(db,path,path.name,'高级合成')
    write(db,'save_reference',{'preview_id':preview['preview_id']})
    assert db.execute('SELECT COUNT(*) FROM inventory_items').fetchone()[0] == 0
    rows = references(db,'高级合成')
    assert [(row['location_code'],row['counted']) for row in rows]==[('A1',False),('A2',False)]
    sheet(path,['名称','规格','单位','数量'],[['量筒','100mL','支',5]])
    preview = flow.preview_import(db,path,path.name,'count','高级合成',lab='307',location_code='A1')
    write(db,'import',{'preview_id':preview['preview_id']})
    assert [row['counted'] for row in references(db,'高级合成')] == [True,False]
    write(db,'remove_reference',{'file_id':rows[0]['file_id']})
    assert not references(db) and db.execute('SELECT ready FROM inventory_items').fetchone()[0] == '5'


def test_reference_without_room_links_to_unique_actual_count(db, tmp_path):
    from consumable_assistant.teacher_uploads import preview_reference, references

    path = tmp_path / "reference.xlsx"
    sheet(path, ["产品名", "规格型号", "存放地", "数量单位", "数量"],
          [["100ml量筒", "玻璃 100ml", "02-Ca3，10-fc3", "个", 8]])
    preview = preview_reference(db, path, path.name, "高级合成")
    write(db, "save_reference", {"preview_id": preview["preview_id"]})
    assert not references(db, "高级合成", lab="310")
    sheet(path, ["产品名", "规格型号", "数量单位", "数量"],
          [["100ml量筒", "玻璃 100ml", "个", 3]])
    count = flow.preview_import(db, path, path.name, "count", "高级合成", lab="310", location_code="10-fc3")
    write(db, "import", {"preview_id": count["preview_id"]})
    matched = references(db, "高级合成", lab="310")
    assert [(row["location_code"], row["counted"]) for row in matched] == [("10-fc3", True)]


def test_photo_checklist_keeps_unmatched_rows_and_source_coordinates(db, tmp_path):
    from PIL import Image

    from consumable_assistant.chat import _run_read_tool

    known_item = make_item(db, quantity=2, name="照片核对烧杯")
    from consumable_assistant import chat

    conversation_id = chat.new_conversation(db, "photo-device")["conversation_id"]
    image_path = tmp_path / "清单.png"
    Image.new("RGB", (32, 32), "white").save(image_path)
    attachment_id = uuid.uuid4().hex
    attachment = {
        "id": attachment_id,
        "filename": image_path.name,
        "content_type": "image/png",
        "path": str(image_path),
    }
    db.execute(
        "INSERT INTO chat_attachments(id,conversation_id,filename,content_type,size,sha256,path) VALUES (?,?,?,?,?,?,?)",
        (attachment_id, conversation_id, image_path.name, "image/png", image_path.stat().st_size, "photo-test", str(image_path)),
    )
    db.commit()

    result = _run_read_tool(
        db,
        conversation_id,
        "prepare_attachment",
        {
            "attachment_id": attachment_id,
            "payload": {
                "rows": [
                    {"name": "照片核对烧杯", "spec": "100mL", "unit": "个", "required_quantity": "2", "action": "borrow", "source_row": 3},
                    {"name": "無库存的新型耗材", "spec": "25mL", "unit": "支", "required_quantity": "4", "action": "", "source_row": 4},
                ]
            },
        },
        [attachment],
        None,
    )

    assert result["type"] == "preparation"
    assert result["row_count"] == 2
    known, unmatched = result["rows"]
    assert known["name"] == "照片核对烧杯"
    assert known["source_row"] == 3
    assert known["locations"][0]["item_id"] == known_item
    assert known["locations"][0]["allocated_quantity"] == "2"
    assert unmatched["name"] == "無库存的新型耗材"
    assert unmatched["source_row"] == 4
    assert unmatched["locations"] == []
    assert unmatched["status"] == "需要确认匹配"
    assert stock.view(db, known_item)["ready"] == "2"


def test_upload_preview_duplicate_and_history(db, tmp_path):
    path = tmp_path / "upload.xlsx"
    sheet(
        path,
        ["耗材名称", "数量", "数量单位", "实验室", "位置"],
        [["载玻片", 10, "片", "实验室", "A1"]],
    )
    first = flow.preview_import(db, path, "upload.xlsx", "add")
    assert db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == 0
    write(db, "import", {"preview_id": first["preview_id"]})
    second = flow.preview_import(db, path, "upload.xlsx", "add")
    assert second["duplicate_file"]
    with pytest.raises(stock.Conflict):
        write(db, "import", {"preview_id": second["preview_id"]})
    item = db.execute("SELECT id FROM inventory_items").fetchone()[0]
    assert stock.view(db, item)["ready"] == "10"
    write(
        db,
        "import",
        {
            "preview_id": second["preview_id"],
            "allow_duplicate": True,
            "note": "另一批到货",
        },
    )
    assert stock.view(db, item)["ready"] == "20"


def test_multisheet_import_preserves_original_source_coordinates(db, tmp_path):
    path = tmp_path / "多工作表库存.xlsx"
    workbook = Workbook()
    first = workbook.active
    first.title = "第一间实验室"
    first.append(["2026 年库存"])
    first.append(["耗材名称", "数量", "单位", "实验室", "位置"])
    first.append(["第一间烧杯", 3, "个", "实验室", "A1"])
    second = workbook.create_sheet("第二间实验室")
    second.append(["备注"])
    second.append([])
    second.append(["物品名称", "数量", "单位", "实验室", "位置"])
    second.append(["第二间烧杯", 4, "个", "实验室", "B2"])
    workbook.save(path)
    workbook.close()

    preview = flow.preview_import(db, path, path.name, "add")
    assert [(row["source_sheet"], row["source_row"]) for row in preview["rows"]] == [
        ("第一间实验室", 3), ("第二间实验室", 4)
    ]
    write(db, "import", {"preview_id": preview["preview_id"]})

    source_rows = list(
        db.execute("SELECT source_sheet,source_row_number FROM source_rows ORDER BY id")
    )
    assert [(row["source_sheet"], row["source_row_number"]) for row in source_rows] == [
        ("第一间实验室", 3), ("第二间实验室", 4)
    ]
    notes = [row[0] for row in db.execute("SELECT note FROM stock_events ORDER BY id")]
    assert "第一间实验室 第 3 行" in notes[0]
    assert "第二间实验室 第 4 行" in notes[1]


def test_source_import_retains_duplicate_rows_and_actual_sheet_name(db, tmp_path):
    from consumable_assistant.importer import SourceConfig, import_source

    path = tmp_path / "duplicates.xlsx"
    sheet(
        path,
        ["类别", "耗材名称", "位置", "数量", "单位", "预警"],
        [
            ["测试", "重复烧杯", "A1", 10, "个", 2],
            ["测试", "重复烧杯", "A1", 10, "个", 2],
        ],
    )
    config = SourceConfig(
        filename=path.name,
        category="测试",
        lab="测试室",
        name_col="耗材名称",
        location_col="位置",
        quantity_col="数量",
        unit_col="单位",
        threshold_col="预警",
    )
    result = import_source(db, path, config)
    rows = list(db.execute("SELECT source_sheet,source_row_number,duplicate_of FROM source_rows ORDER BY id"))
    item = db.execute("SELECT ready FROM inventory_items WHERE item_name='重复烧杯'").fetchone()
    assert result["imported_rows"] == 1
    assert result["skipped_rows"] == 1
    assert [(row["source_sheet"], row["source_row_number"]) for row in rows] == [
        ("Sheet", 2),
        ("Sheet", 3),
    ]
    assert rows[0]["duplicate_of"] is None
    assert rows[1]["duplicate_of"] == db.execute(
        "SELECT id FROM source_rows ORDER BY id LIMIT 1"
    ).fetchone()[0]
    assert item["ready"] == "10"
    repeated = import_source(db, path, config)
    assert repeated["imported_rows"] == 0
    assert db.execute("SELECT COUNT(*) FROM source_rows").fetchone()[0] == 2
    assert db.execute(
        "SELECT ready FROM inventory_items WHERE item_name='重复烧杯'"
    ).fetchone()[0] == "10"


def test_manual_preparation_match_reallocates_whole_list(db, tmp_path):
    small = make_item(db, quantity=4, spec="50mL")
    large = make_item(db, quantity=8, spec="100mL")
    path = tmp_path / "ambiguous.xlsx"
    sheet(
        path,
        ["耗材名称", "需求数量", "单位", "使用方式"],
        [["玻璃烧杯", 3, "个", "消耗"], ["玻璃烧杯", 3, "个", "消耗"]],
    )
    result = flow.preparation(db, path)
    assert result["rows"][0]["status"] == "需要确认匹配"
    result = write(
        db,
        "prepare_remap",
        {"preview_id": result["preview_id"], "selections": {"2": small, "3": small}},
    )
    assert [row["missing_quantity"] for row in result["rows"]] == ["0", "2"]
    with pytest.raises(ValueError):
        write(
            db, "prepare", {"preview_id": result["preview_id"], "selected_rows": [2, 3]}
        )
    assert stock.view(db, small)["ready"] == "4"
    result = write(
        db,
        "prepare_remap",
        {"preview_id": result["preview_id"], "selections": {"3": large}},
    )
    write(db, "prepare", {"preview_id": result["preview_id"], "selected_rows": [2, 3]})
    assert (
        stock.view(db, small)["ready"] == "1" and stock.view(db, large)["ready"] == "5"
    )


def test_manual_preparation_selection_rejects_unrelated_item_name(db, tmp_path):
    selected = make_item(db, name="玻璃烧杯", spec="100mL")
    path = tmp_path / "mismatched-selection.xlsx"
    sheet(
        path,
        ["耗材名称", "规格", "需求数量", "单位", "使用方式"],
        [["塑料量筒", "100mL", 1, "个", "借用"]],
    )
    preview = flow.preparation(db, path)
    with pytest.raises(ValueError, match="名称或规格"):
        write(
            db,
            "prepare_remap",
            {"preview_id": preview["preview_id"], "selections": {"2": selected}},
        )
    assert stock.view(db, selected)["ready"] == "100"
    assert db.execute("SELECT committed FROM upload_previews WHERE id=?", (preview["preview_id"],)).fetchone()[0] == 0


def test_checklist_row_numbers_use_validated_integers_and_keep_source_coordinates(db):
    item_id = make_item(db, quantity=2, name="行号核对烧杯", spec="100mL")
    preview = flow.checklist(
        db,
        [
            {
                "name": "行号核对烧杯", "spec": "100mL", "unit": "个",
                "required_quantity": "1", "action": "consume", "row_number": "7",
                "source_sheet": "第一张", "source_row": 8,
            },
            {
                "name": "没有库存的新耗材", "spec": "25mL", "unit": "支",
                "required_quantity": "1", "action": "", "row_number": 8,
                "source_sheet": "第二张", "source_row": 8,
            },
        ],
        "多工作表清单.xlsx",
    )

    assert [row["row_number"] for row in preview["rows"]] == [7, 8]
    assert all(isinstance(row["row_number"], int) for row in preview["rows"])
    assert [(row["source_sheet"], row["source_row"]) for row in preview["rows"]] == [
        ("第一张", 8), ("第二张", 8)
    ]
    result = flow.consume_preparation(
        db, {"preview_id": preview["preview_id"], "selected_rows": [7]}, "清单教师"
    )
    assert result["transaction_count"] == 1
    assert stock.view(db, item_id)["ready"] == "1"

    with pytest.raises(ValueError, match="行号不能重复"):
        flow.checklist(
            db,
            [
                {"name": "行号核对烧杯", "required_quantity": 1, "row_number": 9},
                {"name": "另一项耗材", "required_quantity": 1, "row_number": "9"},
            ],
            "重复行号.xlsx",
        )


def test_failed_import_preserves_every_row(db, tmp_path):
    item = make_item(db)
    write(db, "metadata", {"item_id": item, "version": 1, "category": "未分类"})
    path = tmp_path / "failed.xlsx"
    sheet(
        path,
        ["耗材名称", "规格", "数量", "单位", "实验室", "位置"],
        [
            ["新物品", "", 10, "个", "实验室", "A1"],
            ["玻璃烧杯", "100mL", 3, "个", "实验室", "A1"],
        ],
    )
    preview = flow.preview_import(db, path, path.name, "add")
    operation(db, item, "consume", 1)
    count = db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0]
    with pytest.raises(stock.Conflict):
        write(db, "import", {"preview_id": preview["preview_id"]})
    assert db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == count
    assert stock.view(db, item)["ready"] == "99"


def test_whole_cabinet_replaces_only_selected_subject_and_preserves_shared_reference(db, tmp_path):
    from consumable_assistant.teacher_uploads import batch_detail, references

    def item(name, cabinet, quantity, category="普通化学"):
        item_id = make_item(db, name, quantity=quantity, location=cabinet)
        db.execute("UPDATE inventory_items SET category=? WHERE id=?", (category, item_id))
        return item_id

    shared = item("烧杯", "A1、A2", 10)
    omitted = item("玻璃棒", "A1", 8)
    elsewhere = item("玻璃棒", "A2", 6)
    other_subject = item("漏斗", "A1", 7, "有机化学")
    path = tmp_path / "count.xlsx"
    sheet(path, ["耗材名称", "规格", "单位", "数量"], [["烧杯", "100mL", "个", 4]])
    scope = {"category": "普通化学", "lab": "实验室", "location_code": "A1"}
    partial = flow.preview_import(db, path, path.name, "count", **scope)
    assert [(row["id"], row["action"]) for row in partial["affected"]] == [(shared, "reference")]
    full = flow.preview_import(db, path, path.name, "count_full", **scope)
    assert {(row["id"], row["action"]) for row in full["affected"]} == {(shared, "reference"), (omitted, "zero")}
    assert stock.view(db, shared)["ready"] == "10"
    write(db, "import", {"preview_id": full["preview_id"]})
    matches = [row for row in references(db, "普通化学", "烧杯") if row["file_id"] is None]
    assert [(row["location_code"], row["original_quantity"], row["counted"]) for row in matches] == [
        ("A1", "10", True), ("A2", "10", False),
    ]
    assert stock.view(db, shared)["active"] == 0
    assert [stock.view(db, value)["ready"] for value in (shared, omitted, elsewhere, other_subject)] == ["0", "0", "6", "7"]
    details = {row["item_id"]: row for row in batch_detail(db, full["preview_id"])}
    assert details[shared]["status"] == "需重新清点" and details[omitted]["status"] == "可撤销"
    with pytest.raises(ValueError):
        write(db, "undo_batch", {"batch_id": full["preview_id"], "item_ids": [shared]})
    write(db, "undo_batch", {"batch_id": full["preview_id"], "item_ids": [omitted]})
    assert stock.view(db, omitted)["ready"] == "8"


def test_restore_directly_or_by_verified_partial_count(db, tmp_path):
    from consumable_assistant.teacher_uploads import archived_items

    scope = {"category": "普通化学", "lab": "实验室", "location_code": "A1"}
    item_id = flow.create_item(db, {**scope, "item_name": "烧杯", "spec": "100mL", "unit": "个"})
    db.commit()
    write(db, "archive_item", {"item_id": item_id, "version": 1, "note": "暂时停用"})
    assert [row["id"] for row in archived_items(db)] == [item_id]
    write(db, "restore_item", {"item_id": item_id, "version": 2, "note": "重新使用"})
    assert stock.view(db, item_id)["active"] == 1
    write(db, "archive_item", {"item_id": item_id, "version": 3, "note": "清点前停用"})
    path = tmp_path / "count.xlsx"
    sheet(path, ["耗材名称", "规格", "单位", "数量"], [["烧杯", "100毫升", "个", 4]])
    batch = flow.preview_import(db, path, path.name, "count", **scope)
    assert batch["rows"][0]["restore"]
    write(db, "import", {"preview_id": batch["preview_id"]})
    assert stock.view(db, item_id)["ready"] == "4"
    write(db, "undo_batch", {"batch_id": batch["preview_id"], "item_ids": [item_id]})
    assert stock.view(db, item_id)["active"] == 0


def test_empty_full_count_requires_headers_and_rejects_late_inventory(db, tmp_path):
    scope = {"category": "普通化学", "lab": "实验室", "location_code": "A1"}
    item_id = flow.create_item(db, {**scope, "item_name": "烧杯", "unit": "个"})
    operation(db, item_id, "inbound", 3)
    path = tmp_path / "empty.xlsx"
    sheet(path, ["耗材名称"], [])
    with pytest.raises(ValueError, match="表头"):
        flow.preview_import(db, path, path.name, "count_full", **scope)
    sheet(path, ["耗材名称", "数量", "数量单位"], [])
    batch = flow.preview_import(db, path, path.name, "count_full", **scope)
    assert [row["id"] for row in batch["affected"]] == [item_id]
    added = flow.create_item(db, {**scope, "item_name": "量筒", "unit": "个"})
    operation(db, added, "inbound", 4)
    with pytest.raises(stock.Conflict):
        write(db, "import", {"preview_id": batch["preview_id"]})
    assert stock.view(db, item_id)["ready"] == "3"
    latest = flow.preview_import(db, path, path.name, "count_full", **scope)
    write(db, "import", {"preview_id": latest["preview_id"]})
    assert [stock.view(db, value)["ready"] for value in (item_id, added)] == ["0", "0"]


def test_workbook_metadata_resave_warns_only_for_resolved_repeated_usage(db, tmp_path):
    from openpyxl import load_workbook

    item = make_item(db, quantity=18)
    path = tmp_path / "lesson.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "使用方式"], [
        ["玻璃烧杯", "100mL", 2, "个", "消耗"],
        ["不存在的耗材", "10mL", 4, "个", "消耗"],
    ])
    original = flow.preparation(db, path, "普通化学")
    assert original["rows"][1]["status"] == "需要确认匹配" and original["rows"][1]["purchase_quantity"] is None
    write(db, "prepare", {"preview_id": original["preview_id"], "selected_rows": [2]})
    book = load_workbook(path)
    book.properties.creator = "不同的工作簿属性"
    book.save(path)
    book.close()
    updated = flow.preparation(db, path, "普通化学")
    assert updated["rows"][0]["previously_consumed"]
    payload = {"preview_id": updated["preview_id"], "selected_rows": [2]}
    with pytest.raises(ValueError, match="再次登记原因"):
        write(db, "prepare", payload)
    write(db, "prepare", {**payload, "repeat_reason": "下一班学生实际取用"})
    assert stock.view(db, item)["ready"] == "14"
