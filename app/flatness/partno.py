"""允收料號（PNO-01～06）：料號 = 各位置（排,點）的上下限。

料號以位置（排,點）為鍵、跨機通用（不綁探頭 ID，ID 依放大器串接順序每台不同）；不含校準。
本模組只處理資料模型、驗證、套用到探頭（overlay，PNO-03）、以及 USB Excel 匯入匯出（PNO-06）；
資料庫存取見 store，UI 見 settings_dialog。判定仍走 measure.judge（overlay 只改探頭的上下限與啟用）。
"""

from __future__ import annotations

import logging

from .bootp import LIMIT_MAX, LIMIT_MIN

log = logging.getLogger(__name__)

IMPORT_COLUMNS = ("料號", "第幾排", "第幾點", "上限", "下限")
NAME_MAX = 64
POS_MAX = 99  # 第幾排／第幾點的合理上限（防呆；實機版面另由 POS-10 限制）


class PartError(ValueError):
    """料號資料不合法（PNO-01 驗證、PNO-06 匯入格式驗證）。"""


def clean_name(name) -> str:
    """料號名稱正規化：去頭尾空白、截到 NAME_MAX。"""
    return str("" if name is None else name).strip()[:NAME_MAX]


def _round1(v: float) -> float:
    """四捨五入到 0.1。"""
    return round(float(v) * 10) / 10


