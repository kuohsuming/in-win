"""畫面測試（offscreen）：設備設定對話框（5.10）與主畫面流程（5.1～5.5、MEA、UI-02）。"""

import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from helpers import NET, ROOT, by_mac, sample_devices

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QLabel
except ImportError:  # 沒有 PySide6 的環境略過
    QApplication = QLabel = Qt = None


def pump(app, sec=0.05):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


@unittest.skipIf(QApplication is None, "需要 PySide6")
class UiBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        from flatness.ui import theme
        theme.load_fonts()
        cls.app.setStyleSheet(theme.qss())
        from flatness import bootp_watch  # DSC-22 ②：不讀本機真正的 dnsmasq 主設定與租約檔
        bootp_watch.CONF_PATH = bootp_watch.LEASE_PATH = "/nonexistent/flatness-test"

    def make_backend(self, devices=None, probe_result=None):
        from flatness import config, netinfo, sync
        from flatness.backend import Backend
        from flatness.store import MemoryStore
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        cfg = config.load(ROOT / "installer" / "config.toml")
        cfg.engineer_password_sha256 = config.password_hash("1234")
        self.probes = []

        def probe(ip, ifname, own):
            self.probes.append(ip)
            return probe_result(ip) if probe_result else netinfo.ProbeResult(ip, netinfo.FREE)
        self.store = MemoryStore(sample_devices() if devices is None else devices)
        be = Backend(cfg, self.store, sync.Files(base / "dl-en1.json", base / "dl-en1.hosts"), None,
                     equip_net=NET, probe=probe)
        be.start()
        self.addCleanup(self.tmp.cleanup)
        return be


