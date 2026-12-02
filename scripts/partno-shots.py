"""產生「允收料號（PNO）」操作說明的畫面截圖：示範資料、不連線真機、不寫資料庫。

執行：QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/partno-shots.py
輸出：docs/manual/images/pn-*.png
"""
import sys
from pathlib import Path
from unittest import mock

sys.path[:0] = ["app", "tests"]
import test_ui  # noqa: E402
from helpers import sample_devices  # noqa: E402
from test_ui import pump  # noqa: E402

OUT = Path("docs/manual/images")
CELLS = ((1, 1), (1, 2), (2, 1), (2, 2))


def part(upper, lower, cells=CELLS):
    return [{"row": r, "point": p, "upper": upper, "lower": lower} for r, p in cells]


class Shots(test_ui.UiBase):
    def runTest(self):
        from flatness import lan, measure, partno, positions
        from flatness.ui import settings_dialog as sd
        from flatness.ui import widgets
        from flatness.ui.main_window import MainWindow
        from flatness.ui.settings_dialog import SettingsDialog

        devs = sample_devices()
        rows = {"row-1": 1, "row-2": 2, "row-3": 3}
        for d in devs:
            if d.is_dl_en1 and d.config:
                for p in d.config["probes"]:
                    p.update(zero_offset=-0.3219, zeroed_at="2026-10-08T08:30:00", tolerance=0.2)
                    if d.status == lan.LIVE and d.config["key"] in rows:
                        positions.set_pos(p, rows[d.config["key"]], p["id"])
        be = self.make_backend(devs)
        old = be.load_devices()
        be.apply(old, [d.copy() for d in old],
                 names=positions.Names(("前排", "中排", "後排", "排4", "排5"), positions.DEFAULT_POINTS))
        be.store.save_parts({"A板-標準": part(0.2, -0.2), "B板-嚴格": part(0.1, -0.1),
                             "C板-寬鬆": part(0.4, -0.4)})

        def shot(name, widget, wait=0.25):
            pump(self.app, wait)
            widget.grab().save(str(OUT / f"{name}.png"))
            print("saved", name)

        # ---- 主畫面頂端提示（PNO-02）：手動設定（灰）／料號（綠）
        w = MainWindow(be, lambda defn: measure.DemoStation(defn, lan.standards(defn), seed=3, delay=0.05),
                       countdown=0.5, redetect=10)
        w.resize(1920, 1080)
        w.show()
        pump(self.app, 0.3)
        shot("pn-badge-manual", w._top)
        be.set_active_part("A板-標準")
        pump(self.app, 0.2)
        shot("pn-badge-part", w._top)
        be.set_active_part("")
        pump(self.app, 0.2)

        # ---- 設定頁：手動設定（料號列隱藏）／料號設定（料號列顯示、生效料號）
        s = SettingsDialog(be)
        s.enter_edit()
        s.resize(1920, 1080)
        s.show()
        live = next(d for d in devs if d.status == lan.LIVE)
        s.select(live.mac)
        pump(self.app, 0.2)
        shot("pn-manual", s.detail)
        s.part_combo.setCurrentText("A板-標準")
        s._set_part_mode(True)
        shot("pn-mode", s.detail)

        # ---- 另存為料號（輸入框）與同名覆蓋確認（PNO-04）
        with mock.patch.object(widgets.TextInputDialog, "exec",
                               lambda dlg: (shot("pn-saveas", dlg), 2)[1]):
            s._part_saveas()
        with mock.patch.object(sd, "ask_text", lambda *a, **k: "A板-標準"), \
             mock.patch.object(widgets.MessageDialog, "exec",
                               lambda dlg: (shot("pn-overwrite", dlg), 2)[1]):
            s._part_saveas()

        # ---- 刪除料號確認（PNO-04）：刪的是生效料號時多一段警告
        with mock.patch.object(widgets.MessageDialog, "exec",
                               lambda dlg: (shot("pn-delete", dlg), 2)[1]):
            s._part_delete()
        be.store.save_parts({"A板-標準": part(0.2, -0.2)})     # 還原，後面還要用
        s._part_refresh()

        # ---- 位置對不上：載入告警（PNO-03）
        be.store.save_parts({"D板-位置不符": part(0.2, -0.2, CELLS + ((5, 5),))})
        s._part_refresh()
        with mock.patch.object(widgets.MessageDialog, "exec",
                               lambda dlg: (shot("pn-subset-warn", dlg), 1)[1]):
            s.part_combo.setCurrentText("D板-位置不符")     # 料號模式下換料號即觸發子集檢查
            s._part_load()

        # ---- 匯出選取器（PNO-06）：預設全不勾、可搜尋、全選／全不選
        with mock.patch.object(sd.QDialog, "exec", lambda dlg: (shot("pn-export", dlg), 0)[1]):
            s._part_export()

        # ---- 匯入：與機台不符 → 整批中止（PNO-06）
        tmp = Path(OUT).parent / ".pn-shots"
        tmp.mkdir(exist_ok=True)
        bad = tmp / "不符.xlsx"
        partno.write_xlsx(bad, {"E板-九排": part(0.2, -0.2, ((9, 9),)), "F板-七排": part(0.2, -0.2, ((7, 1),))})
        with mock.patch.object(sd, "pick_path", lambda *a, **k: str(bad)), \
             mock.patch.object(widgets.MessageDialog, "exec",
                               lambda dlg: (shot("pn-import-abort", dlg), 1)[1]):
            s._part_import()

        # ---- 匯入：已存在料號 → 覆蓋彙總（PNO-06）
        ok = tmp / "可匯入.xlsx"
        partno.write_xlsx(ok, {"A板-標準": part(0.3, -0.3), "G板-新": part(0.2, -0.2)})
        with mock.patch.object(sd, "pick_path", lambda *a, **k: str(ok)), \
             mock.patch.object(widgets.MessageDialog, "exec",
                               lambda dlg: (shot("pn-import-merge", dlg), 3)[1]):
            s._part_import()

        s._ask = lambda *a, **k: True
        s.close()
        w.close()
        for f in tmp.iterdir():
            f.unlink()
        tmp.rmdir()


t = Shots()
t.setUpClass()
t.runTest()