def valid_limit(v) -> bool:
    """上下限須為 −50～50 mm 且為 0.1 的倍數（JDG-06 rev2）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return False
    return LIMIT_MIN <= f <= LIMIT_MAX and abs(f * 10 - round(f * 10)) < 1e-6


def validate_positions(positions) -> tuple[list[dict], list[str]]:
    """驗證並正規化料號的位置列表（PNO-01）。

    回傳 (正規化後的 [{row,point,upper,lower}], 錯誤訊息列表)；錯誤非空即不合法。
    檢查：欄位齊全且為數字、排／點為正整數、同料號內 (排,點) 唯一、上下限在範圍且 0.1 倍數、下限 ≤ 上限。
    """
    out: list[dict] = []
    errors: list[str] = []
    seen: set[tuple[int, int]] = set()
    rows = list(positions or [])
    if not rows:
        errors.append("沒有任何位置")
    for i, p in enumerate(rows, 1):
        try:
            r, pt = int(p["row"]), int(p["point"])
            up, lo = float(p["upper"]), float(p["lower"])
        except (KeyError, TypeError, ValueError):
            errors.append(f"第 {i} 列：欄位缺漏或非數字")
            continue
        if not (1 <= r <= POS_MAX) or not (1 <= pt <= POS_MAX):
            errors.append(f"第 {i} 列：第幾排／第幾點須為正整數")
        if (r, pt) in seen:
            errors.append(f"第 {i} 列：位置 排{r}·點{pt} 重複")
        seen.add((r, pt))
        if not valid_limit(up) or not valid_limit(lo):
            errors.append(f"第 {i} 列：上下限須在 {LIMIT_MIN:g}~{LIMIT_MAX:g} mm、0.1 的倍數")
        elif lo > up:
            errors.append(f"第 {i} 列：下限（{lo:g}）大於上限（{up:g}）")
        else:
            out.append({"row": r, "point": pt, "upper": _round1(up), "lower": _round1(lo)})
    return out, errors


def validated(positions) -> list[dict]:
    """驗證位置，不合法時拋 PartError（供儲存單一料號時用）。"""
    clean, errors = validate_positions(positions)
    if errors:
        raise PartError("；".join(errors))
    return clean


def pos_map(positions) -> dict[tuple[int, int], tuple[float, float]]:
    """位置 → (下限, 上限)；保持原順序。"""
    return {(int(p["row"]), int(p["point"])): (float(p["lower"]), float(p["upper"])) for p in positions or []}


def machine_positions(probes) -> set[tuple[int, int]]:
    """機台現況：所有已設定位置（排,點）的探頭（跨設備攤平後傳入）。"""
    out = set()
    for p in probes or []:
        r, pt = p.get("row"), p.get("point")
        if r and pt:
            out.add((int(r), int(pt)))
    return out


def missing_positions(positions, machine_pos) -> list[dict]:
    """料號中機台沒有的位置（PNO-03／PNO-06 第二道比對）；保持料號順序，供告警列出。"""
    return [{"row": r, "point": pt} for (r, pt) in pos_map(positions) if (r, pt) not in set(machine_pos)]


def apply_overlay(positions, probes) -> None:
    """把料號上下限套到探頭（PNO-03，就地修改工作副本，不寫回 dl_en1_config）：
    位置對上的探頭設料號上下限並啟用，其餘探頭停用。呼叫端須先確認 missing_positions 為空才套用。
    """
    from . import positions as pos_mod

    pm = pos_map(positions)
    for p in probes or []:
        r, pt = p.get("row"), p.get("point")
        key = (int(r), int(pt)) if r and pt else None
        if key in pm:
            p["lower"], p["upper"] = pm[key]
            p.pop("tolerance", None)      # 舊欄位不可與 upper／lower 併用（DEF 驗證）
            pos_mod.set_enabled(p, True)
        else:
            pos_mod.set_enabled(p, False)  # 停用的探頭位置一併改為未定（PDT-03），否則設定頁會判定為錯誤


def effective_views(devices, names, positions):
    """套用生效料號 overlay 後的 (定義檔, 主畫面版面)（PNO-02／03）。

    就地覆寫傳入 devices 的深複製（不動原 devices、不寫回 dl_en1_config）：對上的位置設料號上下限並啟用、
    其餘探頭停用；再由 lan.definition_from／screen_layout 重建，使判定（standards）與主畫面都依生效料號。
    """
    import copy

    from . import lan
    devs = [copy.deepcopy(d) for d in devices]
    probes = [p for d in devs for p in ((getattr(d, "config", None) or {}).get("probes") or [])]
    apply_overlay(positions, probes)
    return lan.definition_from(devs, names), lan.screen_layout(devs, names)


def check_against_machine(file_parts, machine_pos) -> list[dict]:
    """PNO-06 第二道：回傳與機台不符的料號 [{name, missing:[{row,point}]}]（依名稱排序，只列不支援的）。"""
    mpos = set(machine_pos)
    bad = []
    for name in sorted(file_parts, key=str):
        miss = missing_positions(file_parts[name], mpos)
        if miss:
            bad.append({"name": name, "missing": miss})
    return bad


def merge(file_parts, existing_names, overwrite) -> dict[str, list[dict]]:
    """PNO-06 合併 upsert：回傳要寫入的 {料號: positions}。
    overwrite=True 全部寫入（覆蓋已存在）；False 只寫新料號（略過重複）；一律不刪除檔案未含的既有料號。
    """
    existing = set(existing_names or ())
    if overwrite:
        return dict(file_parts)
    return {n: p for n, p in file_parts.items() if n not in existing}


def _cell(row, i):
    return row[i] if row is not None and i < len(row) else None


def read_xlsx(path) -> dict[str, list[dict]]:
    """讀料號 Excel → {料號: positions}（PNO-06 第一道格式驗證）。
    欄位順序：料號／第幾排／第幾點／上限／下限。任一列不合法即整批拒絕（拋 PartError 並列出問題）。
    """
    from openpyxl import load_workbook
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # 檔案損壞／非 xlsx
        raise PartError(f"無法讀取 Excel 檔：{exc}") from exc
    try:
        data = list(wb.active.iter_rows(values_only=True))
    finally:
        wb.close()
    if not data:
        raise PartError("檔案是空的")
    start = 1 if clean_name(_cell(data[0], 0)) == "料號" else 0
    grouped: dict[str, list[dict]] = {}
    errors: list[str] = []
    for n, row in enumerate(data[start:], start=start + 1):
        if row is None or all(c is None or str(c).strip() == "" for c in row[:5]):
            continue
        name = clean_name(_cell(row, 0))
        if not name:
            errors.append(f"第 {n} 列：料號名稱空白")
            continue
        grouped.setdefault(name, []).append(
            {"row": _cell(row, 1), "point": _cell(row, 2), "upper": _cell(row, 3), "lower": _cell(row, 4)})
    if not grouped and not errors:
        errors.append("沒有任何料號資料")
    out: dict[str, list[dict]] = {}
    for name, poss in grouped.items():
        clean, errs = validate_positions(poss)
        if errs:
            errors += [f"料號「{name}」{e}" for e in errs]
        else:
            out[name] = clean
    if errors:
        head = "；".join(errors[:15])
        raise PartError(head + (f"…（共 {len(errors)} 處）" if len(errors) > 15 else ""))
    return out


def write_xlsx(path, parts: dict) -> int:
    """寫料號 Excel（PNO-06 匯出）：依料號名稱排序；欄位料號／第幾排／第幾點／上限／下限；不含校準。回傳料號數。"""
    import os
    from pathlib import Path

    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "料號允收標準"
    ws.append(list(IMPORT_COLUMNS))
    for c in ws[1]:
        c.font = Font(bold=True)
    for name in sorted(parts, key=str):
        for p in sorted(parts[name], key=lambda x: (int(x["row"]), int(x["point"]))):
            ws.append([name, int(p["row"]), int(p["point"]), float(p["upper"]), float(p["lower"])])
            r = ws.max_row
            ws.cell(r, 4).number_format = "0.0"
            ws.cell(r, 5).number_format = "0.0"
    ws.column_dimensions["A"].width = 18
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    try:  # 先寫暫存檔再改名：寫到一半失敗（拔隨身碟）不留下不完整的檔
        wb.save(tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return len(parts)