class SettingsDialogTest(UiBase):
    def setUp(self):
        from flatness.ui.settings_dialog import SettingsDialog
        self.be = self.make_backend()
        self.dlg = SettingsDialog(self.be)
        self.dlg._ask = lambda text: True
        self.warnings = []
        self.dlg._warn = self.warnings.append
        self.saved = []
        self.dlg.saved.connect(lambda r, p: self.saved.append((r, p)))
        self.dlg.enter_edit()

    def tearDown(self):
        self.dlg.deleteLater()

    def test_list_and_detail_panels_equal_width(self):  # 5.10：兩欄均分寬度
        from PySide6.QtWidgets import QFrame
        self.dlg.resize(1920, 1080)
        self.dlg.show()
        pump(self.app, 0.1)
        self.dlg.select(sample_devices()[0].mac)
        pump(self.app, 0.1)
        widths = [f.width() for f in self.dlg.findChildren(QFrame, "panel2") if f.isVisible()][:2]
        self.assertEqual(len(widths), 2)
        self.assertLessEqual(abs(widths[0] - widths[1]), 1, widths)

    def type(self, widget, text):
        widget.setText(text)
        widget.textEdited.emit(text)

    def save(self):
        self.assertTrue(self.dlg.btn_save.isEnabled(), [i.text() for i in self.dlg.issues])
        self.dlg.btn_save.click()
        self.assertEqual(self.dlg.pages.currentIndex(), 2)
        self.dlg.btn_commit.click()

    def test_password_required(self):  # UPL-01
        from flatness.ui.settings_dialog import SettingsDialog
        d = SettingsDialog(self.be)
        d.btn_pw_ok.click()
        self.assertTrue(d.pw_edit.property("error"))
        d.pw_edit.setText("wrong")
        d.btn_pw_ok.click()
        self.assertEqual(d.pages.currentIndex(), 0)
        self.assertIn("密碼錯誤", d.pw_msg.text())
        d.pw_edit.setText("1234")
        d.btn_pw_ok.click()
        self.assertEqual(d.pages.currentIndex(), 1)

    def test_list_order_and_no_add_or_mac_edit(self):  # DSC-02、DSC-16
        macs = [self.dlg.table.item(r, 3).text() for r in range(self.dlg.table.rowCount())]
        self.assertEqual(macs[0], "00:01:FC:12:39:A0")  # 不明設備在最前
        self.assertEqual(macs[1:4], ["00:01:FC:DE:3A:75", "00:01:FC:DE:3A:76", "00:01:FC:DE:3A:77"])
        self.assertIn("有 1 台不明設備", self.dlg.list_hint.text())
        texts = [b.text() for b in self.dlg.findChildren(type(self.dlg.btn_save))]
        self.assertFalse(any("新增設備" in t for t in texts))  # 「刪除」為 DSC-18，允許
        from PySide6.QtWidgets import QLineEdit
        self.assertFalse(any(e.objectName() == "mac" for e in self.dlg.findChildren(QLineEdit)))

    def test_classify_unknown_as_live_and_save(self):  # DSC-03-G1、EDT-01
        d = self.dlg
        d.select("00:01:FC:12:39:A0")
        d.status_box.setCurrentIndex(1)  # DL-EN1 使用中
        self.assertEqual(d.ip_edit.text(), "192.168.10.14")  # DSC-08 預設 IP
        # 位置預設最小的空位（EDT-05）：第 1～3 排已佔用；已停用的舊機（第 4 排）不佔用
        self.assertEqual(d.row_box.currentData(), "row-4")
        model = d.row_box.model()
        self.assertFalse(model.item(d.row_box.findData("row-1")).isEnabled())  # 每排一台
        self.assertIn("前排", d.row_box.itemText(d.row_box.findData("row-1")))
        self.assertTrue(model.item(d.row_box.findData("row-5")).isEnabled())
        # 有變更儲存鍵就可按（EDT-04）；排名稱未填 → 按下列出錯誤，不進入確認頁、不寫入
        self.assertTrue(d.btn_save.isEnabled())
        self.assertIn("有 1 項錯誤，儲存前須修正", d.save_hint.text())
        self.assertIn("DL-EN1 名稱", d.save_hint.toolTip())
        d.btn_save.click()
        self.assertEqual(d.pages.currentIndex(), 1)
        self.assertIn("設定有 1 項錯誤，請修正後再儲存", self.warnings[-1])
        self.assertEqual(by_mac(self.store.load())["00:01:FC:12:39:A0"].status, "unclassified")
        d.row_box.setCurrentIndex(d.row_box.findData("row-5"))
        self.type(d.name_edit, "加排")
        pump(self.app, 0.2)
        self.assertEqual(d.save_hint.text(), "")
        self.assertEqual(self.probes, ["192.168.10.14"])  # 新 IP 已探測
        self.save()
        self.assertEqual(len(self.saved), 1)
        result, preview = self.saved[0]
        self.assertEqual([x["key"] for x in result.definition["dl_en1"]], ["row-1", "row-2", "row-3", "row-5"])
        self.assertIn("row-5", Path(self.tmp.name, "dl-en1.hosts").read_text())
        self.assertEqual(by_mac(self.store.load())["00:01:FC:12:39:A0"].config["name"], "加排")
        self.assertEqual(preview.no_standard, [])  # JDG-06：每個探頭都有允許誤差（預設 0.5 mm）

    def test_probe_count_drives_list_and_saves(self):  # EDT-06
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        from flatness.ui.settings_dialog import P_DESC
        d.max_spin.setValue(6)                                  # 增加：末端新增「探頭 5」「探頭 6」
        rows = [(d.probe_table.item(r, 0).text(), d.probe_table.item(r, P_DESC).text())
                for r in range(d.probe_table.rowCount())]
        self.assertEqual(rows[-2:], [("5", "探頭 5"), ("6", "探頭 6")])
        self.assertTrue(d.btn_save.isEnabled())
        self.assertEqual(d.issues, [])
        d.probe_table.setCurrentCell(1, P_DESC)                 # PDT-05：中間的探頭不能刪除
        self.assertFalse(d.btn_probe_del.isEnabled())
        self.assertIn("取消啟用", d.btn_probe_del.toolTip())
        d.probe_table.setCurrentCell(5, P_DESC)                 # 最後一支可以刪除
        d.btn_probe_del.click()
        self.assertEqual(d.max_spin.value(), 5)
        self.assertEqual([d.probe_table.item(r, 0).text() for r in range(5)], ["1", "2", "3", "4", "5"])
        self.assertFalse(d.probe_table.item(0, 0).flags() & Qt.ItemIsEditable)  # ID 不可手動修改
        self.save()
        cfg = by_mac(self.store.load())["00:01:FC:DE:3A:76"].config
        self.assertEqual(cfg["max_probes"], 5)
        self.assertEqual([p["description"] for p in cfg["probes"]], ["左", "左中", "右中", "右", "探頭 5"])

    def test_probe_limits_select(self):  # JDG-06：每個探頭的上限、下限，預設 +0.2／−0.2 mm
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        from flatness.ui.settings_dialog import P_UP, P_LO
        self.assertEqual(d.probe_table.horizontalHeaderItem(P_UP).text(), "上限")
        self.assertEqual(d.probe_table.horizontalHeaderItem(P_LO).text(), "下限")
        up, lo = d.probe_table.cellWidget(1, P_UP), d.probe_table.cellWidget(1, P_LO)
        self.assertEqual((up.value(), lo.value()), (0.2, -0.2))  # 固定輸入框（JDG-06 rev3）
        self.assertFalse(d.is_dirty())                          # 未設定視為預設，開啟時不算變更
        up.setValue(0.5)
        lo.setValue(-0.1)
        self.assertTrue(d.is_dirty())
        d.btn_save.click()
        text = d.preview.summary() + str(d.preview.items[0].lines)
        self.assertIn("第 2 台 中排 左中（ID 2）上限：+0.2 mm → +0.5 mm", text)
        self.assertIn("下限：-0.2 mm → -0.1 mm", text)
        d.btn_commit.click()
        probes = by_mac(self.store.load())["00:01:FC:DE:3A:76"].config["probes"]
        self.assertEqual((probes[1]["upper"], probes[1]["lower"]), (0.5, -0.1))
        self.assertNotIn("upper", probes[0])                   # 預設不寫入
        self.assertNotIn("lower", probes[0])
        std = self.be.standards()["row-2"]
        self.assertEqual(((std[1].lower, std[1].upper), (std[2].lower, std[2].upper)), ((-0.2, 0.2), (-0.1, 0.5)))
        d.select("00:01:FC:DE:3A:76")
        self.assertEqual((d.probe_table.cellWidget(1, P_UP).value(),
                          d.probe_table.cellWidget(1, P_LO).value()), (0.5, -0.1))

    def test_free_limit_locked_on(self):  # JDG-06（2026-12-02）：移除勾選框、上下限一律為輸入框
        from PySide6.QtWidgets import QDoubleSpinBox
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        from flatness.ui.settings_dialog import P_UP, P_LO
        self.assertFalse(hasattr(d, "chk_free_limits"))                      # 「自己輸入上下限」勾選框已移除
        up = d.probe_table.cellWidget(0, P_UP)
        self.assertIsInstance(up, QDoubleSpinBox)                            # 一律輸入框
        self.assertIsInstance(d.probe_table.cellWidget(0, P_LO), QDoubleSpinBox)
        self.assertEqual((up.value(), d.probe_table.cellWidget(0, P_LO).value()), (0.2, -0.2))
        self.assertFalse(d.is_dirty())
        up.setValue(60)                                                      # 夾在 +50
        self.assertEqual(up.value(), 50.0)
        up.setValue(0.3)                                                     # 非下拉常用值也能存
        self.assertTrue(d.is_dirty())
        d.btn_save.click()
        self.assertIn("第 2 台 中排 左（ID 1）上限：+0.2 mm → +0.3 mm",
                      d.preview.summary() + str(d.preview.items[0].lines))
        d.btn_commit.click()
        self.assertEqual(by_mac(self.store.load())["00:01:FC:DE:3A:76"].config["probes"][0]["upper"], 0.3)

    def _give_positions(self, cells=((1, 1), (1, 2), (2, 1), (2, 2)), upper=0.2, lower=-0.2):
        """機台本來就設成這些位置（同步 original，不算未儲存變更）。"""
        mac = sample_devices()[0].mac
        for p, (r, pt) in zip(self.dlg.work[mac].config["probes"], cells):
            p["row"], p["point"], p["upper"], p["lower"] = r, pt, upper, lower
        self.dlg.original = {m: d.copy() for m, d in self.dlg.work.items()}

    def test_part_bar_subset_and_activate(self):  # PNO-02／03：料號列載入、子集檢查、生效
        d = self.dlg
        self._give_positions()
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}],
                               "F板": [{"row": 3, "point": 1, "upper": 0.2, "lower": -0.2}]})
        d._part_refresh()
        self.assertEqual([d.part_combo.itemText(i) for i in range(d.part_combo.count())], ["A板", "F板"])
        self.assertTrue(d.btn_manual.isChecked())            # 手動模式：分段按下表達，右側狀態留白（不重複）
        self.assertEqual(d.part_active_label.text(), "")
        d.part_combo.setCurrentText("F板")            # 位置 (3,1) 機台沒有 → 擋下、不生效
        self.warnings.clear()
        d._part_load()
        self.assertTrue(self.warnings)
        self.assertEqual(self.be.active_part, "")
        d.part_combo.setCurrentText("A板")            # 位置都在機台 → 生效
        self.warnings.clear()
        d._part_load()
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.be.active_part, "A板")
        self.assertIn("A板", d.part_active_label.text())

    def test_part_saveas_collects_positions(self):  # PNO-04：另存為料號收集目前位置與上下限
        self._give_positions(upper=0.3, lower=-0.1)
        poss = self.dlg._current_positions()
        self.assertEqual(len(poss), 4)
        self.assertIn({"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}, poss)

    def test_part_saveas_prompts_and_saves(self):  # PNO-04：另存為料號用置中輸入框，存入料號表
        from unittest import mock
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self._give_positions(upper=0.3, lower=-0.1)
        with mock.patch.object(sd, "ask_text", lambda *a, **k: "型號-A"):
            d._part_saveas()
        self.assertIn("型號-A", self.store.list_parts())
        self.assertEqual(self.store.load_part("型號-A")[0]["upper"], 0.3)

    def test_part_save_requires_active(self):  # PNO-04：儲存回料號需有生效料號
        d = self.dlg
        self._give_positions()
        self.assertFalse(d.btn_part_save.isEnabled())       # 無生效料號 → 停用
        self.warnings.clear()
        d._part_save()
        self.assertTrue(self.warnings)                       # 告警：沒有生效料號
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}]})
        self.be.set_active_part("A板")
        d._part_refresh()
        self.assertTrue(d.btn_part_save.isEnabled())         # 生效後 → 啟用

    def test_part_mode_switch(self):  # PNO-02／05：手動/料號模式切換、料號模式停用裝置儲存
        d = self.dlg
        self._give_positions()
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}]})
        d._part_refresh()
        self.assertTrue(d.part_panel.isHidden())             # 手動模式：料號列隱藏
        d.part_combo.setCurrentText("A板")
        d._set_part_mode(True)                               # 切到料號設定：顯示料號列並直接載入選取那筆
        self.assertTrue(d.part_mode)
        self.assertFalse(d.part_panel.isHidden())
        self.assertEqual(self.be.active_part, "A板")
        self.assertTrue(d.btn_partmode.isChecked())
        d._update_buttons()                                  # 料號模式：裝置「儲存」停用、提示改走儲存回料號
        self.assertFalse(d.btn_save.isEnabled())
        self.assertIn("料號模式", d.save_hint.text())
        d._set_part_mode(False)                              # 切回手動 → 清生效、還原
        self.assertFalse(d.part_mode)
        self.assertEqual(self.be.active_part, "")
        self.assertTrue(d.btn_manual.isChecked())
        self.assertTrue(d.part_panel.isHidden())             # 切回手動：料號列再度隱藏

    def test_part_mode_warns_on_unsaved(self):  # 有未存的裝置編輯 → 切到料號設定先確認；取消則保留編輯
        from unittest import mock
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.type(d.name_edit, "改過的名稱")
        self.assertTrue(d.is_dirty())
        with mock.patch.object(sd, "show_message", lambda *a, **k: 0):   # 按「取消」
            d._set_part_mode(True)
        self.assertFalse(d.part_mode)                        # 留在手動設定
        self.assertTrue(d.part_panel.isHidden())
        self.assertTrue(d.is_dirty())                        # 未存的裝置編輯仍在
        self.assertEqual(d.name_edit.text(), "改過的名稱")

    def test_part_mode_exit_without_load_keeps_edits(self):  # 進了料號設定但沒料號可載 → 切回手動不重讀
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        d._set_part_mode(True)                               # 清單是空的 → 不會載入任何料號
        self.assertEqual(self.be.active_part, "")
        self.type(d.name_edit, "改過的名稱")
        d._set_part_mode(False)
        self.assertEqual(d.name_edit.text(), "改過的名稱")    # 沒有 overlay 要還原，不該重讀

    def test_part_delete(self):  # PNO-04：刪除料號須先確認；取消不刪
        from unittest import mock
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self._give_positions()
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}],
                               "B板": [{"row": 1, "point": 2, "upper": 0.2, "lower": -0.2}]})
        d._part_refresh()
        d.part_combo.setCurrentText("B板")
        with mock.patch.object(sd, "show_message", lambda *a, **k: 0):      # 按「取消」
            d._part_delete()
        self.assertIn("B板", self.store.list_parts())                       # 沒刪
        with mock.patch.object(sd, "show_message", lambda *a, **k: 1):      # 按「刪除」
            d._part_delete()
        self.assertEqual(self.store.list_parts(), ["A板"])
        self.assertEqual([d.part_combo.itemText(i) for i in range(d.part_combo.count())], ["A板"])

    def test_part_delete_active_returns_to_manual(self):  # PNO-04：刪掉生效料號 → 切回手動設定
        from unittest import mock
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self._give_positions()
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}]})
        d._part_refresh()
        d.part_combo.setCurrentText("A板")
        d._set_part_mode(True)
        self.assertEqual(self.be.active_part, "A板")
        with mock.patch.object(sd, "show_message", lambda *a, **k: 1):
            d._part_delete()
        self.assertEqual(self.store.list_parts(), [])
        self.assertEqual(self.be.active_part, "")       # 生效料號清掉
        self.assertFalse(d.part_mode)                   # 回手動設定，不自動改用其他料號
        self.assertTrue(d.part_panel.isHidden())

    def test_part_import_aborts_on_unsupported(self):  # PNO-06：含本機沒有的位置 → 整批中止、不寫入
        from unittest import mock
        from flatness import partno
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self._give_positions()                               # 機台位置 (1,1)(1,2)(2,1)(2,2)
        f = os.path.join(tempfile.mkdtemp(), "in.xlsx")
        partno.write_xlsx(f, {"G板": [{"row": 9, "point": 9, "upper": 0.2, "lower": -0.2}]})
        self.warnings.clear()
        with mock.patch.object(sd, "pick_path", lambda *a, **k: f):
            d._part_import()
        self.assertTrue(self.warnings)
        self.assertIn("中止", self.warnings[-1])             # 整批拒絕
        self.assertIn("G板", self.warnings[-1])              # 只列不支援料號
        self.assertEqual(self.store.list_parts(), [])        # 未寫入任何料號

    def test_part_import_overwrite(self):  # PNO-06：已存在料號彙總問 → 全部覆蓋
        from unittest import mock
        from flatness import partno
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self._give_positions()
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.1, "lower": -0.1}]})
        f = os.path.join(tempfile.mkdtemp(), "in.xlsx")
        partno.write_xlsx(f, {"A板": [{"row": 1, "point": 1, "upper": 0.4, "lower": -0.4}],   # 覆蓋
                              "B板": [{"row": 2, "point": 1, "upper": 0.2, "lower": -0.2}]})   # 新增
        with mock.patch.object(sd, "pick_path", lambda *a, **k: f), \
             mock.patch.object(sd, "show_message", lambda *a, **k: 2):                         # 全部覆蓋
            d._part_import()
        self.assertEqual(sorted(self.store.list_parts()), ["A板", "B板"])
        self.assertEqual(self.store.load_part("A板")[0]["upper"], 0.4)                         # 已覆蓋

    def test_part_import_keep_existing(self):  # PNO-06：已存在料號 → 保留現有、仍寫新料號
        from unittest import mock
        from flatness import partno
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self._give_positions()
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.1, "lower": -0.1}]})
        f = os.path.join(tempfile.mkdtemp(), "in.xlsx")
        partno.write_xlsx(f, {"A板": [{"row": 1, "point": 1, "upper": 0.4, "lower": -0.4}],
                              "B板": [{"row": 2, "point": 1, "upper": 0.2, "lower": -0.2}]})
        with mock.patch.object(sd, "pick_path", lambda *a, **k: f), \
             mock.patch.object(sd, "show_message", lambda *a, **k: 1):                         # 保留現有
            d._part_import()
        self.assertEqual(self.store.load_part("A板")[0]["upper"], 0.1)                         # 保留舊值
        self.assertIn("B板", self.store.list_parts())                                          # 新料號仍寫入

    def test_part_import_refreshes_active_limits(self):  # 料號模式下匯入覆蓋生效料號 → 表格上下限同步更新
        from unittest import mock
        from flatness import partno
        from flatness.ui import settings_dialog as sd
        from flatness.ui.settings_dialog import P_UP
        d = self.dlg
        mac = sample_devices()[0].mac
        d.select(mac)
        self._give_positions()
        cells = ((1, 1), (1, 2), (2, 1), (2, 2))
        self.store.save_parts({"A板": [{"row": r, "point": p, "upper": 0.1, "lower": -0.1}
                                       for r, p in cells]})
        d._part_refresh()
        d.part_combo.setCurrentText("A板")
        d._set_part_mode(True)                               # 生效中，表格為 0.1
        self.assertEqual(self.be.active_part, "A板")
        self.assertEqual(d.probe_table.cellWidget(0, P_UP).value(), 0.1)
        f = os.path.join(tempfile.mkdtemp(), "in.xlsx")      # 匯入同名料號、上限改 0.4
        partno.write_xlsx(f, {"A板": [{"row": r, "point": p, "upper": 0.4, "lower": -0.4}
                                      for r, p in cells]})
        with mock.patch.object(sd, "pick_path", lambda *a, **k: f), \
             mock.patch.object(sd, "show_message", lambda *a, **k: 2):   # 全部覆蓋
            d._part_import()
        self.assertEqual(d.probe_table.cellWidget(0, P_UP).value(), 0.4)  # 表格跟著更新
        # 後端快取的生效料號資料也必須重讀，否則產線判定會停在舊的上下限
        self.assertEqual({p["upper"] for p in self.be._active_positions}, {0.4})

    def test_usb_start_prefers_mounted_disk(self):  # EXP-06：料號匯入匯出與「下載測試數據」共用隨身碟偵測
        from pathlib import Path
        from unittest import mock
        from flatness.ui import main_window as mw
        d = self.dlg
        with tempfile.TemporaryDirectory() as root:
            media = Path(root) / "media" / "tester"
            usb = media / "MYUSB"
            usb.mkdir(parents=True)
            with mock.patch.object(mw, "MEDIA_ROOT", Path(root) / "media"), \
                 mock.patch.object(mw.getpass, "getuser", return_value="tester"), \
                 mock.patch.object(mw.os.path, "ismount", lambda p: str(p) == str(usb)):
                self.assertEqual(d._usb_start(), str(usb))          # 有插碟 → 碟上
            with mock.patch.object(mw, "MEDIA_ROOT", Path(root) / "media"), \
                 mock.patch.object(mw.getpass, "getuser", return_value="tester"), \
                 mock.patch.object(mw.os.path, "ismount", lambda p: False):
                self.assertEqual(d._usb_start(), str(Path.home()))  # 沒插碟 → 家目錄

    def test_part_import_rejects_bad_file(self):  # PNO-06 第一道：格式不合 → 告警、不寫入
        from unittest import mock
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        f = os.path.join(tempfile.mkdtemp(), "bad.xlsx")
        with open(f, "w") as fh:
            fh.write("this is not a real xlsx")
        self.warnings.clear()
        with mock.patch.object(sd, "pick_path", lambda *a, **k: f):
            d._part_import()
        self.assertTrue(self.warnings)
        self.assertIn("不合法", self.warnings[-1])
        self.assertEqual(self.store.list_parts(), [])

    def test_part_export_writes_selected(self):  # PNO-06：只匯出勾選的料號 → 檔案可讀回
        from unittest import mock
        from flatness import partno
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}],
                               "B板": [{"row": 2, "point": 1, "upper": 0.2, "lower": -0.2}]})
        f = os.path.join(tempfile.mkdtemp(), "out.xlsx")
        with mock.patch.object(d, "_pick_export_parts", lambda names: ["A板"]), \
             mock.patch.object(sd, "pick_path", lambda *a, **k: f):
            d._part_export()
        back = partno.read_xlsx(f)
        self.assertEqual(list(back), ["A板"])                # 只含勾選的
        self.assertEqual(back["A板"][0]["upper"], 0.3)

    def test_export_picker_defaults_unchecked(self):  # PNO-06：選取器預設全不勾（數百料號不逐一按掉）
        from unittest import mock
        from PySide6.QtWidgets import QDialog, QListWidget
        from flatness.ui import settings_dialog as sd
        d = self.dlg
        seen = {}

        def fake_exec(dlg):
            lst = dlg.findChild(QListWidget)
            seen["states"] = [lst.item(i).checkState() for i in range(lst.count())]
            lst.item(0).setCheckState(Qt.Checked)            # 使用者勾第一個再匯出
            return QDialog.Accepted

        with mock.patch.object(sd.QDialog, "exec", fake_exec):
            chosen = d._pick_export_parts(["A板", "B板", "C板"])
        self.assertEqual(seen["states"], [Qt.Unchecked, Qt.Unchecked, Qt.Unchecked])  # 預設全不勾
        self.assertEqual(chosen, ["A板"])

    def test_lower_above_upper_blocks_save(self):  # JDG-06-A3
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        from flatness.ui.settings_dialog import P_UP, P_LO
        d.probe_table.cellWidget(0, P_UP).setValue(0.2)
        d.probe_table.cellWidget(0, P_LO).setValue(0.5)
        msgs = [d.msg_list.item(r).text() for r in range(d.msg_list.count())]
        self.assertTrue(any("下限 0.5 不可大於上限 0.2" in m for m in msgs), msgs)

    def test_port_field_hidden_but_kept(self):  # 2026-10-07 PO：設定頁不顯示 TCP 埠
        d = self.dlg
        d.resize(1920, 1080)
        d.show()
        d.select("00:01:FC:DE:3A:76")
        pump(self.app, 0.05)
        self.assertTrue(d.name_edit.isVisible())
        self.assertFalse(d.port_edit.isVisible())
        self.assertFalse(d.form.isRowVisible(d.port_edit))
        before = by_mac(self.store.load())["00:01:FC:DE:3A:76"].config.get("port")
        self.type(d.name_edit, "中段")
        self.save()
        self.assertEqual(by_mac(self.store.load())["00:01:FC:DE:3A:76"].config.get("port"), before)  # 原值保留

    def test_file_pickers_are_in_app_and_on_top(self):  # 2026-10-07：系統選檔視窗被全螢幕擋住，App 像卡住
        from unittest import mock
        from flatness.ui import widgets
        seen = []

        def fake_exec(dlg):
            # 不用系統視窗，且嵌入遮罩內（置中、擋住底下）＝不會被全螢幕的 App 蓋住
            seen.append((dlg.windowTitle(), dlg.testOption(widgets.QFileDialog.DontUseNativeDialog),
                         isinstance(dlg.parentWidget(), widgets.Backdrop), dlg.acceptMode()))
            return widgets.QDialog.Rejected
        with mock.patch.object(widgets.QFileDialog, "exec", fake_exec):
            self.dlg._import()                            # 匯入…
            self.dlg._download()                          # 下載目前設定
        self.assertEqual([x[:3] for x in seen], [("匯入定義檔", True, True), ("下載目前設定", True, True)])
        self.assertEqual(seen[1][3], widgets.QFileDialog.AcceptSave)

    def test_nothing_written_before_save(self):  # EDT-02、DSC-12-A1
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.type(d.name_edit, "中段")
        self.assertTrue(d.is_dirty())
        self.assertIn("有尚未儲存的變更", d.dirty_label.text())
        self.assertEqual(by_mac(self.store.load())["00:01:FC:DE:3A:76"].config["name"], "中排")
        d.reject()
        self.assertEqual(by_mac(self.store.load())["00:01:FC:DE:3A:76"].config["name"], "中排")

    def test_duplicate_ip_names_occupant_and_blocks_save(self):  # DSC-08-A3、A4
        d = self.dlg
        d.select("00:01:FC:DE:3A:77")
        self.type(d.ip_edit, "192.168.10.200")
        self.assertIn("已由 其他設備 3C:52:82:11:22:33（eng-laptop）使用", d.ip_note.text())
        self.assertTrue(d.ip_edit.property("error"))
        self.assertTrue(d.btn_save.isEnabled())
        d.btn_save.click()
        self.assertEqual(d.pages.currentIndex(), 1)  # 資料表衝突：按下列出錯誤，不進入確認頁
        self.assertIn("192.168.10.200", self.warnings[-1])
        self.assertEqual(self.probes, [])  # 資料表衝突時不探測

    # ---------------------------------------------------------------- 探頭位置（3.13 POS）

    def pos_box(self, r, col):
        from flatness.ui.settings_dialog import P_PT, P_ROW
        return self.dlg.probe_table.cellWidget(r, {"row": P_ROW, "point": P_PT}[col])

    def set_pos(self, r, row, point):
        rb, pb = self.pos_box(r, "row"), self.pos_box(r, "point")
        rb.setCurrentIndex(rb.findData(row) if row else 0)
        pb.setCurrentIndex(pb.findData(point) if point else 0)

    def test_position_columns_default_unset(self):  # POS-01
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        headers = [d.probe_table.horizontalHeaderItem(c).text() for c in range(d.probe_table.columnCount())]
        self.assertEqual(headers, ["探頭 ID", "啟用", "位置名稱", "第幾排", "第幾點", "校準", "", "上限", "下限"])
        self.assertEqual([self.pos_box(0, c).currentText() for c in ("row", "point")], ["未定", "未定"])
        self.assertEqual(self.pos_box(0, "row").count(), 6)  # 未定、1～5

    def test_position_incomplete_blocks_save(self):  # POS-01
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.set_pos(0, 2, None)
        self.assertIn("第 1 列（ID 1）位置須同時設定排與點，或都設為未定", [i.message for i in d.issues])
        d.btn_save.click()
        self.assertEqual(d.pages.currentIndex(), 1)
        self.set_pos(0, 2, 3)
        self.assertFalse([i for i in d.issues if i.field == "probes"])
        self.save()
        p = by_mac(self.store.load())["00:01:FC:DE:3A:76"].config["probes"][0]
        self.assertEqual((p["row"], p["point"]), (2, 3))

    def test_position_occupied_disabled_and_reset(self):  # POS-02、PROPOSAL §5.3 選單規則
        d = self.dlg
        d.select("00:01:FC:DE:3A:75")
        self.set_pos(3, 1, 3)                             # 前排「右」放在排1 點3
        d.select("00:01:FC:DE:3A:76")
        self.set_pos(0, 1, None)
        pb = self.pos_box(0, "point")
        self.assertEqual(pb.itemText(3), "3（已由 第 1 台 前排 右 使用）")  # 以設備稱呼標示佔用者
        self.assertFalse(pb.model().item(3).isEnabled())
        self.set_pos(0, 2, 3)                             # 先在排2 點3
        self.pos_box(0, "row").setCurrentIndex(self.pos_box(0, "row").findData(1))  # 改到排1：點3 已被佔用
        self.assertIsNone(self.pos_box(0, "point").currentData())

    def test_auto_description(self):  # POS-09
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        from flatness.ui.settings_dialog import P_DESC
        d._add_probe()                                    # 新增探頭「探頭 5」
        r = d.probe_table.rowCount() - 1
        self.assertEqual(d.probe_table.item(r, P_DESC).text(), "探頭 5")
        self.set_pos(r, 4, 2)
        self.assertEqual(d.probe_table.item(r, P_DESC).text(), "點2")
        self.set_pos(0, 4, 1)                             # 原本叫「左」：自己取的名稱不覆蓋
        self.assertEqual(d.probe_table.item(0, P_DESC).text(), "左")

    def test_disable_middle_probe_keeps_others(self):  # PDT-03、PDT-05：中間的探頭取消啟用，其餘位置不動
        from flatness.ui.settings_dialog import P_DESC, P_EN, P_ROW
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.set_pos(1, 3, 2)
        self.set_pos(2, 3, 3)
        d.probe_table.setCurrentCell(1, P_DESC)
        d._del_probe()                                    # 中間的探頭不刪除
        self.assertEqual(d.probe_table.rowCount(), 4)
        d.probe_table.item(1, P_EN).setCheckState(Qt.Unchecked)
        self.assertEqual(d._row_pos(1), (None, None))     # 位置改為未定
        self.assertFalse(d.probe_table.cellWidget(1, P_ROW).isEnabled())
        self.assertEqual(d.enabled_label.text(), "（啟用 3）")
        cfg = d.work["00:01:FC:DE:3A:76"].config
        self.assertEqual([(p["id"], p["description"], p.get("row"), p.get("point"), p.get("enabled", True))
                          for p in cfg["probes"]],
                         [(1, "左", None, None, True), (2, "左中", None, None, False), (3, "右中", 3, 3, True),
                          (4, "右", None, None, True)])
        d.btn_save.click()
        lines = [t for i in d.preview.items for t, _ in i.lines]
        self.assertIn("第 2 台 中排 左中（ID 2）啟用：是 → 否", lines)

    def test_probe_scan(self):  # PDT-01、PDT-02、PDT-06：依偵測結果從末端新增、移除；感測頭錯誤者不啟用
        from flatness import measure
        from flatness.ui.settings_dialog import P_EN
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        d.apply_scan("00:01:FC:DE:3A:76", measure.ProbeScan(6, {1: "ok", 2: "ok", 3: "ok", 4: "ok", 5: "ok",
                                                                 6: "head"}))
        self.assertEqual(d.probe_table.rowCount(), 6)
        self.assertEqual([d.probe_table.item(r, P_EN).checkState() == Qt.Checked for r in range(6)],
                         [True] * 5 + [False])
        self.assertEqual(d.probe_table.item(5, P_EN).text(), "感測頭錯誤")
        self.assertIn("感測頭錯誤（未接或故障）", d.probe_table.item(5, P_EN).toolTip())
        self.assertEqual(d.max_spin.value(), 6)
        self.set_pos(3, 2, 4)
        d.apply_scan("00:01:FC:DE:3A:76", measure.ProbeScan(3, {1: "ok", 2: "ok", 3: "ok"}))
        self.assertEqual(d.probe_table.rowCount(), 3)
        warns = [d.msg_list.item(r).text() for r in range(d.msg_list.count())]
        self.assertTrue(any("將移除：第 2 台 ID 4 右" in w and "中間的放大器" in w for w in warns), warns)
        self.assertTrue(d.is_dirty())

    def test_names_edit_and_save(self):  # POS-03
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.assertTrue(d.names_box.isHidden())  # 預設隱藏，按筆圖示開啟／隱藏
        d.btn_names.click()
        self.assertFalse(d.names_box.isHidden())
        d.btn_names.click()
        self.assertTrue(d.names_box.isHidden())
        self.assertEqual([e.text() for e in d.name_edits["rows"]], ["排1", "排2", "排3", "排4", "排5"])
        self.type(d.name_edits["rows"][0], "前排")
        self.assertTrue(d.is_dirty())
        d.btn_save.click()
        lines = [t for i in d.preview.items for t, _ in i.lines]
        self.assertIn("第 1 排名稱：排1 → 前排", lines)
        d.btn_commit.click()
        self.assertEqual(self.store.load_names().rows[0], "前排")
        self.assertEqual(self.be.names.rows[0], "前排")
        self.assertEqual(self.saved[-1][0].layout["position_names"]["rows"][0], "前排")

    def test_grid_shrink_unsets_and_saves(self):  # POS-10、POS-11
        from flatness import positions
        from flatness.ui.settings_dialog import P_PT, P_ROW, SettingsDialog
        old = self.store.load()
        new = [x.copy() for x in old]
        for x in new:
            if x.mac == "00:01:FC:DE:3A:76":
                positions.set_pos(x.config["probes"][0], 4, 2)
                positions.set_pos(x.config["probes"][1], 1, 2)
        self.be.apply(old, new)
        d = SettingsDialog(self.be)
        d._ask = lambda text: True
        d.saved.connect(lambda r, p: self.saved.append((r, p)))
        d.enter_edit()
        d.select("00:01:FC:DE:3A:76")
        self.assertEqual(d.grid_boxes["rows"].currentData(), 5)
        d.grid_boxes["rows"].setCurrentIndex(d.grid_boxes["rows"].findData(3))
        self.assertEqual(d._row_pos(0), (None, None))                    # 第 4 排超出 3 排 → 未定
        self.assertEqual(d._row_pos(1), (1, 2))
        rb = d.probe_table.cellWidget(1, P_ROW)
        self.assertTrue(rb.view().isRowHidden(4))                        # 選單只列 1～3
        self.assertFalse(rb.view().isRowHidden(3))
        self.assertTrue(d.name_edits["rows"][3].isHidden())              # 名稱欄位只顯示 3 個
        warns = [d.msg_list.item(r).text() for r in range(d.msg_list.count())]
        self.assertTrue(any("（原第 4 排第 2 點）超出版面 3 排 × 5 點，改為未定" in w for w in warns), warns)
        d.grid_boxes["points"].setCurrentIndex(d.grid_boxes["points"].findData(1))
        self.assertEqual(d._row_pos(1), (None, None))                    # 第 2 點超出每排 1 點
        warns = [d.msg_list.item(r).text() for r in range(d.msg_list.count())]
        self.assertTrue(any("3D 繪圖將無法使用" in w for w in warns), warns)
        self.assertTrue(d.probe_table.cellWidget(0, P_PT).view().isRowHidden(2))
        d.btn_save.click()
        lines = [t for i in d.preview.items for t, _ in i.lines]
        self.assertIn("板子版面：5 排 × 5 點 → 3 排 × 1 點", lines)
        d.btn_commit.click()
        self.assertEqual(self.store.load_names().grid_json(), {"rows": 3, "points": 1})
        self.assertEqual(self.saved[-1][0].layout["position_grid"], {"rows": 3, "points": 1})
        d.deleteLater()

    def test_names_invalid_blocks_save(self):  # POS-03
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.type(d.name_edits["points"][1], "點1")
        self.assertIn("第 2 點名稱與第 1 個重複", [i.message for i in d.issues])
        self.assertTrue(d.name_edits["points"][1].property("error"))
        d.btn_names_default["points"].click()
        self.assertFalse([i for i in d.issues if i.field == "names"])
        self.assertFalse(d.is_dirty())

    def test_import_takes_names(self):  # POS-03：上傳的定義檔帶有名稱時一併套用
        import json
        from flatness import lan, positions
        d = self.dlg
        defn = lan.definition_from(self.store.load(), positions.Names(("前排", "排2", "排3", "排4", "後排"),
                                                                      positions.DEFAULT_POINTS))
        path = Path(self.tmp.name) / "named.json"
        path.write_text(json.dumps(defn, ensure_ascii=False), encoding="utf-8")
        d.import_file(path)
        self.assertEqual(d.names.rows[0], "前排")

    def test_arp_taken_only_warns(self):  # DSC-10-G2：ARP 探測結果只提示，不阻擋儲存
        from flatness import netinfo
        self.dlg.deleteLater()
        from flatness.ui.settings_dialog import SettingsDialog
        be = self.make_backend(probe_result=lambda ip: netinfo.ProbeResult(ip, netinfo.TAKEN, "3C:52:82:44:55:66")
                               if ip.endswith(".50") else netinfo.ProbeResult(ip, netinfo.FREE))
        d = SettingsDialog(be)
        d.enter_edit()
        d.select("00:01:FC:DE:3A:77")
        self.type(d.ip_edit, "192.168.10.50")
        self.assertTrue(d.btn_save.isEnabled())  # 檢查中也可儲存
        d.ip_edit.editingFinished.emit()
        end = time.monotonic() + 3  # 探測在背景執行緒，測試負載高時較慢
        while "網路上已有設備" not in d.ip_note.text() and time.monotonic() < end:
            pump(self.app, 0.05)
        self.assertIn("網路上已有設備使用此 IP（MAC 3C:52:82:44:55:66）", d.ip_note.text())
        self.assertTrue(d.btn_save.isEnabled())
        self.assertEqual(d.save_hint.text(), "")
        warns = [d.msg_list.item(r).text() for r in range(d.msg_list.count())]
        self.assertTrue(any(w.startswith("⚠") and "仍可儲存" in w for w in warns), warns)
        d.btn_save.click()
        confirm = " ".join(w.text() for w in d.pages.widget(2).findChildren(QLabel))
        self.assertIn("儲存後可能發生 IP 衝突", confirm)

    def _warns(self, d):
        return [d.msg_list.item(r).text() for r in range(d.msg_list.count())]

    def test_offline_occupant_warns(self):  # DSC-22 ①、AC-4：已停用、不在線的設備曾使用此 IP
        self.dlg.deleteLater()
        from flatness.ui.settings_dialog import SettingsDialog
        devs = sample_devices()
        old = by_mac(devs)["00:01:FC:DE:3A:70"]
        old.seen_ip, old.last_seen = "192.168.10.60", datetime(2026, 10, 7, 13, 51)
        d = SettingsDialog(self.make_backend(devs))
        d.enter_edit()
        d.select("00:01:FC:DE:3A:77")
        self.type(d.ip_edit, "192.168.10.60")
        w = [x for x in self._warns(d) if "曾使用" in x]
        self.assertEqual(len(w), 1, self._warns(d))
        self.assertIn("00:01:FC:DE:3A:70（DL-EN1 已停用 舊機）曾使用 192.168.10.60，最後出現 10/07 13:51；"
                      "它仍記得這個 IP，接上網路會衝突", w[0])
        self.assertTrue(d.btn_save.isEnabled())                                   # 只提示，不阻擋
        self.type(d.ip_edit, "192.168.10.13")                                     # 改回原本的 IP：不檢查
        self.assertFalse([x for x in self._warns(d) if "曾使用" in x])

    def test_stale_lease_warns(self):  # DSC-22 ②、AC-2：舊安裝的租約檔
        from flatness import bootp_watch
        conf, leases = Path(self.tmp.name) / "dnsmasq.conf", Path(self.tmp.name) / "dnsmasq.leases"
        conf.write_text("port=0\nlog-dhcp\n")
        leases.write_text("0 00:01:fc:de:3a:75 192.168.10.61 row-1 *\n")
        old = (bootp_watch.CONF_PATH, bootp_watch.LEASE_PATH)
        bootp_watch.CONF_PATH, bootp_watch.LEASE_PATH = str(conf), str(leases)
        try:
            d = self.dlg
            d.select("00:01:FC:DE:3A:77")
            self.type(d.ip_edit, "192.168.10.61")
            self.assertTrue(any("192.168.10.61 仍被舊租約登記給 00:01:FC:DE:3A:75，BOOTP 會拒絕配發" in x
                                for x in self._warns(d)), self._warns(d))
            conf.write_text("port=0\nleasefile-ro\n")                             # 已升級：不再檢查
            self.type(d.ip_edit, "192.168.10.62")
            self.type(d.ip_edit, "192.168.10.61")
            self.assertFalse([x for x in self._warns(d) if "舊租約" in x])
        finally:
            bootp_watch.CONF_PATH, bootp_watch.LEASE_PATH = old

    def test_scan_failed_explains(self):  # PDT-01 修訂、DSC-23、AC-6
        d = self.dlg
        mac = "00:01:FC:DE:3A:77"
        watch = self.be.bootp_watch if hasattr(self, "be") else d.backend.bootp_watch
        d.select(mac)
        d.work[mac].seen_ip = "192.168.10.13"
        self.assertEqual(d._scan_failed_text(mac, "第 3 台"), "偵測不到第 3 台，清單未變更")
        watch.feed(f"BOOTP({watch.interface}) 192.168.10.13 {mac.lower()} address in use")   # ④ 已儲存、被拒
        self.assertIn("拿不到 IP，192.168.10.13 被其他設備佔用", d._scan_failed_text(mac, "第 3 台"))
        self.type(d.ip_edit, "192.168.10.63")                                     # ③ 改 IP 未儲存：尚未儲存優先
        text = d._scan_failed_text(mac, "第 3 台")
        self.assertIn("設定尚未儲存，BOOTP 還沒有配發 192.168.10.63；請先儲存", text)
        self.assertNotIn("RST", text)                                             # 正在要 IP：不提示 RST
        self.assertNotIn("佔用", text)
        watch.clock = lambda: time.time() + 120                                   # ② 最近沒有要 IP：手上有舊 IP
        self.assertIn("儲存後按住該台 DL-EN1 的 RST 鍵 3 秒", d._scan_failed_text(mac, "第 3 台"))

    def test_unchanged_ip_not_probed(self):  # DSC-10-A1
        d = self.dlg
        d.select("00:01:FC:DE:3A:75")
        self.type(d.name_edit, "前段")
        d.ip_edit.editingFinished.emit()
        pump(self.app, 0.1)
        self.assertEqual(self.probes, [])
        self.assertEqual(d.ip_note.text(), "")   # 使用中、未變更：不再顯示說明（2026-12-02 PO）

    def test_hide_writes_immediately_and_blocked_for_live(self):  # DSC-13
        d = self.dlg
        d.select("00:01:FC:DE:3A:75")
        self.assertFalse(d.btn_hide.isEnabled())
        d.select("3C:52:82:11:22:33")
        d.btn_hide.click()
        self.assertTrue(by_mac(self.store.load())["3C:52:82:11:22:33"].hidden)
        self.assertFalse(d.is_dirty())
        macs = [d.table.item(r, 3).text() for r in range(d.table.rowCount())]
        self.assertNotIn("3C:52:82:11:22:33", macs)
        self.assertEqual(d.chk_hidden.text(), "顯示已隱藏（1）")

    def test_replace(self):  # DSC-14-G1
        d = self.dlg
        d.select("00:01:FC:DE:3A:75")
        d.btn_replace.click()
        self.assertEqual(d.replace_box.currentData(), "00:01:FC:12:39:A0")
        d.btn_replace_ok.click()
        pump(self.app, 0.2)
        self.assertEqual(d.selected, "00:01:FC:12:39:A0")
        self.save()
        result, preview = self.saved[0]
        self.assertEqual(result.definition["dl_en1"][0]["mac"], "00:01:FC:12:39:A0")
        self.assertEqual(preview.items[0].tag, "替換")
        self.assertEqual(by_mac(self.store.load())["00:01:FC:DE:3A:75"].status, "dl_en1_retired")

    def test_replace_old_device_still_online_only_warns(self):  # DSC-14-A4
        from flatness import netinfo
        from flatness.ui.settings_dialog import SettingsDialog
        be = self.make_backend(probe_result=lambda ip: netinfo.ProbeResult(ip, netinfo.TAKEN, "00:01:FC:DE:3A:75"))
        d = SettingsDialog(be)
        d.enter_edit()
        d.select("00:01:FC:DE:3A:75")
        d.btn_replace.click()
        d.btn_replace_ok.click()
        pump(self.app, 0.2)
        self.assertIn("舊機 00:01:FC:DE:3A:75 仍在線上", d.ip_note.text())
        self.assertTrue(d.btn_save.isEnabled())

    def list_macs(self, dlg):
        return [dlg.table.item(r, 3).text() for r in range(dlg.table.rowCount())]

    def test_move_saves_immediately_and_persists_after_restart(self):  # DSC-17-G1
        from flatness import lan, sync
        from flatness.backend import Backend
        from flatness.ui.main_window import MainWindow
        from flatness.ui.settings_dialog import SettingsDialog
        d = self.dlg
        hosts_before = Path(self.tmp.name, "dl-en1.hosts").read_text()
        d.select("00:01:FC:DE:3A:77")              # 後排
        d.btn_up.click()
        d.btn_up.click()                           # 後排 → 最上，每按一次即儲存
        live = ["00:01:FC:DE:3A:77", "00:01:FC:DE:3A:75", "00:01:FC:DE:3A:76"]
        self.assertEqual(self.list_macs(d)[1:4], live)
        self.assertEqual([x.mac for x in lan.list_order(self.store.load())][1:4], live)  # 已寫入資料庫
        self.assertEqual([x["key"] for x in lan.definition_from(self.store.load())["dl_en1"]],
                         ["row-1", "row-2", "row-3"])  # 主畫面依排號，不受清單順序影響（EDT-05）
        self.assertEqual(Path(self.tmp.name, "dl-en1.hosts").read_text(), hosts_before)  # 不需重啟 dnsmasq
        self.assertFalse(d.is_dirty())             # 不需按「儲存」
        d.reject()

        # 模擬 App 重新啟動：同一個資料庫、新的 Backend，檔案由資料庫重新產生
        base = Path(self.tmp.name, "restart")
        be2 = Backend(self.be.cfg, self.store, sync.Files(base / "dl-en1.json", base / "dl-en1.hosts"), None,
                      equip_net=NET, probe=lambda *a: None)
        be2.start()
        self.assertEqual([x["key"] for x in be2.definition["dl_en1"]], ["row-1", "row-2", "row-3"])
        win = MainWindow(be2, lambda defn: None)
        self.assertEqual([d["name"] for d in win.devices], ["前排", "中排", "後排"])  # 依第幾台，不受清單順序影響
        d2 = SettingsDialog(be2)
        d2.enter_edit()
        self.assertEqual(self.list_macs(d2)[1:4], live)  # 設定頁
        win.deleteLater()
        d2.deleteLater()

    def test_move_keeps_other_unsaved_edits(self):  # DSC-17：只寫入順序
        from flatness import lan
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        self.type(d.name_edit, "中段")             # 未儲存的編輯
        d.select("00:01:FC:DE:3A:77")
        d.btn_up.click()
        saved = {x["key"]: x for x in lan.definition_from(self.store.load())["dl_en1"]}
        self.assertEqual(saved["row-2"]["name"], "中排")    # 名稱未寫入
        self.assertEqual([x.mac for x in lan.list_order(self.store.load())][1:4],
                         ["00:01:FC:DE:3A:75", "00:01:FC:DE:3A:77", "00:01:FC:DE:3A:76"])  # 順序已寫入
        self.assertTrue(d.is_dirty())
        self.assertEqual(d.work["00:01:FC:DE:3A:76"].config["name"], "中段")

    def test_move_failure_keeps_order(self):
        d = self.dlg

        def boom(*a, **k):
            raise RuntimeError("資料庫無法連線")
        self.be.apply = boom
        d.select("00:01:FC:DE:3A:77")
        d.btn_up.click()
        self.assertIn("無法儲存順序", self.warnings[-1])
        self.assertEqual(self.list_macs(d)[1:4], ["00:01:FC:DE:3A:75", "00:01:FC:DE:3A:76", "00:01:FC:DE:3A:77"])

    def test_move_maint_row(self):  # DSC-17：維修中也可調整清單順序；主畫面仍依排號（EDT-05）
        from flatness import lan
        old = self.store.load()
        new = [x.copy() for x in old]
        lan.set_status(new, "00:01:FC:DE:3A:77", lan.MAINT, NET)
        self.be.apply(old, new)
        self.dlg.load()
        self.dlg.select("00:01:FC:DE:3A:77")
        self.assertTrue(self.dlg.btn_up.isEnabled())
        self.dlg.btn_up.click()
        layout = lan.screen_layout(self.store.load())["dl_en1"]
        self.assertEqual([(x["key"], x.get("maint", False)) for x in layout],
                         [("row-1", False), ("row-2", False), ("row-3", True)])

    def test_delete_unclassified_after_confirm(self):  # DSC-18
        d = self.dlg
        asked = []
        d._confirm_delete = lambda text: asked.append(text) or False
        d.select("00:01:FC:12:39:A0")
        self.assertTrue(d.btn_delete.isEnabled())
        d.btn_delete.click()                                   # 取消：不刪除
        self.assertIn("00:01:FC:12:39:A0", by_mac(self.store.load()))
        self.assertIn("無法還原", asked[-1])
        d._confirm_delete = lambda text: True
        d.btn_delete.click()
        self.assertNotIn("00:01:FC:12:39:A0", by_mac(self.store.load()))
        self.assertNotIn("00:01:FC:12:39:A0", self.list_macs(d))
        self.assertEqual(self.saved, [])                       # 不影響主畫面
        self.assertFalse(d.is_dirty())

    def test_delete_live_updates_files_and_main_screen(self):  # DSC-18
        d = self.dlg
        texts = []
        d._confirm_delete = lambda text: texts.append(text) or True
        d.select("00:01:FC:DE:3A:76")
        self.type(d.name_edit, "中段")                         # 本台尚未儲存的修改一併捨棄
        d.select("00:01:FC:DE:3A:77")
        self.type(d.name_edit, "後段")                         # 其他設備的修改保留
        d.select("00:01:FC:DE:3A:76")
        d.btn_delete.click()
        self.assertIn("主畫面將移除", texts[-1])
        self.assertIn("192.168.10.12", texts[-1])
        self.assertNotIn("00:01:FC:DE:3A:76", by_mac(self.store.load()))
        self.assertNotIn("3a:76", Path(self.tmp.name, "dl-en1.hosts").read_text())
        (result, _preview), = self.saved
        self.assertEqual([x["key"] for x in result.layout["dl_en1"]], ["row-1", "row-3"])
        self.assertEqual(d.work["00:01:FC:DE:3A:77"].config["name"], "後段")
        self.assertTrue(d.is_dirty())

    def test_delete_last_live_allowed_with_warning(self):  # DSC-18：任何設備皆可刪除，含最後一台使用中
        from flatness import lan
        old = self.store.load()
        new = [x.copy() for x in old]
        for mac in ("00:01:FC:DE:3A:76", "00:01:FC:DE:3A:77"):
            lan.set_status(new, mac, lan.RETIRED, NET)
        self.be.apply(old, new)
        self.dlg.load()
        texts = []
        self.dlg._confirm_delete = lambda text: texts.append(text) or True
        self.dlg.select("00:01:FC:DE:3A:75")
        self.dlg.btn_delete.click()
        self.assertIn("最後一台", texts[-1])
        self.assertNotIn("00:01:FC:DE:3A:75", by_mac(self.store.load()))
        (result, _p), = self.saved
        self.assertEqual(result.definition["dl_en1"], [])      # 定義檔 0 台
        self.assertEqual(Path(self.tmp.name, "dl-en1.hosts").read_text().count("00:01:fc:de:3a:75"), 0)

    def test_move_buttons_any_device(self):  # DSC-17：到頂停用上移、到底停用下移，其餘兩鍵可用
        d = self.dlg
        shown = self.list_macs(d)
        d.select(shown[0])
        self.assertEqual((d.btn_up.isEnabled(), d.btn_down.isEnabled()), (False, True))
        d.select(shown[-1])
        self.assertEqual((d.btn_up.isEnabled(), d.btn_down.isEnabled()), (True, False))
        for mac in shown[1:-1]:                     # 不論設備類型
            d.select(mac)
            self.assertTrue(d.btn_up.isEnabled() and d.btn_down.isEnabled(), mac)
            self.assertEqual(d.move_hint.text(), "")

    def test_move_other_device_saves_order_only(self):  # DSC-17
        from flatness import lan
        d = self.dlg
        d.select("3C:52:82:11:22:33")              # 其他設備
        before = self.list_macs(d)
        d.btn_up.click()
        after = self.list_macs(d)
        i = before.index("3C:52:82:11:22:33")
        self.assertEqual(after[i - 1], "3C:52:82:11:22:33")
        stored = [x.mac for x in lan.list_order(self.store.load())]
        self.assertEqual(stored, after)             # 已寫入資料庫
        self.assertFalse(d.is_dirty())

    def test_move_unsaved_classified_device(self):  # DSC-17：類型尚未儲存也可調整順序
        d = self.dlg
        d.select("00:01:FC:12:39:A0")
        d.status_box.setCurrentIndex(1)            # 設為使用中（尚未儲存）
        self.assertTrue(d.btn_up.isEnabled())
        d.btn_up.click()
        self.assertEqual(by_mac(self.store.load())["00:01:FC:12:39:A0"].status, "unclassified")  # 類型未寫入
        self.assertTrue(d.is_dirty())
        self.assertEqual(d.work["00:01:FC:12:39:A0"].status, "dl_en1_live")

    def test_move_disabled_when_db_down(self):
        from flatness.ui.settings_dialog import SettingsDialog
        self.store.available = False
        d = SettingsDialog(self.be)
        d.enter_edit()
        d.select(self.list_macs(d)[2])
        self.assertFalse(d.btn_up.isEnabled() or d.btn_down.isEnabled())
        self.assertIn("無法連線資料庫", d.move_hint.text())

    def test_maint_stays_on_screen_not_measured(self):  # DSC-15-G1
        d = self.dlg
        d.select("00:01:FC:DE:3A:76")
        d.status_box.setCurrentIndex(2)  # 維修中
        self.save()
        result, preview = self.saved[0]
        self.assertEqual([x["key"] for x in result.definition["dl_en1"]], ["row-1", "row-3"])
        self.assertIn("00:01:fc:de:3a:76", Path(self.tmp.name, "dl-en1.hosts").read_text())
        self.assertEqual((len(preview.paused_points), preview.removed_points), (4, []))
        self.assertEqual([(x["key"], x.get("maint", False)) for x in result.layout["dl_en1"]],
                         [("row-1", False), ("row-2", True), ("row-3", False)])  # 主畫面保留中排

    def test_apply_failure_keeps_dialog_and_restores(self):  # UPL-08
        d = self.dlg

        def boom(*a, **k):
            raise RuntimeError("dnsmasq 啟動失敗")
        self.be.apply = boom
        d.select("00:01:FC:DE:3A:76")
        self.type(d.name_edit, "中段")
        self.save()
        self.assertEqual(self.saved, [])
        self.assertIn("套用失敗", self.warnings[-1])
        self.assertEqual(d.pages.currentIndex(), 2)

    def test_import(self):  # DEF-07、UPL
        import json
        from flatness import lan
        path = Path(self.tmp.name, "new.json")
        defn = lan.definition_from(sample_devices())
        defn["dl_en1"][1]["name"] = "中段"
        path.write_text(json.dumps(defn, ensure_ascii=False), encoding="utf-8")
        self.dlg.import_file(path)
        self.assertEqual(self.dlg.pages.currentIndex(), 2)
        texts = [t for i in self.dlg.preview.items for t, _ in i.lines]
        self.assertIn("DL-EN1 名稱：中排 → 中段", texts)

    def test_import_errors_listed(self):  # UPL-04
        path = Path(self.tmp.name, "bad.json")
        path.write_text('{"version": 1, "dl_en1": [{"key": "A"}]}', encoding="utf-8")
        self.dlg.import_file(path)
        self.assertEqual(self.dlg.pages.currentIndex(), 1)
        self.assertIn("dl_en1[0].key", self.warnings[-1])

    def test_auto_refresh_adds_new_device(self):  # DSC-02
        from datetime import datetime
        from flatness.store import SeenEvent
        self.store.record([SeenEvent("00:01:FC:12:3B:11", "BOOTP", datetime.now())])
        self.dlg._refresh()
        macs = [self.dlg.table.item(r, 3).text() for r in range(self.dlg.table.rowCount())]
        self.assertIn("00:01:FC:12:3B:11", macs)
        self.assertIn("偵測到 1 台新設備", self.dlg.toast.history[-1])

    def test_db_down_read_only(self):  # DSC-05
        from flatness.ui.settings_dialog import SettingsDialog
        self.store.available = False
        d = SettingsDialog(self.be)
        d.enter_edit()
        self.assertTrue(d.read_only)
        self.assertTrue(d.db_banner.isVisibleTo(d))
        self.assertGreater(d.table.rowCount(), 0)  # 上次讀到的資料
        self.assertFalse(d.btn_save.isEnabled())


