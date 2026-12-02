"""允收料號 partno 與 store 料號存取的測試（PNO-01～06）。"""

import pytest

from app.flatness import partno
from app.flatness.store import MemoryStore


def probes(*cells):
    """依 (排,點) 產生探頭 dict（預設 ±0.2、啟用）。"""
    return [{"id": i + 1, "row": r, "point": pt, "upper": 0.2, "lower": -0.2, "enabled": True}
            for i, (r, pt) in enumerate(cells)]


def pos(r, pt, up, lo):
    return {"row": r, "point": pt, "upper": up, "lower": lo}


# --- 驗證（PNO-01、PNO-06 格式）---
def test_validate_ok():
    clean, errs = partno.validate_positions([pos(1, 1, 0.3, -0.1), pos(1, 2, 0.2, -0.2)])
    assert errs == []
    assert clean[0] == pos(1, 1, 0.3, -0.1)


def test_validate_lower_gt_upper():
    _, errs = partno.validate_positions([pos(1, 1, -0.1, 0.1)])
    assert errs


def test_validate_out_of_range():
    _, errs = partno.validate_positions([pos(1, 1, 60.0, 0.0)])
    assert errs


def test_validate_step_not_tenth():
    _, errs = partno.validate_positions([pos(1, 1, 0.25, 0.0)])
    assert errs


def test_validate_duplicate_position():
    _, errs = partno.validate_positions([pos(1, 1, 0.2, -0.2), pos(1, 1, 0.3, -0.1)])
    assert errs


def test_validate_bad_row():
    _, errs = partno.validate_positions([pos(0, 1, 0.2, -0.2)])
    assert errs


def test_validate_empty():
    _, errs = partno.validate_positions([])
    assert errs


def test_validated_raises():
    with pytest.raises(partno.PartError):
        partno.validated([pos(1, 1, -1.0, 1.0)])


# --- overlay 子集檢查（PNO-03、PNO-G1）---
def test_overlay_all_match():
    pr = probes((1, 1), (1, 2), (2, 1), (2, 2))
    positions = [pos(1, 1, 0.3, -0.1), pos(1, 2, 0.2, -0.2), pos(2, 1, 0.2, -0.2)]
    mpos = partno.machine_positions(pr)
    assert partno.missing_positions(positions, mpos) == []
    partno.apply_overlay(positions, pr)
    from app.flatness import positions as pos_mod
    by = {p["id"]: p for p in pr}                      # 停用者位置會被清為未定，故以 ID 索引
    assert by[1]["upper"] == 0.3 and by[1]["lower"] == -0.1 and pos_mod.is_enabled(by[1])
    assert not pos_mod.is_enabled(by[4])               # 料號未含 (2,2) → 停用
    assert by[4].get("row") is None and by[4].get("point") is None   # 停用者位置改為未定（PDT-03）


def test_overlay_missing_position():
    pr = probes((1, 1), (1, 2), (2, 1), (2, 2))  # 只有 2 排
    positions = [pos(1, 1, 0.2, -0.2), pos(3, 1, 0.2, -0.2)]
    assert partno.missing_positions(positions, partno.machine_positions(pr)) == [{"row": 3, "point": 1}]


# --- 匯入兩道檢查與合併（PNO-06）---
def test_check_against_machine():
    machine = {(1, 1), (1, 2), (2, 1), (2, 2)}
    file_parts = {"A板": [pos(1, 1, 0.2, -0.2)], "F板": [pos(3, 1, 0.2, -0.2)]}
    bad = partno.check_against_machine(file_parts, machine)
    assert [b["name"] for b in bad] == ["F板"]
    assert bad[0]["missing"] == [{"row": 3, "point": 1}]


def test_merge_overwrite():
    file_parts = {"A板": [pos(1, 1, 0.4, 0.0)], "D板": [pos(1, 1, 0.2, -0.2)]}
    out = partno.merge(file_parts, existing_names={"A板", "B板"}, overwrite=True)
    assert set(out) == {"A板", "D板"}  # B板 未在回傳＝保留不動（不刪、不改）


def test_merge_keep_existing():
    file_parts = {"A板": [pos(1, 1, 0.4, 0.0)], "D板": [pos(1, 1, 0.2, -0.2)]}
    out = partno.merge(file_parts, existing_names={"A板"}, overwrite=False)
    assert set(out) == {"D板"}  # A板 略過