class ScreenFitTest(UiBase):
    """UI-11（2026-11-23 PO 完整優先）：主畫面依螢幕自動縮放，所有排不需捲動即可看到全部探頭。"""

    def window(self, n, probes=4, size=(1920, 1080)):
        from helpers import dl
        from flatness.ui.main_window import MainWindow
        devs = [dl(f"00:01:FC:DE:3A:{0x70 + i:02X}", f"row-{i + 1}", f"第{i + 1}排", f"192.168.10.{11 + i}", i + 1,
                   max_probes=probes, probes=[{"id": j + 1, "description": f"點{j + 1}"} for j in range(probes)])
                for i in range(n)]
        be = self.make_backend(devices=devs)
        win = MainWindow(be, lambda defn: None)
        self.addCleanup(win.deleteLater)
        win.resize(*size)
        win.show()
        pump(self.app, 0.1)
        return win

    def bottom_of(self, win, row):
        vp = win.rows_area.viewport()
        return row.mapTo(vp, row.rect().bottomLeft()).y()

    def test_tiles_never_squeezed(self):  # UI-11：出現結果、說明或粗邊框時，測量值不被壓扁裁切
        from flatness.measure import ERR, LO, OK
        for n in (1, 4, 6):
            win = self.window(n, probes=2 if n == 1 else 4)
            for state in ("blank", OK, LO, ERR, "down", "ip"):
                for row in win.rows:
                    for t in row.tiles:
                        t.set_down(state == "down")
                        t.set_ip("IP 不符" if state == "ip" else "")
                        if state == "blank":
                            t.set_blank("go", "設備正常")
                        elif state == ERR:
                            t.set_result(ERR, None, "放大器未連接", "探頭無回應", True)
                        elif state in (OK, LO):
                            t.set_result(state, -0.2971, "低於下限 12.747" if state == LO else "")
                pump(self.app, 0.05)
                for row in win.rows:
                    for t in row.tiles:
                        self.assertGreaterEqual(t.height(), t.sizeHint().height(), (n, state, win.scale_k))
                        self.assertGreaterEqual(t.m.height(), t.m.sizeHint().height(), (n, state, win.scale_k))

    def test_banner_words_not_clipped(self):  # UI-11：橫幅大字與副標在固定高度內完整、不重疊
        from flatness.ui.main_window import Banner
        b = Banner(lambda: None, lambda: None)
        self.addCleanup(b.deleteLater)
        b.resize(1888, 190)
        b.show()
        cases = [dict(word="不合格", sub="FAIL", icon="fail"), dict(word="合格", sub="PASS", icon="pass"),
                 dict(word="設備異常", sub="ERROR", icon="err"), dict(word="待放置"),
                 dict(word="偵測設備中", word_px=84, icon="detect"), dict(word="3", countdown=True)]
        from flatness.ui.main_window import MainWindow
        k_min = 0.4 + 0.6 * MainWindow.BANNER_K_MIN  # 橫幅最小比例（_apply_scale；橫幅不隨排縮到太小）
        for k in (1.0, 0.85, k_min):
            b.set_scale(k)
            for c in cases:
                b.set("fail", **c)
                pump(self.app, 0.02)
                inner = b.contentsRect().adjusted(0, b._lay.contentsMargins().top(), 0,
                                                  -b._lay.contentsMargins().bottom())
                w, sub = b.word.geometry(), b.sub.geometry()
                self.assertGreaterEqual(b.word.height(), b.word.sizeHint().height(), (k, c))
                self.assertTrue(inner.contains(w), (k, c, w, inner))
                if b.sub.isVisible():
                    self.assertLessEqual(w.bottom(), sub.top(), (k, c))          # 不重疊
                    self.assertTrue(inner.contains(sub), (k, c, sub, inner))

    def test_four_rows_fit_1080p(self):
        win = self.window(4)
        self.assertLess(win.scale_k, 1.0)                                # 已縮小
        self.assertEqual(win.rows_area.verticalScrollBar().maximum(), 0)  # 不需捲動
        self.assertLessEqual(self.bottom_of(win, win.rows[3]), win.rows_area.viewport().height())

    def test_all_rows_fit_no_scroll(self):  # UI-11（2026-11-23 PO 完整優先）：6 排 × 6 點（36 探頭）全部不捲動顯示
        win = self.window(6, probes=6)
        self.assertEqual(win.rows_area.verticalScrollBar().maximum(), 0)            # 不需捲動
        self.assertLessEqual(self.bottom_of(win, win.rows[-1]), win.rows_area.viewport().height())  # 最後一排也看得到
        self.assertLess(win.scale_k, 0.3)                                          # 排多時明顯縮小以容納全部（字可小於 12px）

    def test_few_rows_stay_full_size_and_scale_with_window(self):
        win = self.window(2)
        win4 = self.window(4)
        k_big = win4.scale_k
        self.assertGreater(win.scale_k, k_big)                            # 排少時方塊較大
        win4.resize(2560, 1440)
        pump(self.app, 0.1)
        self.assertGreater(win4.scale_k, k_big)                           # 畫面變大，方塊跟著放大（UI-11）

    def test_tile_height_same_for_every_result(self):  # 結果改變時排不跳動
        from flatness.measure import ERR, HI, OK
        win = self.window(4)
        t = win.rows[0].tiles[0]
        heights = set()
        for args in ((OK, 12.5), (HI, 12.6, "超出上限 0.050"), (ERR, None, "探頭無回應", "探頭無回應", True)):
            t.set_result(*args)
            pump(self.app, 0.02)
            heights.add(t.sizeHint().height())
        t.set_blank()
        heights.add(t.sizeHint().height())
        self.assertEqual(len(heights), 1, heights)


class MainWindowTest(UiBase):
    def setUp(self):
        from flatness import measure
        from flatness.ui.main_window import MainWindow
        self.be = self.make_backend()
        self.stations = []

        def factory(defn):
            from flatness import lan
            s = measure.DemoStation(defn, lan.standards(defn), seed=1, delay=0)
            self.stations.append(s)
            return s
        self.win = MainWindow(self.be, factory, countdown=1, redetect=10)
        self.win.resize(1920, 1080)

    def tearDown(self):
        self.win._retry_timer.stop()
        self.win.deleteLater()

    def test_part_badge_reflects_active(self):  # PNO-02：主畫面生效料號 badge
        self.assertEqual(self.win.part_badge.text(), "手動設定")
        self.store.save_parts({"A板": [{"row": 1, "point": 1, "upper": 0.3, "lower": -0.1}]})
        self.be.set_active_part("A板")
        self.assertEqual(self.win.part_badge.text(), "料號：A板")
        self.be.set_active_part("")
        self.assertEqual(self.win.part_badge.text(), "手動設定")

    def wait_state(self, *states, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            pump(self.app, 0.02)
            if self.win.banner.state in states and not self.win.busy:
                return
        self.fail(f"橫幅狀態 {self.win.banner.state}，預期 {states}")

    def positioned(self, mapping=None, names=None):
        """sample_devices 加上探頭位置：預設前排在第 1 排、中排第 2 排、後排第 3 排（點 1～4）。"""
        from flatness import positions
        old = self.store.load()
        new = [d.copy() for d in old]
        rows = {"00:01:FC:DE:3A:75": 1, "00:01:FC:DE:3A:76": 2, "00:01:FC:DE:3A:77": 3}
        for d in new:
            if d.mac in rows:
                for p in d.config["probes"]:
                    where = (mapping or {}).get((d.mac, p["id"]), (rows[d.mac], p["id"]))
                    positions.set_pos(p, *where) if where else positions.set_pos(p, None, None)
        result = self.be.apply(old, new, names=names)
        self.win.rebuild(result.layout)
        return result

    def test_layout_unassigned_area(self):  # POS-04：全部未定 → 只有「未設定位置」區，每 5 個一列
        w = self.win
        self.assertEqual([r.title for r in w.rows], ["未設定位置", "", ""])
        self.assertEqual([len(r.tiles) for r in w.rows], [5, 5, 2])
        self.assertEqual(w.rows[0].tiles[0].pos.text(), "左")
        self.assertEqual(w.rows[0].tiles[0].sub.text(), "第 1 台 前排")       # POS-05
        self.assertEqual(w.rows[1].tiles[0].sub.text(), "第 2 台 中排")
        self.assertEqual(len(w.tiles), 12)

    def test_layout_by_positions(self):  # POS-04、POS-12：依排由上而下、各排同欄、空格保留
        from flatness import positions
        names = positions.Names(("前排", "排2", "後排", "排4", "排5"), positions.DEFAULT_POINTS)
        self.positioned({("00:01:FC:DE:3A:75", 2): (1, 3), ("00:01:FC:DE:3A:75", 3): (1, 5),
                         ("00:01:FC:DE:3A:75", 4): None}, names)
        w = self.win
        self.assertEqual([r.title for r in w.rows], ["前排", "排2", "後排", "未設定位置"])
        self.assertEqual([r.tag for r in w.rows[:3]], ["第 1 排", "第 2 排", "第 3 排"])
        grid = w.rows[0]._grid
        cells = [grid.itemAtPosition(0, c).widget() for c in range(5)]
        from flatness.ui.main_window import ProbeTile
        self.assertEqual([c.pos.text() if isinstance(c, ProbeTile) else None for c in cells],
                         ["左", None, "左中", None, "右中"])
        self.assertEqual(len(w.rows[0].empty), 2)                              # 第 2、4 點透明空位（POS-12）
        self.assertEqual([t.pos.text() for t in w.rows[3].tiles], ["右"])      # 前排「右」位置未定

    def test_disabled_probe_not_shown_or_judged(self):  # PDT-04：未啟用的探頭不顯示、不讀值、不判定、不算 3D
        from flatness import positions
        old = self.store.load()
        new = [d.copy() for d in old]
        for d in new:
            if d.mac == "00:01:FC:DE:3A:75":
                positions.set_enabled(d.config["probes"][3], False)  # 前排「右」
        self.win.rebuild(self.be.apply(old, new).layout)
        w = self.win
        self.assertNotIn(("row-1", 4), w.tiles)
        self.assertEqual(len(w.tiles), 11)
        self.assertEqual(w.layout["dl_en1"][0]["max_probes"], 4)   # 比對實際台數仍用清單總數（PDT-07）
        self.stations[-1].force = "pass"
        w.detect()
        self.wait_state("idle")
        w.next_piece()
        self.wait_state("pass")
        self.assertEqual(len(w.result.points), 11)
        self.assertNotIn(("row-1", 4), {(p.key, p.probe_id) for p in w.result.points})
        snap, _plate = w.plate_snapshot()
        self.assertEqual(len(snap.unplaced), 11)                    # 3D 只要求啟用的探頭設定位置

    def test_extra_amplifier_notice_does_not_block(self):  # PDT-07：實際放大器比設定多只提示
        from flatness import measure
        w = self.win
        st = self.stations[-1]
        st.detect = lambda: [measure.DeviceStatus("row-1", notice="偵測到 5 支、設定 4 支，請在設備設定按「探頭偵測」"),
                             measure.DeviceStatus("row-2"), measure.DeviceStatus("row-3")]
        w.detect()
        self.wait_state("idle")
        self.assertEqual(w.flags["extra"], "第 1 台 前排 偵測到 5 支、設定 4 支，請在設備設定按「探頭偵測」")
        self.assertIsNone(w.flags.get("dev"))

    def test_only_used_points_drawn(self):  # POS-12：只畫有探頭的點；空位透明、不往左補位、各排對齊
        a, b, c = "00:01:FC:DE:3A:75", "00:01:FC:DE:3A:76", "00:01:FC:DE:3A:77"
        self.positioned({(a, 1): (1, 1), (a, 2): (1, 3), (a, 3): (1, 4), (a, 4): (2, 3),
                         (b, 1): None, (b, 2): None, (b, 3): None, (b, 4): None,
                         (c, 1): None, (c, 2): None, (c, 3): None, (c, 4): None})
        w = self.win
        self.assertEqual(w.cols, [1, 3, 4])
        self.assertEqual([r.title for r in w.rows], ["排1", "排2", "未設定位置", "", ""])
        from flatness.ui.main_window import ProbeTile
        row2 = [w.rows[1]._grid.itemAtPosition(0, i).widget() for i in range(3)]
        self.assertEqual([isinstance(x, ProbeTile) for x in row2], [False, True, False])  # 空位、方塊、空位
        self.assertEqual(row2[0].styleSheet(), "")                                          # 透明空位，不畫框
        self.assertEqual([len(r.tiles) for r in w.rows[2:]], [3, 3, 2])                     # 每列 3 個 = 欄數
        w.show()
        pump(self.app, 0.3)
        x1 = w.rows[0]._grid.itemAtPosition(0, 1).widget().x()
        self.assertEqual(row2[1].x(), x1)                                                   # 第 3 點上下對齊
        w.hide()

    def test_slots_equal_width(self):  # POS-04：每格一樣寬，各排同一點的方格上下對齊
        from flatness import lan, positions
        old = self.store.load()
        new = [d.copy() for d in old]
        for d in new:  # 只留第 1 台，探頭分在第 1、2 排各 1 個：放大時方塊仍不可比空格寬
            if d.mac == "00:01:FC:DE:3A:75":
                d.config["probes"] = d.config["probes"][:2]
                positions.set_pos(d.config["probes"][0], 1, 1)
                positions.set_pos(d.config["probes"][1], 2, 1)
            elif d.status == lan.LIVE:
                d.status = lan.RETIRED
        self.win.rebuild(self.be.apply(old, new).layout)
        w = self.win
        w.show()
        pump(self.app, 0.3)
        self.assertEqual([len(r.tiles) for r in w.rows], [1, 1])
        for r in w.rows:
            widths = {r._grid.itemAtPosition(0, c).widget().width() for c in range(r.cols)}
            self.assertLessEqual(max(widths) - min(widths), 1, (r.title, widths))
            for t in r.tiles:
                self.assertGreaterEqual(t.width(), t.minimumSizeHint().width())  # 內容仍放得下
        w.hide()

    def test_device_split_across_rows_goes_down(self):  # POS-G2：一台的探頭分在兩排，斷線時兩排都標示
        from flatness import measure
        self.positioned({("00:01:FC:DE:3A:76", 1): (1, 5), ("00:01:FC:DE:3A:76", 2): (3, 5),
                         ("00:01:FC:DE:3A:76", 3): None, ("00:01:FC:DE:3A:76", 4): None})
        w = self.win
        w.station.detect = lambda: [measure.DeviceStatus("row-1"), measure.DeviceStatus("row-2", reachable=False),
                                    measure.DeviceStatus("row-3")]
        w.detect()
        self.wait_state("error")
        down = [t for t in w.dev_tiles["row-2"]]
        self.assertTrue(all(t.dev_text.text() == "DL-EN1 偵測不到" for t in down))
        self.assertEqual([r.title for r in w.rows], ["排1", "排3", "未設定位置"])  # 沒有探頭的第 2 排略過
        self.assertIn(down[0], w.rows[0].tiles)                                 # 第 1 排
        self.assertIn(down[1], w.rows[1].tiles)                                 # 第 3 排
        self.assertEqual(w.flags["dev"], "第 2 台 中排 偵測不到")
        self.assertIn("第 2 台 中排 DL-EN1 偵測不到", w.banner.say.text())

    def test_result_names_use_positions(self):  # PROPOSAL §5.2：橫幅以「排名稱 位置名稱」稱呼
        from flatness import positions
        names = positions.Names(("前排", "中排", "後排", "排4", "排5"), positions.DEFAULT_POINTS)
        self.positioned(names=names)
        w = self.win
        w.detect()
        self.wait_state("idle")
        self.stations[-1].force = "fail"
        w.next_piece()
        self.wait_state("fail")
        self.assertRegex(w.banner.say.text(), "(前排|中排|後排) (左|左中|右中|右)偏")
        p = next(p for p in w.result.points if p.key == "row-3" and p.probe_id == 2)
        self.assertEqual((p.pos_row, p.pos_point, p.row_name), (3, 2, "後排"))   # POS-08：保存當時的位置

    def test_step3_compensation_judges_relative(self):  # JDG-07（2026-12-02）：Step3＝max−讀值 補償後判定
        from flatness import measure
        self.positioned()
        w = self.win
        w.detect()
        self.wait_state("idle")
        pts = [(d["key"], p["id"]) for d in w.devices for p in d["probes"]]
        low = pts[5]
        # 整片讀值 5.00，一處低 0.30（4.70）；hi＝max＝5.00 → Step3：5.00 點＝0（合格）、4.70 點＝0.30 > 上限 0.2 → 偏高
        readings = [measure.ProbeReading(k, pid, 4.70 if (k, pid) == low else 5.00, "")
                    for k, pid in pts]
        w.show_result(readings)
        res = {(p.key, p.probe_id): p for p in w.result.points}
        self.assertEqual(w.result.judgment, "FAIL")
        self.assertEqual(res[low].state, "hi")                    # Step3 0.30 > 上限 0.2 → 偏高
        self.assertEqual(res[low].value, 4.70)                    # 紀錄/DB 仍為原始讀值
        self.assertEqual(res[low].best_offset, 5.00)             # 量測當時整片最高讀值 hi（Step3 參考點）
        self.assertTrue(all(p.state == "ok" for k, p in res.items() if k != low))  # 5.00 點 Step3＝0 → 合格
        # JDG-07：刻度指標、大字、判定皆用 Step3（統一）；最高點 Step3＝0、偏高點 Step3＝0.30
        a_good = next(kp for kp in res if kp != low)                       # 任一合格點（讀值 5.00 ＝ 最高點）
        self.assertAlmostEqual(w.tiles[a_good].scale.value, 0.0)          # 最高點 → Step3 0
        self.assertAlmostEqual(w.tiles[low].scale.value, 0.30)           # 4.70 → 5.00−4.70 ＝ 0.30
        for kp, t in w.tiles.items():
            if res[kp].state == "ok":
                self.assertTrue(t.std.lower <= t.scale.value <= t.std.upper)  # 合格 → 指標在上下限內
        # 大字測量值＝Step3（＝max−讀值），與刻度同值
        from flatness.ui.main_window import f3
        self.assertTrue(w.tiles[a_good].m.text().startswith(f3(0.0)))     # 最高點 → 0.000
        self.assertTrue(w.tiles[low].m.text().startswith(f3(0.30)))      # 5.00−4.70 ＝ 0.300

    def test_tile_sub_uses_device_number(self):  # POS-06：方塊小字「第 N 台 名稱」，與設定頁一致
        from flatness.ui.main_window import ProbeTile
        from flatness import positions
        t = ProbeTile("左", None, positions.device_label("row-5", "加排"))
        self.assertEqual(t.sub.text(), "第 5 台 加排")

    def test_ip_mismatch_highlights_row_and_asks_for_reset(self):  # DSC-20
        from flatness.store import SeenEvent
        w = self.win
        dev = w.layout["dl_en1"][0]
        mac, want = dev["mac"], dev["ipv4"]
        tiles, others = w.dev_tiles["row-1"], w.dev_tiles["row-2"]
        w._on_seen([SeenEvent(mac.upper(), "ARP", datetime.now(), ip=want)])     # 相同：不提示
        self.assertIsNone(w.flags["ip"])
        w._on_seen([SeenEvent(mac.upper(), "ARP", datetime.now(), ip="192.168.10.99")])
        self.assertTrue(all(t.ip_tag_text == "IP 不符" for t in tiles))         # POS-05：該台每個方塊
        self.assertFalse(any(t.ip_tag_text for t in others))                     # 其他台不受影響
        self.assertIn("RST 鍵 3 秒", w.flags["ip"])
        self.assertIn("第 1 台 前排 實際 IP", w.flags["ip"])
        self.assertIn("192.168.10.99", w.flags["ip"])
        w._on_seen([SeenEvent(mac.upper(), "ARP", datetime.now(), ip="10.0.0.5")])  # 不同網段
        self.assertIn("10.0.0.5（IP 不在設備網段 192.168.10.0/24）", w.flags["ip"])
        tiles[0].set_down(True)                                                  # 偵測不到時不加 IP 不符標示
        self.assertFalse(tiles[0].ip_tag.isVisibleTo(tiles[0]))
        tiles[0].set_down(False)
        w._on_seen([SeenEvent(mac.upper(), "ARP", datetime.now(), ip=want)])     # 重設後取得設定的 IP
        self.assertIsNone(w.flags["ip"])
        self.assertFalse(any(t.ip_tag_text for t in tiles))

    def _refuse(self, dev, tail="address in use"):
        """DSC-23：模擬 dnsmasq 拒絕這台的 BOOTP 請求。"""
        watch = self.be.bootp_watch
        watch.feed(f"BOOTP({watch.interface}) {dev['ipv4']} {dev['mac'].lower()} {tail}")
        self.be.bootp_refusals.emit()
        pump(self.app)

    def test_bootp_refused_replaces_down_and_ip_mismatch(self):  # DSC-23、AC-11、AC-12
        from flatness.store import SeenEvent
        w = self.win
        dev = w.layout["dl_en1"][0]
        w._on_seen([SeenEvent(dev["mac"].upper(), "ARP", datetime.now(), ip="192.168.10.99")])
        self.assertIsNotNone(w.flags["ip"])
        self._refuse(dev)
        self.assertIn("第 1 台 前排 拿不到 IP：192.168.10.11 被其他設備佔用", w.flags["nip"])
        self.assertIsNone(w.flags["ip"])                                         # 被拒期間暫停 IP 不符
        self.assertFalse(any(t.ip_tag_text for t in w.dev_tiles["row-1"]))
        w.detect()                                                               # 連得上（佔用者在線）也以設備異常計
        self.wait_state("error")
        self.assertTrue(all(t.dev_text.text() == "拿不到 IP" for t in w.dev_tiles["row-1"]))
        self.assertIn("拿不到 IP", w.banner.say.text())
        self.assertNotIn("偵測不到", w.banner.say.text())
        self.assertIsNone(w.flags["dev"])
        self.stations[-1].force = "pass"
        w.next_piece()
        self.wait_state("error")                                                 # 不會合格
        self.assertEqual(w.result.judgment, "ERROR")
        self.assertTrue(all(p.value is None for p in w.result.points if p.key == "row-1"))
        self.be.bootp_watch.feed(f"BOOTP({self.be.bootp_watch.interface}) {dev['ipv4']} {dev['mac'].lower()} ")
        self.be.bootp_refusals.emit()
        pump(self.app)
        self.assertIsNone(w.flags["nip"])                                        # 配發成功即消失
        self.assertIsNotNone(w.flags["ip"])                                      # DSC-20 照常判斷

    def test_bootp_refused_maint(self):  # DSC-23、AC-8：維修中不進入異常橫幅
        from flatness import lan
        old = self.store.load()
        new = [x.copy() for x in old]
        lan.set_status(new, "00:01:FC:DE:3A:76", lan.MAINT, NET)
        w = self.win
        w.rebuild(self.be.apply(old, new).layout)
        dev = next(d for d in w.layout["dl_en1"] if d["key"] == "row-2")
        self._refuse(dev, "no address available")
        self.assertTrue(all(t.state == "maint" and t.dev_text.text() == "拿不到 IP・維修中" for t in w.dev_tiles["row-2"]))
        self.assertIn("第 2 台 中排 拿不到 IP：BOOTP 沒有配發", w.flags["nipm"])
        self.assertIsNone(w.flags["nip"])
        w.detect()
        self.wait_state("idle")

    def test_detect_then_measure_pass_and_next_writes(self):  # DEV-01、MEA-01～MEA-06
        w = self.win
        w.detect()
        self.assertTrue(w.busy)
        self.assertFalse(w.btn_settings.isEnabled())  # 偵測中停用
        self.wait_state("idle")
        self.assertIn("第 1 次偵測", w.banner.say.text())
        self.assertFalse(w.banner.btn_reread.isEnabled())
        self.stations[-1].force = "pass"
        w.next_piece()
        self.assertEqual(len(w.serial), 17)  # DAT-01
        self.assertEqual(w.banner.state, "countdown")
        self.wait_state("pass")
        first = w.serial
        w.reread()
        self.assertEqual(w.serial, first)  # MEA-05 編號不變
        self.wait_state("pass")
        self.assertIn("重讀 1 次", w.reread_label.text())
        self.assertEqual(w.sink.rows, [])  # MEA-06 重讀不寫入
        self.stations[-1].force = "fail"
        w.next_piece()
        self.assertEqual(len(w.sink.rows), 1)
        self.assertEqual((w.sink.rows[0].serial, w.sink.rows[0].rereads, w.sink.rows[0].judgment),
                         (first, 1, "PASS"))
        self.wait_state("fail")
        faded = [t for r in w.rows for t in r.tiles if t.state == "ok"]
        self.assertTrue(faded and all(t._fx.opacity() == 0.55 for t in faded))  # 淡化規則

    def test_3d_button_states_and_snapshot(self):  # P3D-01、P3D-04、POS-07
        from unittest import mock
        from flatness import positions
        self.positioned(names=positions.Names(("前排", "中排", "後排", "排4", "排5"), positions.DEFAULT_POINTS))
        w = self.win
        w.detect()
        self.wait_state("idle")
        self.assertFalse(w.banner.btn_3d.isEnabled())          # 待放置：尚無結果
        self.stations[-1].force = "fail"
        w.next_piece()
        self.assertFalse(w.banner.btn_3d.isEnabled())          # 等待中
        self.wait_state("fail")
        self.assertTrue(w.banner.btn_3d.isEnabled())
        from flatness.plate3d.config import PlateConfig
        with mock.patch("flatness.plate3d.config.load", return_value=PlateConfig()):  # 不受本機已存的板子尺寸影響
            snap, plate = w.plate_snapshot()
        self.assertEqual(snap.serial, w.serial)
        self.assertEqual(snap.judgment, "FAIL")
        self.assertEqual(len(snap.points), 12)
        first = snap.points[0]
        self.assertEqual((first.name, first.x, first.y), ("前排 左", 0.0, 600.0))  # 第 1 排第 1 點 → 左下角（POS-13，width=600）
        self.assertEqual(snap.points[-1].name, "後排 右")
        self.assertEqual(snap.unplaced, ())
        p = w.result.points[-1].std
        self.assertEqual(snap.points[-1].tolerance_mm, max(abs(p.upper), abs(p.lower)))
        with mock.patch("flatness.plate3d.open_plate3d") as op:
            w.banner.btn_3d.click()
        op.assert_called_once()
        self.assertIs(op.call_args[0][0], w)
        w.result.points[0].value = 99.0                       # 快照之後主畫面改變，不影響快照
        self.assertNotEqual(snap.points[0].value_mm, 99.0)

    def test_3d_error_points_are_no_data(self):  # P3D-04：設備異常、未校準的點視為無數據
        self.positioned()
        w = self.win
        w.detect()
        self.wait_state("idle")
        self.stations[-1].force = "error"
        w.next_piece()
        self.wait_state("error")
        self.assertTrue(w.banner.btn_3d.isEnabled())           # 設備異常的結果也可檢視
        snap, _ = w.plate_snapshot()
        errs = [p for p in w.result.points if p.state == "err"]
        self.assertTrue(errs)
        from flatness import lan
        by = {p.key: p for p in snap.points}
        for e in errs:
            self.assertIsNone(by[f"{lan.row_no(e.key)}-{e.probe_id}"].value_mm)

    def test_3d_refused_when_position_unset(self):  # POS-07：任一使用中探頭位置未定 → 警告，不開視窗
        from unittest import mock
        from flatness.plate3d import dialog
        self.positioned({("00:01:FC:DE:3A:76", 3): None})
        w = self.win
        w.detect()
        self.wait_state("idle")
        self.stations[-1].force = "pass"
        w.next_piece()
        self.wait_state("pass")
        snap, plate = w.plate_snapshot()
        self.assertEqual(snap.unplaced, ("第 2 台 中排 右中",))
        with mock.patch.object(dialog, "show_message") as sm, mock.patch.object(dialog, "Plate3DDialog") as dlg:
            w.open_3d()
        dlg.assert_not_called()
        text = sm.call_args[0][1]
        self.assertTrue(text.startswith("無法繪製 3D：有 1 個探頭未設定位置（第幾排、第幾點）。"), text)
        self.assertIn("第 2 台 中排 右中", text)
        self.assertIn("請工程人員在設備設定設定探頭位置", text)

    def test_3d_refuse_message(self):  # P3D-02：有效點不足 → 警告，不開視窗
        from unittest import mock
        from flatness import plate3d
        from flatness.plate3d import dialog
        snap = plate3d.Snapshot("1", "PASS", (plate3d.ProbeReading("1-1", "前排 左", 250, 300, 0.01, 0.2, "ok"),
                                               plate3d.ProbeReading("1-2", "前排 右", 750, 300, 0.0, 0.2, "ok")))
        with mock.patch.object(dialog, "show_message", return_value=0) as sm, \
                mock.patch.object(dialog.Plate3DDialog, "exec", return_value=0) as ex:
            self.assertIsNone(plate3d.open_plate3d(self.win, snap, plate3d.PlateConfig()))
        self.assertIn("目前設定只有 2 個探頭", sm.call_args[0][1])
        self.assertEqual(sm.call_args[1]["kind"], "warn")
        ex.assert_not_called()

    def test_plate_size_button(self):  # P3D-10
        from unittest import mock
        from flatness.plate3d import config as pc
        from flatness.plate3d.plate_dialog import PlateDialog
        store = {}

        class Fake:
            def value(self, k):
                return store.get(k)

            def setValue(self, k, v):
                store[k] = v
        w = self.win
        dlg = PlateDialog(pc.PlateConfig())
        dlg.edits["length"].setText("0")
        self.assertFalse(dlg.save.isEnabled())
        self.assertIn("長須為 1～5000 mm", dlg.error.text())
        dlg.edits["length"].setText("abc")
        self.assertIn("長須為數字", dlg.error.text())
        for f, v in (("length", "800"), ("width", "400"), ("height", "3")):
            dlg.edits[f].setText(v)
        self.assertTrue(dlg.save.isEnabled())
        dlg.save.click()
        self.assertEqual(dlg.result_plate, pc.PlateConfig(800, 400, 3))
        with mock.patch.object(pc, "_settings", return_value=Fake()), \
                mock.patch("flatness.plate3d.plate_dialog.PlateDialog") as PD, \
                mock.patch.object(w, "_modal", return_value=1):
            PD.return_value.result_plate = pc.PlateConfig(800, 400, 3)
            w.open_plate_size()
            self.assertEqual(w.btn_plate.text(), "板子 800×400×3 mm")
            self.assertEqual(pc.load(), pc.PlateConfig(800, 400, 3))   # 重新啟動後保留

    def test_short_wait_reads_without_countdown(self):  # MEA-03：0.5 秒後讀取，不顯示倒數數字
        w = self.win
        w.countdown_s = 0.5
        w.detect()
        self.wait_state("idle")
        self.stations[-1].force = "pass"
        t0 = time.monotonic()
        w.next_piece()
        self.assertEqual(w.banner.state, "reading")
        self.assertIn("請勿移動表面", w.banner.say.text())
        self.assertTrue(w.busy)
        self.wait_state("pass")
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)
        self.assertLess(time.monotonic() - t0, 2.5)

    def test_export_custom_name_and_folder(self):  # EXP-02、EXP-03、EXP-06
        from unittest import mock
        from PySide6.QtWidgets import QWidget
        from flatness.ui import main_window as mw
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        w = self.win
        w.detect()
        self.wait_state("idle")
        w.next_piece()
        self.wait_state("pass", "fail", "error")
        w.next_piece()                                    # 寫入第一片
        self.wait_state("pass", "fail", "error")
        with mock.patch.object(mw, "detect_data_dir", return_value=Path(tmp.name)):  # EXP-06：模擬隨身碟掛載於檢測數據
            dlg = mw.ExportDialog(w.sink, w)
            holder = QWidget()
            self.addCleanup(holder.deleteLater)
            dlg.setParent(holder, dlg.windowFlags())      # 同 _modal：顯示時移到遮罩層下
            self.addCleanup(dlg.deleteLater)
            self.assertEqual(dlg.name.text(), f"平整檢查_{datetime.now():%Y-%m-%d}")  # 預設檔名
            self.assertEqual(dlg.folder_edit.text(), tmp.name)                    # EXP-06 預設資料夾（偵測到的檢測數據掛載點）
            dlg.name.setText("A線 第1班")                                          # 使用者改檔名
            self.assertIn(str(Path(tmp.name) / "A線 第1班.xlsx"), dlg.info.text())
            dlg._save()
            out = Path(tmp.name) / "A線 第1班.xlsx"
            self.assertTrue(out.exists())
            self.assertIn("已儲存 1 筆", dlg.info.text())
            self.assertIn(str(out), dlg.info.text())                             # 顯示完整路徑
            self.assertTrue(dlg.open_folder.isVisibleTo(dlg))
            self.assertIn("已儲存 1 筆", w.toast.history[-1])
            out.write_bytes(b"old")                                              # 同名檔案：要再按一次
            dlg._save()
            self.assertEqual(dlg.save.text(), "覆蓋儲存")
            self.assertEqual(out.read_bytes(), b"old")
            dlg._save()
            self.assertNotEqual(out.read_bytes(), b"old")
            dlg.name.setText("a/b")                                              # 不允許的字元
            self.assertFalse(dlg.save.isEnabled())
            self.assertIn("檔名不可包含 /", dlg.info.text())
            dlg.name.setText("x")
            sub = Path(tmp.name) / "usb"
            sub.mkdir()
            dlg.folder_edit.textEdited.emit(str(sub))                            # 直接輸入資料夾
            self.assertIn(str(sub / "x.xlsx"), dlg.info.text())
            dlg._save()
            self.assertTrue((sub / "x.xlsx").exists())
            from flatness.ui import widgets                                     # 選檔實際走 widgets.pick_path
            with mock.patch.object(widgets.QFileDialog, "exec", return_value=mw.QDialog.Accepted), \
                    mock.patch.object(widgets.QFileDialog, "selectedFiles", return_value=[tmp.name]):
                dlg._choose_folder()                                             # 變更資料夾（App 內建視窗）
            self.assertEqual((dlg.folder, dlg.folder_edit.text()), (Path(tmp.name), tmp.name))
            with mock.patch.object(widgets.QFileDialog, "exec", return_value=mw.QDialog.Rejected):
                dlg._choose_folder()                                             # 取消：不變
            self.assertEqual(dlg.folder, Path(tmp.name))
            dlg.folder_edit.textEdited.emit(str(sub / "gone"))                   # 不存在的資料夾
            self.assertFalse(dlg.save.isEnabled())
            self.assertIn("資料夾不存在", dlg.info.text())

    def test_detect_data_dir_follows_usb(self):  # EXP-06：匯出預設資料夾依 /media 下的隨身碟掛載
        from unittest import mock
        from flatness.ui import main_window as mw
        with tempfile.TemporaryDirectory() as root:
            root_p = Path(root)
            home_p = root_p / "home"
            home_p.mkdir()
            media = root_p / "media" / "tester"
            media.mkdir(parents=True)
            usb = media / "MYUSB"
            usb.mkdir()
            with mock.patch.object(mw, "MEDIA_ROOT", root_p / "media"), \
                    mock.patch.object(mw.getpass, "getuser", return_value="tester"), \
                    mock.patch.object(mw.Path, "home", return_value=home_p):
                # /media/tester/MYUSB 是掛載點 → 用它
                with mock.patch.object(mw.os.path, "ismount", side_effect=lambda p: str(p) == str(usb)):
                    self.assertEqual(mw.detect_data_dir(), usb)
                # 沒有任何掛載 → 家目錄
                with mock.patch.object(mw.os.path, "ismount", return_value=False):
                    self.assertEqual(mw.detect_data_dir(), home_p)
                # /media/tester 不存在（整個資料夾沒建）→ 家目錄
                with mock.patch.object(mw, "MEDIA_ROOT", root_p / "nomedia"), \
                        mock.patch.object(mw.os.path, "ismount", return_value=True):
                    self.assertEqual(mw.detect_data_dir(), home_p)

    def test_first_next_writes_nothing(self):  # MEA-02
        self.win.detect()
        self.wait_state("idle")
        self.win.next_piece()
        self.assertEqual(self.win.sink.rows, [])

    def test_device_error_and_auto_retry_text(self):  # JDG-04、DEV-05、DEV-06
        w = self.win
        w.detect()
        self.wait_state("idle")
        self.stations[-1].force = "error"
        w.next_piece()
        self.wait_state("error")
        self.assertIn("探頭無回應", w.banner.say.text())
        self.assertIn("10</b> 秒後自動重新偵測", w.banner.say.text())
        self.assertFalse(w.banner.btn_next.isEnabled())
        self.assertEqual(w.result.judgment, "ERROR")

    def test_unreachable_device_marks_row(self):  # DEV-04、UI-07
        from flatness import measure
        w = self.win
        st = self.stations[-1]
        st.detect = lambda: [measure.DeviceStatus("row-1"), measure.DeviceStatus("row-2", reachable=False),
                             measure.DeviceStatus("row-3")]
        w.detect()
        self.wait_state("error")
        self.assertIn("第 2 台 中排 DL-EN1 偵測不到", w.banner.say.text())
        self.assertTrue(all(t.dev_text.text() == "DL-EN1 偵測不到" for t in w.dev_tiles["row-2"]))
        self.assertEqual(w.flags["dev"], "第 2 台 中排 偵測不到")

    def test_standard_from_probe_limits(self):  # JDG-06：允收標準為 下限、上限，取代 config.toml，預設 ±0.2
        from flatness import measure
        self.be.cfg.standards.clear()                     # config.toml 的 [standards] 不再使用
        std = self.be.standards()
        self.assertEqual((std["row-1"][1].nominal, std["row-1"][1].lower, std["row-1"][1].upper), (0.0, -0.2, 0.2))
        self.win.rebuild(self.be.definition)
        self.win.detect()
        self.wait_state("idle")                           # 沒有「未設定允收標準」
        s = std["row-1"][1]
        self.assertEqual((measure.judge(0.1999, s), measure.judge(0.2001, s), measure.judge(-0.2001, s)),
                         (measure.OK, measure.HI, measure.LO))

    def test_settings_saved_rebuilds_and_detects(self):  # 5.10 儲存後
        from flatness import lan
        w = self.win
        w.detect()
        self.wait_state("idle")
        old = self.store.load()
        new = [d.copy() for d in old]
        lan.set_status(new, "00:01:FC:DE:3A:76", lan.MAINT, NET)
        result = self.be.apply(old, new)
        w._on_settings_saved(result, lan.diff(old, new))
        self.assertTrue(all(t.state == "maint" for t in w.dev_tiles["row-2"]))
        self.assertEqual(sorted({k for k, _ in w.tiles}), ["row-1", "row-3"])
        self.assertEqual([d["key"] for d in self.stations[-1].definition["dl_en1"]], ["row-1", "row-3"])
        self.wait_state("idle")
        self.assertEqual(w.detect_count, 2)

    def test_maint_row_not_measured(self):  # DSC-15
        from flatness import lan
        old = self.store.load()
        new = [x.copy() for x in old]
        lan.set_status(new, "00:01:FC:DE:3A:76", lan.MAINT, NET)
        result = self.be.apply(old, new)
        w = self.win
        w.rebuild(result.layout)
        self.assertTrue(all(t.state == "maint" and t.m.text() == "維修中" for t in w.dev_tiles["row-2"]))
        self.assertEqual(w.flags["maint"], "第 2 台 中排 維修中")
        self.assertNotIn(("row-2", 1), w.tiles)
        w.detect()
        self.wait_state("idle")
        self.assertIn("2 台 DL-EN1、8 個探頭正常", w.sum_text.text())
        self.stations[-1].force = "pass"
        w.next_piece()
        self.wait_state("pass")
        self.assertEqual({p.key for p in w.result.points}, {"row-1", "row-3"})
        self.assertIn("8 個量測點都在標準範圍內", w.banner.say.text())

    def test_flags(self):  # 5.1 系統狀態提示
        w = self.win
        w._on_bootp(False, "dnsmasq 異常結束")
        w.set_flag("db", "無法讀取資料庫，使用上次的設定")
        pump(self.app)
        texts = [w.flag_box.itemAt(i).widget().text() for i in range(w.flag_box.count())]
        self.assertTrue(any("BOOTP 服務停止" in t for t in texts))
        self.assertTrue(any("無法讀取資料庫" in t for t in texts))
        w._on_bootp(True, "")
        pump(self.app)
        texts = [w.flag_box.itemAt(i).widget().text() for i in range(w.flag_box.count())]
        self.assertFalse(any("BOOTP" in t for t in texts))

    def _centered(self, dlg):
        host = dlg.parentWidget()
        self.assertIs(host, self.win.backdrop)
        g = dlg.geometry()
        self.assertLessEqual(abs(g.center().x() - host.width() / 2), 1)
        self.assertLessEqual(abs(g.center().y() - host.height() / 2), 1)
        self.assertTrue(host.rect().contains(g))

    def test_settings_dialog_centered(self):  # UI-09、UI-10
        from PySide6.QtCore import QTimer
        from flatness.ui.settings_dialog import SettingsDialog
        w = self.win
        w.show()
        dlg = SettingsDialog(self.be, w)
        checks = []

        def check():
            self._centered(dlg)                 # 步驟一（密碼）
            checks.append(dlg.size().width())
            dlg.enter_edit()                    # 步驟二：對話框變大後仍置中
            pump(self.app, 0.05)
            self._centered(dlg)
            self.assertEqual(dlg.size(), w.backdrop.size())  # UI-10：編輯步驟佔滿主畫面
            checks.append(dlg.size().width())
            w.resize(1400, 900)                 # 主畫面改變大小後仍佔滿、置中
            pump(self.app, 0.05)
            self._centered(dlg)
            self.assertEqual(dlg.size(), w.backdrop.size())
            checks.append(dlg.size().width())
            dlg.done(0)
        QTimer.singleShot(0, check)
        w._modal(dlg)
        self.assertEqual(len(checks), 3)
        self.assertLess(checks[0], checks[1])
        self.assertFalse(w.backdrop.isVisible())

    def test_message_box_centered(self):  # UI-09：設定頁的確認、警告訊息框
        from PySide6.QtCore import QTimer
        from flatness.ui.settings_dialog import SettingsDialog
        from flatness.ui.widgets import MessageDialog
        w = self.win
        w.show()
        dlg = SettingsDialog(self.be, w)
        answers = []

        def in_settings():
            dlg.enter_edit()
            dlg.select("00:01:FC:DE:3A:76")
            dlg.name_edit.setText("中段")
            dlg.name_edit.textEdited.emit("中段")

            def in_message():
                box = next(x for x in w.findChildren(MessageDialog) if x.isVisible())
                host = box.parentWidget()
                g = box.geometry()
                answers.append(abs(g.center().x() - host.width() / 2) <= 1 and
                               abs(g.center().y() - host.height() / 2) <= 1)
                self.assertIn("有尚未儲存的變更", box.findChildren(type(dlg.info))[1].text())
                box.buttons[1].click()                 # 確定 → 放棄變更並關閉
            QTimer.singleShot(0, in_message)
            dlg.reject()
        QTimer.singleShot(0, in_settings)
        w._modal(dlg)
        self.assertEqual(answers, [True])
        self.assertFalse(dlg.isVisible())

    def test_export_dialog_centered(self):  # UI-09
        from PySide6.QtCore import QTimer
        from flatness.ui.main_window import ExportDialog
        w = self.win
        w.show()
        dlg = ExportDialog(w.sink, w)
        ok = []

        def check():
            self._centered(dlg)
            ok.append(True)
            dlg.done(0)
        QTimer.singleShot(0, check)
        w._modal(dlg)
        self.assertEqual(ok, [True])

    def test_close_writes_pending(self):  # DAT-05
        w = self.win
        w.detect()
        self.wait_state("idle")
        w.next_piece()
        self.wait_state("pass", "fail", "error")
        w.close()
        self.assertEqual(len(w.sink.rows), 1)