# --- Excel 匯入匯出（PNO-06）---
def test_xlsx_roundtrip(tmp_path):
    parts = {"B板": [pos(2, 1, 0.5, 0.0)],
             "A板": [pos(1, 1, 0.3, -0.1), pos(1, 2, 0.2, -0.2)]}
    f = tmp_path / "料號.xlsx"
    assert partno.write_xlsx(f, parts) == 2
    got = partno.read_xlsx(f)
    assert got["A板"] == parts["A板"]
    assert got["B板"] == parts["B板"]


def test_read_xlsx_rejects_bad(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(list(partno.IMPORT_COLUMNS))
    ws.append(["壞板", 1, 1, -0.1, 0.1])  # 下限 > 上限
    f = tmp_path / "bad.xlsx"
    wb.save(f)
    with pytest.raises(partno.PartError):
        partno.read_xlsx(f)


# --- store 料號存取（PNO-01、PNO-04）---
def test_store_parts_roundtrip():
    s = MemoryStore()
    assert s.list_parts() == []
    assert s.load_part("A板") is None
    assert s.part_exists("A板") is False
    s.save_parts({"A板": [pos(1, 1, 0.3, -0.1)], "B板": [pos(1, 1, 0.5, 0.0)]})
    assert s.list_parts() == ["A板", "B板"]
    assert s.part_exists("A板") is True
    assert s.load_part("A板") == [pos(1, 1, 0.3, -0.1)]
    s.save_parts({"A板": [pos(2, 2, 0.1, -0.1)]})  # 覆蓋 A板、B板 不動
    assert s.load_part("A板") == [pos(2, 2, 0.1, -0.1)]
    assert s.list_parts() == ["A板", "B板"]


def test_effective_views_overlay():  # PNO-02／03：套用生效料號後的定義與版面
    from app.flatness import lan
    from app.flatness.positions import Names
    pr = [{"id": i + 1, "description": desc, "row": r, "point": pt, "upper": 0.2, "lower": -0.2, "enabled": True}
          for i, (desc, (r, pt)) in enumerate(zip(["左", "左中", "右中", "右"],
                                                  [(1, 1), (1, 2), (2, 1), (2, 2)]))]
    dev = lan.LanDevice(mac="00:01:FC:DE:3A:75", status=lan.LIVE, ipv4="192.168.10.11",
                        config={"key": "row-1", "name": "前排", "max_probes": 4, "probes": pr})
    positions = [pos(1, 1, 0.3, -0.1), pos(2, 1, 0.2, -0.2)]  # 只對上 id1、id3
    defn, layout = partno.effective_views([dev], Names.default(), positions)
    std = lan.standards(defn)["row-1"]
    assert (std[1].lower, std[1].upper) == (-0.1, 0.3)          # id1 (1,1) 套料號上下限
    enabled = {p["id"] for p in layout["dl_en1"][0]["probes"]}
    assert enabled == {1, 3}                                     # id2、id4 不在料號 → 停用、不顯示
    assert dev.config["probes"][0]["upper"] == 0.2              # 原 devices 不被改動（overlay 用深複製）


def test_store_state_roundtrip():  # PNO-02：生效料號重開機後記住
    s = MemoryStore()
    assert s.get_state("active_part") is None
    s.set_state("active_part", "A板")
    assert s.get_state("active_part") == "A板"
    s.set_state("active_part", "")  # 手動模式
    assert s.get_state("active_part") == ""


def test_store_delete_part():  # PNO-04：刪除料號
    from app.flatness.store import MemoryStore
    st = MemoryStore()
    st.save_parts({"A板": [pos(1, 1, 0.2, -0.2)], "B板": [pos(1, 2, 0.2, -0.2)]})
    assert st.delete_part("A板") is True
    assert st.list_parts() == ["B板"]
    assert st.load_part("A板") is None
    assert st.delete_part("A板") is False        # 已不存在 → False，不報錯


def test_overlay_disables_cleanly():  # PNO-03：停用的探頭不可留著位置（PDT-03），也不可留舊的 tolerance
    from app.flatness import positions as pos_mod
    pr = probes((1, 1), (1, 2), (1, 3))
    for p in pr:
        p["tolerance"] = 0.5                      # 舊欄位：不可與 upper／lower 併用
    partno.apply_overlay([pos(1, 1, 0.3, -0.3)], pr)
    assert pos_mod.is_enabled(pr[0]) and pr[0]["upper"] == 0.3 and "tolerance" not in pr[0]
    for p in pr[1:]:                              # 料號沒涵蓋 → 停用且位置改為未定
        assert not pos_mod.is_enabled(p)
        assert p.get("row") is None and p.get("point") is None