if __name__ == "__main__":
    unittest.main()


class CalibrationUiTest(UiBase):  # CAL-01、CAL-05、CAL-06、CAL-08
    MAC = "00:01:FC:DE:3A:76"

    class Station:
        """模擬放大器：原始值 base，歸零後讀值扣除基準。"""

        def __init__(self, base=12.4987, noise=0.0):
            self.base, self.noise, self.calls, self.ops, self.zero = base, noise, [], [], 0.0

        def prepare_preset(self, key, pid):
            return {}

        def preset(self, key, pid, execute):
            self.ops.append((pid, "execute" if execute else "reset"))
            self.zero = self.base if execute else 0.0

        def response_time(self, key, pid):
            return 0.0

        def sample(self, key, pid, n, interval, cancel=None):
            self.calls.append((key, pid, n))
            return [self.base - self.zero + (self.noise if i % 2 else -self.noise) for i in range(n)]

        def resolution(self, key, pid):
            return 0.0001

    def dialog(self, station):
        from flatness.ui import settings_dialog
        from flatness.ui.settings_dialog import SettingsDialog
        self.be = self.make_backend()
        self.msgs = []

        def answer(origin, text, **kw):  # 「開始校準」按右側主要按鍵
            self.msgs.append((kw.get("title"), text, kw.get("buttons")))
            return len(kw.get("buttons", ("確定",))) - 1
        orig = settings_dialog.show_message
        settings_dialog.show_message = answer
        self.addCleanup(setattr, settings_dialog, "show_message", orig)
        d = SettingsDialog(self.be, calibrator=lambda: station)
        self.addCleanup(d.deleteLater)
        self.saved = []
        d.saved.connect(lambda r, p: self.saved.append(r))
        d.enter_edit()
        d.select(self.MAC)
        return d

    def btn(self, d, row):
        from flatness.ui.settings_dialog import P_BTN
        return d.probe_table.cellWidget(row, P_BTN)

    def test_calibrate_adopt_and_delete_last(self):
        st = self.Station()
        d = self.dialog(st)
        from flatness.ui.settings_dialog import P_CAL, P_DESC
        self.assertEqual(d.probe_table.item(1, P_CAL).text(), "未校準")
        self.assertTrue(self.btn(d, 1).isEnabled())
        self.btn(d, 1).click()                                   # 只校準探頭 2（CAL-A7）
        self.assertEqual(st.calls, [("row-2", 2, 20), ("row-2", 2, 5)])
        self.assertEqual(st.ops, [(2, "reset"), (2, "execute")])  # 先清除之前的歸零
        self.assertIn("放大器已歸零", self.msgs[-1][1])
        probes = by_mac(self.store.load())[self.MAC].config["probes"]
        self.assertAlmostEqual(probes[1]["zero_offset"], 12.4987)
        self.assertIn("zeroed_at", probes[1])
        self.assertNotIn("zero_offset", probes[0])
        self.assertEqual(len(self.saved), 1)                     # 主畫面以新的歸零基準重建
        self.assertNotEqual(d.probe_table.item(1, P_CAL).text(), "未校準")
        (rec,) = self.store.calibrations
        self.assertEqual((rec["probe_id"], rec["result"], rec["adopted"]), (2, "PASS", True))
        self.assertFalse(d.is_dirty())                           # 通過即寫入，不需儲存
        d.probe_table.setCurrentCell(d.probe_table.rowCount() - 1, P_DESC)  # 刪除最後一支（PDT-05）
        d.btn_probe_del.click()
        self.assertNotEqual(d.probe_table.item(1, P_CAL).text(), "未校準")    # 其餘探頭的校準保留
        for r in range(d.probe_table.rowCount()):                # 有未儲存變更：不可校準
            self.assertFalse(self.btn(d, r).isEnabled())
        self.assertIn("先儲存", self.btn(d, 0).toolTip())

    def test_failed_calibration_leaves_uncalibrated(self):  # CAL-05：放大器已清除，資料庫跟著清除
        st = self.Station()
        d = self.dialog(st)
        self.btn(d, 0).click()
        self.assertIn("zero_offset", by_mac(self.store.load())[self.MAC].config["probes"][0])
        st.noise = 0.01
        self.btn(d, 0).click()
        self.assertEqual(st.ops, [(1, "reset"), (1, "execute"), (1, "reset")])  # 第二次：清除後取樣不穩定
        self.assertNotIn("zero_offset", by_mac(self.store.load())[self.MAC].config["probes"][0])
        self.assertIn("讀值不穩定", self.msgs[-1][1])
        self.assertIn("未校準", self.msgs[-1][1])
        from flatness.ui.settings_dialog import P_CAL
        self.assertEqual(d.probe_table.item(0, P_CAL).text(), "未校準")
        self.assertEqual(len(self.saved), 2)
        self.assertEqual([(r["result"], r["adopted"]) for r in self.store.calibrations],
                         [("PASS", True), ("FAIL", False)])

    def test_failed_uncalibrated_probe_changes_nothing(self):
        d = self.dialog(self.Station(noise=0.01))
        before = by_mac(self.store.load())[self.MAC].config
        self.btn(d, 0).click()
        self.assertEqual(by_mac(self.store.load())[self.MAC].config, before)
        self.assertEqual(self.saved, [])

    def test_no_calibrator_or_not_live(self):
        from flatness.ui.settings_dialog import SettingsDialog
        self.be = self.make_backend()
        d = SettingsDialog(self.be)
        self.addCleanup(d.deleteLater)
        d.enter_edit()
        d.select(self.MAC)
        from flatness.ui.settings_dialog import P_BTN
        self.assertFalse(d.probe_table.cellWidget(0, P_BTN).isEnabled())   # 示範以外沒有校準來源
