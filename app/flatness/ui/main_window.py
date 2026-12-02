"""主畫面（畫面設計規格第 4、5 節；需求規格書 3.1～3.4、UI-01～UI-08）。

由上而下：頂端工具列 → 編號列 → 結果橫幅 → 依探頭位置的第 1～5 排，最後是「未設定位置」區（POS-04）。
量測來源（Station）與結果寫入（ResultSink）由外部提供；偵測與讀取在背景執行緒進行，畫面不凍結。
"""

from __future__ import annotations

import getpass
import html
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QDateEdit, QDialog, QFileDialog, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from .. import lan, measure, plate3d, positions
from ..plate3d import config as plate3d_config
from ..measure import ERR, HI, LO, OK
from . import icons
from .theme import C, num_font, text_font
from .widgets import Backdrop, Dot, Toast, pick_path

log = logging.getLogger(__name__)

WORD = {OK: "合格", HI: "偏高", LO: "偏低", ERR: "異常"}
BADGE_ICON = {OK: "pass", HI: "hi", LO: "lo", ERR: "err"}


def make_serial(now: datetime | None = None) -> str:
    """DAT-01：17 碼 YYYYMMDDHHmmssSSS。"""
    now = now or datetime.now()
    return now.strftime("%Y%m%d%H%M%S") + f"{now.microsecond // 1000:03d}"


def f3(v: float) -> str:
    return f"{v:.3f}"


@dataclass
class PointResult:
    key: str
    probe_id: int
    device_name: str
    description: str
    device_mac: str
    state: str                      # ok／hi／lo／err
    value: float | None = None
    std: object = None
    raw: str = ""
    error: str | None = None
    zero_offset: float | None = None  # 量測當時的歸零基準（CAL-09）
    best_offset: float | None = None  # 量測當時整片最高讀值 hi（Step3 參考點，Step3＝hi−讀值，JDG-07）；非判定點為 None
    pos_row: int | None = None        # 量測當時的位置（POS-08）；未定為 None
    pos_point: int | None = None
    row_name: str | None = None


@dataclass
class InspectionResult:
    """畫面上的一片結果；按「下一片」時寫入（MEA-01、MEA-06、DAT-02）。"""
    serial: str
    measured_at: datetime
    judgment: str                   # PASS／FAIL／ERROR
    rereads: int
    points: list = field(default_factory=list)
    written: bool = False


class MemorySink:
    """結果寫入（示範用）：只記錄在記憶體；資料庫寫入（DAT-02～DAT-05）於量測整合時實作。"""
    real = False

    def __init__(self):
        self.rows: list[InspectionResult] = []

    def write(self, result: InspectionResult):
        self.rows.append(result)
        log.info("示範模式：編號 %s 結果 %s（未寫入資料庫）", result.serial, result.judgment)

    def count(self, day) -> int:
        return sum(1 for r in self.rows if r.measured_at.date() == day)

    def export(self, day, path) -> int:
        from .. import export
        from ..results import to_record
        recs = []
        for r in self.rows:
            if r.measured_at.date() == day:
                rec = to_record(r, "DEMO")
                rec["head"]["measured_at"] = r.measured_at
                recs.append(rec)
        return export.write_xlsx(path, recs, day)


class _Relay(QObject):
    detected = Signal(object)
    read_done = Signal(object)
    failed = Signal(str)
    sink_event = Signal(object)    # 結果寫入資料庫的進度（DAT-04）


# ====================================================================== 元件

class ScaleBar(QWidget):
    """刻度條（5.6）：允收區間佔中間 60%，標準值線固定 50%，三角形指標依公式定位。"""

    def __init__(self):
        super().__init__()
        self.k = 1.0
        self.setFixedHeight(56)
        self.value = self.std = None
        self.color = C["ink"]

    def set_scale(self, k: float):
        self.k = k
        self.setFixedHeight(max(3, round(56 * k)))    # 上標校正值（放大）、下標上下限（對齊綠色區間左右邊緣）（JDG-07）；UI-11 完整優先，下限放寬
        self.update()

    def set(self, value, std, color):
        self.value, self.std, self.color = value, std, color
        self.update()

    @staticmethod
    def _lim(v: float) -> str:
        return "0" if v == 0 else f"{v:+g}"

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, k = self.width(), self.k
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(C["line"]))
        p.drawRoundedRect(QRectF(0, 31 * k, w, 6 * k), 3 * k, 3 * k)   # 軌道
        ok = QColor(C["go"])
        ok.setAlphaF(0.35)
        p.setBrush(ok)
        p.drawRoundedRect(QRectF(w * 0.2, 27 * k, w * 0.6, 14 * k), 2, 2)  # 允收區間（中間 60%）
        p.setBrush(QColor(C["ink-2"]))
        p.drawRect(QRectF(w * 0.5 - 1, 24 * k, 2, 20 * k))                 # 標準值線（50%）
        lbl_px = max(1, round(12 * k))
        val_px = max(1, round(16 * k))      # 校正值字體放大（原 12 → 16，JDG-07）；UI-11 完整優先，下限放寬
        if self.value is not None and self.std is not None:   # 三角指標（依校正值定位）＋上方標校正值
            span = (self.std.upper - self.std.lower) / 0.6
            start = self.std.lower - span * 0.2
            pct = max(0.02, min(0.98, (self.value - start) / span))
            x = w * pct
            p.setBrush(QColor(self.color))
            p.drawPolygon(QPolygonF([QPointF(x - 9 * k, 20 * k), QPointF(x + 9 * k, 20 * k), QPointF(x, 30 * k)]))
            p.setPen(QColor(self.color))
            p.setFont(text_font(val_px, 700))
            cw = w * 0.42
            cx = min(max(x - cw / 2, 0.0), w - cw)
            p.drawText(QRectF(cx, 0, cw, 20 * k), Qt.AlignHCenter | Qt.AlignVCenter, f3(self.value))
        if self.std is not None:            # 綠色區間左邊緣標下限、右邊緣標上限
            p.setPen(QColor(C["ink-2"]))
            p.setFont(text_font(lbl_px))
            lw = w * 0.26
            p.drawText(QRectF(w * 0.2 - lw / 2, 42 * k, lw, 13 * k), Qt.AlignHCenter | Qt.AlignVCenter,
                       self._lim(self.std.lower))
            p.drawText(QRectF(w * 0.8 - lw / 2, 42 * k, lw, 13 * k), Qt.AlignHCenter | Qt.AlignVCenter,
                       self._lim(self.std.upper))


class ProbeTile(QFrame):
    """探頭方塊（5.5）：大字位置名稱、小字所屬「第 N 台 DL-EN1 名稱」（POS-05）。"""

    def __init__(self, description: str, std, device: str = ""):
        super().__init__()
        self.std = std
        self.k = 1.0                     # 依螢幕自動縮放（UI-11）
        self.ip_tag_text = ""            # IP 不符（DSC-20）的附加標示；空字串表示沒有
        self.down = False                # 偵測不到：不加 IP 不符標示（PROPOSAL §5.5）
        self.setObjectName("probe")
        lay = self._lay = QVBoxLayout(self)
        top = QHBoxLayout()
        name_col = QVBoxLayout()
        name_col.setSpacing(0)
        self.pos = QLabel(description)
        name_col.addWidget(self.pos)
        sub = QHBoxLayout()
        sub.setSpacing(6)
        self.sub = QLabel(device)
        self.sub.setStyleSheet(f"color:{C['ink-2']}")
        sub.addWidget(self.sub)
        self.ip_tag = QLabel()
        self.ip_tag.hide()
        sub.addWidget(self.ip_tag)
        sub.addStretch()
        name_col.addLayout(sub)
        top.addLayout(name_col)
        top.addStretch()
        self.badge_icon = QLabel()
        self.badge_text = QLabel()
        top.addWidget(self.badge_icon)
        top.addSpacing(6)
        top.addWidget(self.badge_text)
        lay.addLayout(top)

        # 測量值在左（大字）、允收在右；移除「標準值」（JDG-07，2026-12-02 改以 Step3 判定、不再顯示標準值）
        grid = self._grid = QGridLayout()
        self._keys = []
        for k in ("測量值", "允收"):
            lb = QLabel(k)
            lb.setStyleSheet(f"color:{C['ink-2']}")
            self._keys.append(lb)
        self.m = QLabel("—")
        self.m.setTextFormat(Qt.RichText)
        self.rg = QLabel(f"{f3(std.lower)} ～ {f3(std.upper)}" if std else "未設定")
        grid.addWidget(self._keys[0], 0, 0, 2, 1, Qt.AlignLeft | Qt.AlignVCenter)
        grid.addWidget(self.m, 0, 1, 2, 1, Qt.AlignLeft | Qt.AlignVCenter)
        grid.addWidget(self._keys[1], 0, 2, Qt.AlignRight | Qt.AlignBaseline)
        grid.addWidget(self.rg, 0, 3, Qt.AlignLeft | Qt.AlignBaseline)
        self.rg.setStyleSheet(f"color:{C['ink-2']}")
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        self.scale = ScaleBar()
        lay.addWidget(self.scale)
        self.note = QLabel()
        self.note.setStyleSheet(f"color:{C['ng']}")
        # 隱藏時保留位置：方塊高度不隨結果改變，排的大小固定（UI-11）
        sp = self.scale.sizePolicy()
        sp.setRetainSizeWhenHidden(True)
        self.scale.setSizePolicy(sp)
        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{C['line']}")
        lay.addWidget(sep)
        dev = QHBoxLayout()
        dev.setSpacing(6)
        self.dot = Dot()
        self.dev_text = QLabel()
        dev.addWidget(self.dot)
        dev.addWidget(self.dev_text)
        dev.addStretch()
        dev.addWidget(self.note)  # 超出多少等說明放在設備狀態列右側，不另佔一列（UI-11）
        lay.addLayout(dev)
        self._fx = QGraphicsOpacityEffect(self)
        self._fx.setOpacity(1.0)
        self.setGraphicsEffect(self._fx)
        self.state = "blank"
        self._last = (self.set_blank, ("stale", ""), {})
        self.set_scale(1.0)

    def _px(self, v: float) -> int:
        return max(1, round(v * self.k))

    def _fpx(self, v: float) -> int:
        """字級：隨縮放比例等比縮小（UI-11，2026-11-23 PO：完整顯示優先，排多／螢幕小時字可小於 12px）；保留 1px 下限避免為 0。"""
        return max(1, round(v * self.k))

    def set_scale(self, k: float):
        """依縮放比例設定字級、間距與刻度條（UI-11）；目前的顯示內容以同樣參數重畫。"""
        self.k = k
        px = self._px
        self._lay.setSpacing(px(8))
        self.badge_icon.setFixedSize(px(36), px(36))  # 有無徽章時高度相同
        self._grid.setHorizontalSpacing(px(10))
        self._grid.setVerticalSpacing(px(2))
        self.pos.setFont(text_font(self._fpx(20), 700))
        self.sub.setFont(text_font(self._fpx(13)))
        self.ip_tag.setFont(text_font(self._fpx(13), 700))
        self.badge_text.setFont(text_font(self._fpx(22), 900))
        for lb in self._keys:
            lb.setFont(text_font(self._fpx(15)))
        self.rg.setFont(num_font(self._fpx(18)))
        self.note.setFont(text_font(self._fpx(18), 700))
        self.dev_text.setFont(text_font(self._fpx(14)))
        self.scale.set_scale(k)
        # 預留測量值寬度（例如「-88.888 mm」），有結果時方塊不變寬
        big = QFontMetrics(num_font(self._fpx(44), 700)).horizontalAdvance("-88.888")
        unit = QFontMetrics(num_font(self._fpx(18), 500)).horizontalAdvance(" mm")
        self.m.setMinimumWidth(big + unit + 4)
        # 預留測量值高度：數值與「mm」混排的行比單獨的「—」高；排高在空白狀態決定（_apply_scale），
        # 不預留時出現結果後測量值被壓扁裁切
        self.m.setMinimumHeight(0)
        self.m.setFont(num_font(self._fpx(44), 700))
        self.m.setText(self._value_html(-88.888))
        self.m.setMinimumHeight(self.m.sizeHint().height())
        # 預留設備狀態列高度：結果的紅字說明（18px 粗體）比「設備正常」（14px）高
        self.note.setText("低於下限 88.888")
        self.dev_text.setMinimumHeight(self.note.sizeHint().height())
        fn, args, kw = self._last
        fn(*args, **kw)

    def _frame(self, border_px, border, bg):
        # IP 不符（DSC-20）：警告色外框；偵測不到時不加（以設備異常優先）
        if self.ip_tag_text and not self.down:
            border_px, border = 5, C["warn"]
        self.ip_tag.setVisible(bool(self.ip_tag_text) and not self.down)
        # 邊框粗細不同時以內距補足，方塊內容與高度不變（UI-11）
        px, extra = self._px, 5 - border_px
        self._lay.setContentsMargins(px(14) + extra, px(12) + extra, px(14) + extra, px(12) + extra)
        self.setStyleSheet(f"QFrame#probe {{ background:{bg}; border:{border_px}px solid {border}; border-radius:6px; }}"
                           f" QFrame#probe QLabel {{ background: transparent; border: none; }}")

    def _device(self, color, text, bold=False, blink=False):
        self.dot.set_color(color, blink)
        self.dev_text.setText(text)
        self.dev_text.setStyleSheet(f"color:{C['ng'] if bold else C['ink-2']};{'font-weight:700' if bold else ''}")

    def set_blank(self, dev_color="stale", dev_text="", blink=False):
        """空白（倒數、讀取中）或偵測中：徽章與指標隱藏，測量值「—」。"""
        self._last = (self.set_blank, (dev_color, dev_text, blink), {})
        self.state = "blank"
        self._frame(3, C["line"], C["panel-2"])
        self.badge_icon.clear()
        self.badge_text.clear()
        self.m.setFont(num_font(self._fpx(44), 700))
        self.m.setText("—")
        self.m.setStyleSheet(f"color:{C['ink']}")
        self.scale.show()
        self.scale.set(None, self.std, C["ink"])
        self.note.hide()
        self._device(dev_color, dev_text, blink=blink)
        self.fade(False)

    def set_result(self, state, value=None, note="", device_text="設備正常", device_error=False, scale_value=None):
        # JDG-07（2026-12-02）：大字測量值與刻度指標皆為 Step3 補償值（value＝scale_value＝max−讀值）；判定、紀錄見呼叫處
        self._last = (self.set_result, (state, value, note, device_text, device_error), {"scale_value": scale_value})
        self.state = state
        color = C["go"] if state == OK else C["ng"]
        if state == OK:
            self._frame(3, C["go"], C["panel-2"])
        else:
            self._frame(5, C["ng"], C["ng-soft"])
        self.badge_icon.setPixmap(icons.pixmap(BADGE_ICON[state], color, self._px(36)))
        self.badge_text.setText(WORD[state])
        self.badge_text.setStyleSheet(f"color:{color}")
        if state == ERR:
            self.m.setFont(text_font(self._fpx(26), 900))
            self.m.setText("無數據")
            self.m.setStyleSheet(f"color:{C['ng']}")
            self.scale.hide()
        else:
            self.m.setFont(num_font(self._fpx(44), 700))
            self.m.setText(self._value_html(value))
            self.m.setStyleSheet(f"color:{C['ink'] if state == OK else C['ng']}")
            self.scale.show()
            self.scale.set(value if scale_value is None else scale_value, self.std,
                           C["ink"] if state == OK else C["ng"])
        self.note.setText(note)
        self.note.setVisible(bool(note) and note != device_text)  # 與設備狀態相同時不重複顯示
        if device_error:
            self._device("ng", device_text, bold=True)
        else:
            self._device("go", device_text)

    def set_maint(self, note: str = ""):
        """維修中（DSC-15、POS-05）：灰色，不連線、不量測、不判定，位置保留。
        note：BOOTP 拒絕配發時為「拿不到 IP・維修中」（DSC-23），不進入異常橫幅。"""
        self._last = (self.set_maint, (note,), {})
        self.state = "maint"
        self._frame(3, C["line"], C["panel-2"])
        self.badge_icon.clear()
        self.badge_text.setText("維修中")
        self.badge_text.setStyleSheet(f"color:{C['warn']}")
        self.m.setFont(text_font(self._fpx(26), 900))
        self.m.setText("維修中")
        self.m.setStyleSheet(f"color:{C['ink-2']}")
        self.rg.setText("—")  # 維修中不判定：不顯示「未設定」，以免看成異常
        self.scale.hide()
        self.note.hide()
        if note:
            self._device("ng", note, bold=True)
        else:
            self._device("stale", "不連線、不量測")
        self.fade(False)

    def set_ip(self, text: str):
        """IP 不符的附加標示（空字串取消）；方塊內容不變（PROPOSAL §5.5）。"""
        if text != self.ip_tag_text:
            self.ip_tag_text = text
            self.ip_tag.setText(text)
            self.ip_tag.setStyleSheet(f"background:{C['warn']};color:white;padding:0 6px;border-radius:3px;")
            fn, args, kw = self._last
            fn(*args, **kw)

    def set_down(self, down: bool):
        if down != self.down:
            self.down = down
            fn, args, kw = self._last
            fn(*args, **kw)

    def _value_html(self, value: float) -> str:
        return (f'{f3(value)}<span style="font-size:{self._fpx(18)}px;font-weight:500;color:{C["ink-2"]}">'
                f'&nbsp;mm</span>')

    def fade(self, on: bool):
        self._fx.setOpacity(0.55 if on else 1.0)


class PositionRow(QFrame):
    """位置排（POS-04、POS-12）：左欄排名稱與「第 N 排」，右欄每一格是一個有探頭的點（各排相同的欄）；
    這一排在該點沒有探頭時為透明空位（不畫框），後面的方塊不往左補位。

    「未設定位置」區也用本類別：每列的個數等於欄數（UI-11 以列計算）。
    """

    def __init__(self, title: str, tag: str, slots: list, cols: int | None = None, unassigned: bool = False):
        super().__init__()
        self.title, self.tag, self.unassigned = title, tag, unassigned
        self.setObjectName("row")
        lay = self._lay = QHBoxLayout(self)
        left = self._left = QFrame()
        left.setObjectName("rowname")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(4, 10, 4, 10)
        ll.setSpacing(6)
        ll.addStretch()
        # 不自動換行：左欄寬度隨縮放改變，自動換行的高度會受前一次寬度影響，排高不穩定（UI-11）
        self.name = QLabel(title)
        self.name.setAlignment(Qt.AlignCenter)
        ll.addWidget(self.name)
        self.unit_text = QLabel(tag)
        self.unit_text.setAlignment(Qt.AlignCenter)
        ll.addWidget(self.unit_text)
        ll.addStretch()
        lay.addWidget(left)
        grid = self._grid = QGridLayout()
        self.tiles: list[ProbeTile] = [t for t in slots if t is not None]
        self.empty: list[QFrame] = []
        self.cols = cols or len(slots)
        for c in range(self.cols):
            t = slots[c] if c < len(slots) else None
            if t is None:  # 這一排在這一點沒有探頭：透明空位，保持各排對齊（POS-12）
                t = QFrame()
                t.setObjectName("slot")
                self.empty.append(t)
            # 每格一樣寬：不依方塊內容的寬度分配，各排同一點的方格上下對齊（POS-04）
            t.setSizePolicy(QSizePolicy.Ignored, t.sizePolicy().verticalPolicy())
            grid.addWidget(t, 0, c)
            grid.setColumnStretch(c, 1)
        lay.addLayout(grid, 1)
        self.setStyleSheet(f"QFrame#row {{ background:{C['panel']}; border:1px solid {C['line']}; border-radius:6px; }}"
                           f"QFrame#rowname {{ background:{C['warn-soft'] if unassigned else C['panel-2']};"
                           f" border-radius:4px; border:none; }}")
        self.name.setStyleSheet(f"color:{C['warn'] if unassigned else C['ink']}; background:transparent;")
        self.unit_text.setStyleSheet(f"color:{C['ink-2']}; background:transparent;")
        self.set_scale(1.0)

    @property
    def fixed_height(self) -> int:
        """此比例下排的固定高度（_apply_scale）：先讓方塊與排的版面重算，避免沿用上一個比例的高度。"""
        for t in self.tiles:
            t.layout().invalidate()
        self._grid.invalidate()
        self._lay.invalidate()
        return self._lay.sizeHint().height() + 2

    @property
    def min_width(self) -> int:
        """此比例下排的最小寬度：每一格都要放得下最寬的方塊內容（每格一樣寬，_fit 以此檢查寬度）。"""
        tile = max((t.minimumSizeHint().width() for t in self.tiles), default=0)
        m = self._lay.contentsMargins()
        return (m.left() + m.right() + self._left.width() + self._lay.spacing()
                + self.cols * tile + (self.cols - 1) * self._grid.horizontalSpacing())

    def set_scale(self, k: float):
        """排與探頭方塊依縮放比例調整（UI-11）。"""
        px = lambda v: max(1, round(v * k))  # noqa: E731
        self._k = k
        m = max(1, round(12 * k))
        self._lay.setContentsMargins(m, m, m, m)
        self._lay.setSpacing(px(12))
        self._left.setFixedWidth(max(84, px(110)))
        self.name.setFont(text_font(max(1, px(26)), 900) if not self.unassigned else text_font(max(1, px(17)), 900))
        self.unit_text.setFont(text_font(max(1, px(12))))
        self._grid.setSpacing(px(10))
        for t in self.tiles:
            t.set_scale(k)


class TightText(QWidget):
    """依字形實際上下範圍排版的單行大字（橫幅的「不合格」「FAIL」）。

    中文字型的行高約為字級的 1.45 倍，上下留白很多；橫幅高度固定（UI-11），以行高排版時大字與副標
    放不下而被裁切。這裡高度只取字形本身的範圍，文字垂直置中繪製。
    """

    def __init__(self):
        super().__init__()
        self._text, self._color, self._spacing = "", QColor(C["ink"]), 0.0
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def text(self) -> str:
        return self._text

    def setText(self, text: str):
        self._text = text
        self._relayout()

    def set_style(self, color: str, spacing_em: float = 0.0):
        self._color, self._spacing = QColor(color), spacing_em
        self._relayout()

    def setFont(self, font):
        super().setFont(font)
        self._relayout()

    def _font(self):
        f = QFont(self.font())
        f.setLetterSpacing(QFont.AbsoluteSpacing, self._spacing * f.pixelSize())
        return f

    def _box(self):
        fm = QFontMetrics(self._font())
        r = fm.tightBoundingRect(self._text or " ")
        return fm, r

    def _relayout(self):
        fm, r = self._box()
        self.setFixedHeight(r.height() + 4 if self._text else 0)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        fm, r = self._box()
        return QSize(fm.horizontalAdvance(self._text) + 4, r.height() + 4 if self._text else 0)

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, _e):
        if not self._text:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setFont(self._font())
        p.setPen(self._color)
        _, r = self._box()
        p.drawText(2 - min(0, r.left()), (self.height() - r.height()) // 2 - r.top(), self._text)
        p.end()


class Banner(QFrame):
    """結果橫幅（5.3）。"""

    BUSY_STATES = ("countdown", "reading", "detecting", "booting")

    def __init__(self, on_reread, on_next, on_3d=None):
        super().__init__()
        self.setObjectName("banner")
        self.has_result = lambda: False   # 主畫面提供：畫面上有這一片的結果（P3D-01）
        self.k = 1.0                     # 依螢幕自動縮放（UI-11）
        lay = self._lay = QHBoxLayout(self)
        left = self._left = QHBoxLayout()
        self.icon = QLabel()
        left.addWidget(self.icon)
        words = QVBoxLayout()
        words.setSpacing(6)
        words.addStretch()
        self.word = TightText()
        self.sub = TightText()
        words.addWidget(self.word)
        words.addWidget(self.sub)
        words.addStretch()
        left.addLayout(words)
        lay.addLayout(left)
        self.say = QLabel()
        self.say.setTextFormat(Qt.RichText)
        self.say.setWordWrap(True)
        self.say.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay.addWidget(self.say, 1)
        self.btn_reread = QPushButton("重讀")
        self.btn_next = QPushButton("下一片")
        for b in (self.btn_reread, self.btn_next):
            b.setCursor(Qt.PointingHandCursor)
        self.btn_reread.clicked.connect(on_reread)
        self.btn_next.clicked.connect(on_next)
        self.btn_3d = QPushButton("3D 繪圖")  # P3D-01：與「下一片」間距多 14px，外觀同「重讀」
        self.btn_3d.setCursor(Qt.PointingHandCursor)
        if on_3d:
            self.btn_3d.clicked.connect(on_3d)
        acts = self._acts = QHBoxLayout()   # 按鍵間距 12px（5.3）
        acts.addWidget(self.btn_reread)
        acts.addWidget(self.btn_next)
        acts.addSpacing(14)
        self._gap_3d = acts.itemAt(acts.count() - 1).spacerItem()
        acts.addWidget(self.btn_3d)
        lay.addLayout(acts)
        self._spin_angle = 0
        self._spin = QTimer(self, interval=40, timeout=self._rotate)
        self.state = ""
        self._last = None
        self.set_scale(1.0)

    def _px(self, v: float) -> int:
        return max(1, round(v * self.k))

    def set_scale(self, k: float):
        """橫幅依縮放比例調整字級、圖示與按鍵（UI-11）；目前狀態以同樣參數重畫。"""
        self.k = k
        px = self._px
        # 上下內距 14：大字（112px 字形約 111px）＋ 副標「FAIL」需約 151px，固定高度 190 內放得下
        self._lay.setContentsMargins(px(32), px(14), px(32), px(14))
        self._lay.setSpacing(px(36))
        self._left.setSpacing(px(20))
        self.icon.setFixedSize(px(110), px(110))
        self.setFixedHeight(px(190))  # 固定高度：狀態改變時排的大小不跳動（UI-11）
        self.sub.setFont(num_font(px(40), 700))
        self.say.setFont(text_font(px(28), 500))
        for b in (self.btn_reread, self.btn_next, self.btn_3d):
            b.setFont(text_font(px(24), 700))
            b.setMinimumHeight(px(76))
        self._acts.setSpacing(px(12))
        self._gap_3d.changeSize(px(14), 0)
        self._acts.invalidate()
        self.btn_3d.setIcon(icons.icon("cube", C["ink"], px(28)))
        self.btn_3d.setIconSize(QSize(px(28), px(28)))
        if self._last is not None:
            self.set(*self._last[0], **self._last[1])

    def set(self, state: str, *, icon=None, word="", sub="", say="", word_px=112, color=None,
            reread=False, next_=False, spin=False, countdown=False):
        self._last = ((state,), dict(icon=icon, word=word, sub=sub, say=say, word_px=word_px, color=color,
                                     reread=reread, next_=next_, spin=spin, countdown=countdown))
        px = self._px
        self.state = state
        bg, border = {"pass": (C["go-soft"], C["go"]), "fail": (C["ng-soft"], C["ng"]),
                      "error": (C["ng-soft"], C["ng"])}.get(state, (C["panel"], C["line"]))
        self.setStyleSheet(f"QFrame#banner {{ background:{bg}; border:4px solid {border}; border-radius:8px; }}"
                           f" QFrame#banner QLabel {{ background:transparent; border:none; }}")
        color = color or {"pass": C["go"], "fail": C["ng"], "error": C["ng"]}.get(state, C["ink-2"])
        self._icon_name, self._icon_color = icon, color
        self._spin.stop()
        self._spin_angle = 0
        if icon:
            self.icon.setPixmap(icons.pixmap(icon, color, px(110)))
            self.icon.show()
            if spin:
                self._spin.start()
        else:
            self.icon.hide()
        self.word.setFont(num_font(px(112), 700) if countdown else text_font(px(word_px), 900))
        self.word.setText(word)
        self.word.set_style(C["ink"] if countdown else color, 0.05)
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))
        self.sub.set_style(color, 0.12)
        self.say.setText(say)
        self.btn_reread.setEnabled(reread)
        self.btn_next.setEnabled(next_)
        self.update_3d()
        primary = {"pass": C["go"], "fail": C["ng"], "error": C["ng"]}.get(state, C["ink"])
        self.btn_next.setStyleSheet(
            f"QPushButton {{ background:{primary}; color:white; border:none; border-radius:8px;"
            f" padding:{px(18)}px {px(30)}px; font-size:{px(24)}px; font-weight:700; }}"
            f"QPushButton:disabled {{ background: rgba(28,35,38,0.35); color: rgba(255,255,255,0.8); }}")
        self.btn_reread.setStyleSheet(
            f"QPushButton {{ background:{C['panel']}; color:{C['ink']}; border:3px solid {C['ink-2']};"
            f" border-radius:8px; padding:{px(18)}px {px(30)}px; font-size:{px(24)}px; font-weight:700; }}"
            f" QPushButton:hover {{ border-color:{C['ink']}; }}"
            f"QPushButton:disabled {{ color: rgba(28,35,38,0.35); border-color: rgba(86,97,106,0.35); }}")
        self.btn_3d.setStyleSheet(self.btn_reread.styleSheet())

    def update_3d(self):
        """P3D-01：畫面上有這一片的結果時可按；等待、讀取中、偵測設備中停用。"""
        on = self.has_result() and self.state not in self.BUSY_STATES
        self.btn_3d.setEnabled(on)
        self.btn_3d.setToolTip("以立體圖檢視這一片的表面高低" if on else "量測完成後可檢視這一片的 3D 圖")

    def _rotate(self):
        """偵測圖示每 1.6 秒旋轉一圈（第 7 節）。"""
        self._spin_angle = (self._spin_angle + 360 * 40 / 1600) % 360
        base = icons.pixmap(self._icon_name, self._icon_color, self._px(110))
        pm = base.copy()
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        size = base.width() / base.devicePixelRatio()
        p.translate(size / 2, size / 2)
        p.rotate(self._spin_angle)
        p.translate(-size / 2, -size / 2)
        p.drawPixmap(0, 0, base)
        p.end()
        self.icon.setPixmap(pm)


MEDIA_ROOT = Path("/media")  # 系統（udisks）掛載可移除裝置的根目錄（EXP-06）


def detect_data_dir() -> Path:
    """取出測試數據的預設資料夾（EXP-06）：系統（udisks）會把插入的隨身碟掛載於 /media/<使用者> 下。
    該處真的有掛載就用它（存檔即存進隨身碟，且桌面「退出」鍵可正常安全退出）；沒有就用家目錄。"""
    try:
        media = MEDIA_ROOT / getpass.getuser()
        if media.is_dir():
            for sub in sorted(media.iterdir()):
                try:
                    if os.path.ismount(sub):
                        return sub
                except OSError:  # 某個掛載點正被拔除、無法存取 → 跳過
                    continue
    except OSError:
        pass
    return Path.home()


class ExportDialog(QDialog):
    """取出測試數據（5.8、EXP-01～EXP-04、EXP-06）：選日期、檔名可改、可換資料夾；存好後顯示完整路徑。"""

    BAD_CHARS = set('/\\:*?"<>|')  # 隨身碟（FAT／exFAT）不允許的字元

    def __init__(self, sink, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.sink = sink
        self.main = parent  # 顯示時會被移到遮罩層下，parent() 不再是主畫面
        # EXP-06：預設依隨身碟狀態決定（插入→家目錄下的「檢測數據」掛載點；未插入→家目錄），不沿用上次位置
        self.folder = detect_data_dir()
        self.saved_path: Path | None = None
        self._confirm: Path | None = None  # 同名檔案已存在：再按一次才覆蓋
        self.setObjectName("export")
        self.setStyleSheet(f"#export {{ background:{C['panel']}; border:1px solid {C['line']}; border-radius:8px; }}")
        self.setFixedWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(10)
        lay.addWidget(_obj(QLabel("取出測試數據"), "h1"))
        lay.addWidget(_obj(QLabel("日期"), "label"))
        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("yyyy-MM-dd")
        self.date.setDate(datetime.now().date())
        self.date.setFont(num_font(20))
        self.date.dateChanged.connect(self._date_changed)
        lay.addWidget(self.date)
        lay.addWidget(_obj(QLabel("檔名"), "label"))
        name_row = QHBoxLayout()
        self.name = QLineEdit()
        self.name.textChanged.connect(self._update)
        name_row.addWidget(self.name, 1)
        name_row.addWidget(QLabel(".xlsx"))
        lay.addLayout(name_row)
        lay.addWidget(_obj(QLabel("存放資料夾"), "label"))
        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(str(self.folder))  # 可直接輸入或貼上路徑
        self.folder_edit.textEdited.connect(self._folder_typed)
        folder_row.addWidget(self.folder_edit, 1)
        change = QPushButton("變更資料夾")
        change.clicked.connect(self._choose_folder)
        folder_row.addWidget(change)
        lay.addLayout(folder_row)
        self.info = QLabel()
        self.info.setTextFormat(Qt.RichText)
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.info.setStyleSheet(f"background:{C['panel-2']};border-radius:4px;padding:10px 12px;font-size:16px;")
        lay.addWidget(self.info)
        row = QHBoxLayout()
        self.open_folder = QPushButton("開啟資料夾")
        self.open_folder.clicked.connect(self._open_folder)
        self.open_folder.hide()
        row.addWidget(self.open_folder)
        row.addStretch()
        close = QPushButton("關閉")
        close.clicked.connect(self.reject)
        self.save = QPushButton("儲存")
        self.save.setProperty("kind", "primary")
        self.save.clicked.connect(self._save)
        row.addWidget(close)
        row.addWidget(self.save)
        lay.addLayout(row)
        self._date_changed()

    def _date_changed(self):
        self.name.setText(f"平整檢查_{self.date.date().toPython():%Y-%m-%d}")  # EXP-02 預設檔名
        self._update()

    def _folder_typed(self, text: str):
        self.folder = Path(text.strip()).expanduser() if text.strip() else Path.home()
        self._update()

    def _target(self) -> tuple[Path | None, str | None]:
        if not self.folder.is_dir():
            return None, f"資料夾不存在：{self.folder}"
        name = self.name.text().strip()
        if name.lower().endswith(".xlsx"):
            name = name[:-5].rstrip()
        if not name:
            return None, "請輸入檔名"
        bad = sorted(set(name) & self.BAD_CHARS)
        if bad or name.startswith("."):
            return None, "檔名不可包含 " + " ".join(bad or ["開頭的 ."])
        return self.folder / f"{name}.xlsx", None

    def _update(self):
        self._confirm = None
        self.save.setText("儲存")
        day = self.date.date().toPython()
        try:
            n = self.sink.count(day)
        except Exception as exc:  # 資料庫無法讀取
            log.warning("取出測試數據：無法查詢 %s 的筆數：%s", day, exc)
            self.info.setText(f"無法讀取資料庫，請稍後再試。<br>{html.escape(str(exc))}")
            self.save.setEnabled(False)
            return
        path, why = self._target()
        if not n:
            self.info.setText("該日沒有紀錄，不會產生檔案。")
        elif why:
            self.info.setText(f"<span style='color:{C['ng']}'>{why}</span>")
        else:
            self.info.setText(f"該日共 <b>{n}</b> 筆紀錄<br>將儲存為：{html.escape(str(path))}")
        self.save.setEnabled(bool(n) and why is None)

    def _choose_folder(self):
        folder = pick_path(self, "選擇存放資料夾", str(self.folder if self.folder.is_dir() else Path.home()), mode="dir")
        if not folder:
            log.info("取出測試數據：取消變更資料夾（仍為 %s）", self.folder)
            return
        self.folder = Path(folder)
        self.folder_edit.setText(str(self.folder))
        log.info("取出測試數據：存放資料夾改為 %s", self.folder)
        self._update()

    def _open_folder(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder)))

    def _save(self):
        day = self.date.date().toPython()
        path, why = self._target()
        if why:
            return
        if path.exists() and self._confirm != path:  # 同名檔案：提示後再按一次才覆蓋
            self._confirm = path
            self.info.setText(f"<b>{html.escape(path.name)}</b> 已存在，再按一次「覆蓋儲存」會取代原檔案。")
            self.save.setText("覆蓋儲存")
            return
        try:
            n = self.sink.export(day, path)
        except Exception as exc:  # EXP-04：顯示原因，不中斷量測
            log.error("取出測試數據失敗：%s", exc)
            self.info.setText(f"<b>無法產生檔案</b><br>{html.escape(str(exc))}")
            return
        self._confirm = None
        self.save.setText("儲存")
        self.saved_path = path
        self.info.setText(f"<b>已儲存 {n} 筆</b><br>{html.escape(str(path))}")
        self.open_folder.show()
        if self.main is not None:
            self.main.toast.show_text(f"已儲存 {n} 筆：{path}")


def _obj(w, name):
    w.setObjectName(name)
    return w


# ====================================================================== 主畫面

class MainWindow(QMainWindow):
    def __init__(self, backend, station_factory, sink=None, *, countdown: float | None = None,
                 redetect: int | None = None):
        super().__init__()
        self.backend = backend
        self.station_factory = station_factory      # definition → Station（偵測、讀取）
        self.sink = sink or MemorySink()
        self.countdown_s = countdown if countdown is not None else backend.cfg.countdown_seconds
        self.redetect_s = redetect or backend.cfg.redetect_seconds
        self.setWindowTitle("表面平整檢查系統")
        self.serial: str | None = None
        self.rereads = 0
        self.result: InspectionResult | None = None
        self.detect_count = 0
        self.busy = False                           # 倒數、讀取、偵測中
        self.flags = {"sim": backend.simulate, "bootp": None, "db": None, "dev": None, "maint": None, "ip": None,
                      "sync": None}
        self.seen_ips: dict[str, str] = {}  # MAC → 實際使用 IP（ARP 位址偵測封包，DSC-19）
        self._relay = _Relay()
        self._relay.detected.connect(self._on_detected)
        self._relay.read_done.connect(self._on_read)
        self._relay.failed.connect(self._on_worker_failed)
        self._relay.sink_event.connect(self._on_sink_event)
        if hasattr(self.sink, "listener"):
            self.sink.listener = self._relay.sink_event.emit
            if self.sink.pending():
                self.set_flag("sync", f"待同步 {self.sink.pending()} 筆（寫入資料庫中）")

        page = QWidget()
        page.setObjectName("page")
        self.setCentralWidget(page)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(16, 16, 16, 16)
        body = QWidget()
        outer.addWidget(body, 0, Qt.AlignHCenter)
        page.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.body_lay = QVBoxLayout(body)
        self.body_lay.setContentsMargins(0, 0, 0, 0)
        self.body_lay.setSpacing(14)
        self._top = self._topbar()
        self._serial = self._serialbar()
        self.body_lay.addWidget(self._top)
        self.body_lay.addWidget(self._serial)
        self.banner = Banner(self.reread, self.next_piece, self.open_3d)
        self.banner.has_result = lambda: self.result is not None
        self.body_lay.addWidget(self.banner)
        self.rows_area = QScrollArea()
        self.rows_area.setWidgetResizable(True)
        self.rows_area.setFrameShape(QFrame.NoFrame)
        self.rows_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows_area.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        self.body_lay.addWidget(self.rows_area, 1)
        self.rows_area.installEventFilter(self)  # 排區大小改變（例如編號列變高）時重新縮放（UI-11）
        outer.setStretch(0, 1)
        body.setMinimumWidth(0)

        self.backdrop = Backdrop(page)
        self.toast = Toast(page)
        self._clock = QTimer(self, interval=1000, timeout=self._tick)
        self._clock.start()
        self._tick()
        self._cd_timer = QTimer(self, interval=1000, timeout=self._countdown_tick)
        self._settle_timer = QTimer(self, singleShot=True, timeout=self._read_now)  # 不到 1 秒：不倒數
        self._retry_timer = QTimer(self, interval=1000, timeout=self._retry_tick)
        self._boot_timer = QTimer(self, singleShot=True, timeout=self.detect)
        self._retry_left = 0

        backend.bootp_state.connect(self._on_bootp)
        backend.devices_seen.connect(self._on_seen)
        backend.bootp_refusals.connect(self._on_bootp_refusals)
        backend.db_state.connect(lambda ok: self.set_flag("db", None if ok else "無法讀取資料庫，使用上次的設定"))
        if hasattr(backend, "active_part_changed"):   # PNO-02：生效料號切換 → 更新 badge 與版面
            backend.active_part_changed.connect(self._on_active_part_changed)
        r = backend.startup_result
        if r is not None and r.problem:
            self.set_flag("db", r.problem)
        self._update_part_badge()
        self.rebuild(backend.layout)

    # ------------------------------------------------------------------ 版面

    def resizeEvent(self, e):
        super().resizeEvent(e)
        body = self.body_lay.parentWidget()
        body.setFixedWidth(self.centralWidget().width() - 32)  # 使用整個螢幕寬度（UI-11）
        if self.backdrop.isVisible():
            self.backdrop.cover()
        self._fit_later()

    # 依螢幕自動縮放（UI-11，2026-11-23 PO：完整顯示優先）：縮到「所有排」都不捲動即可看到全部探頭；
    # 排多／螢幕小時字可小於 12px（_fpx 下限放寬）。僅連 SCALE_MIN 都放不下的極端情況才可能出現捲動。
    SCALE_MIN = 0.05
    BANNER_K_MIN = 0.45   # 橫幅（主要結果，大字「合格／不合格」）不隨探頭排縮到太小，維持可讀、不重疊

    def eventFilter(self, obj, e):
        if obj is self.rows_area and e.type() == QEvent.Resize and not getattr(self, "_fitting", False):
            self._fit_later()
        return super().eventFilter(obj, e)

    def _fit_later(self):
        if not getattr(self, "_fit_pending", False):
            self._fit_pending = True
            QTimer.singleShot(0, self.fit_to_screen)

    def _apply_scale(self, k: float):
        self.scale_k = k
        self.banner.set_scale(min(1.0, 0.4 + 0.6 * max(k, self.BANNER_K_MIN)))  # 橫幅是主要結果，有自己的下限、不隨排縮到重疊
        for r in self.rows:
            r.set_scale(k)
        # 字型與樣式表的變更以事件延後套用：先處理完各排自己的，再量排高
        for r in self.rows:
            for w in (*r.findChildren(QWidget), r):
                QApplication.sendPostedEvents(w, QEvent.Polish)
                QApplication.sendPostedEvents(w, QEvent.LayoutRequest)
        for r in self.rows:
            r.setFixedHeight(r.fixed_height)  # 排高固定為此比例所需，不被捲動區拉伸或壓縮
        holder = self.rows_area.widget()
        if holder is not None:  # 立即重新排版，避免沿用上一個比例的高度
            holder.layout().invalidate()
            holder.layout().activate()
        self.body_lay.invalidate()
        self.body_lay.activate()

    def fit_to_screen(self):
        """選擇最大的縮放比例，使全部的排與橫幅都在畫面內、不需捲動（UI-11 完整顯示優先）。"""
        self._fit_pending = False
        self._fitting = True
        try:
            self._fit()
        finally:
            self._fitting = False

    def _fit(self):
        avail_w = self.body_lay.parentWidget().width()
        if self.centralWidget().height() <= 32 or not self.rows:
            self._apply_scale(1.0)
            return

        def fits(k, count):
            self._apply_scale(k)  # 套用後版面已重新計算：以排區實際高度比較
            rows = self.rows[:count]
            h = sum(r.maximumHeight() for r in rows) + 12 * (len(rows) - 1)  # 排高已固定（_apply_scale）
            # 方格寬度不依內容（PositionRow）：以排實際的內部寬度（扣除捲軸、框線）檢查 5 格放得下
            wide = all(r.min_width <= min(r.contentsRect().width(), avail_w) for r in self.rows)
            return h <= self.rows_area.height() and wide

        n = len(self.rows)                        # 完整顯示：縮到全部 n 排都放得下（UI-11）
        if fits(1.0, n):
            return
        if fits(self.SCALE_MIN, n):
            lo, hi = self.SCALE_MIN, 1.0          # 二分搜尋能容納全部排的最大比例
            while hi - lo > 0.01:
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if fits(mid, n) else (lo, mid)
            self._apply_scale(int(lo * 1000) / 1000)  # 無條件捨去：四捨五入可能超過可容納的比例
            return
        self._apply_scale(self.SCALE_MIN)         # 極端：連最小比例都放不下 → 用最小比例（僅此情況可能捲動）

    def _topbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("panel")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(12)
        title = QLabel("表面平整檢查")
        title.setFont(text_font(20, 700))
        lay.addWidget(title)
        self.part_badge = QLabel()            # 生效料號（PNO-02）：產線判定依據
        self.part_badge.setFont(text_font(15, 700))
        lay.addWidget(self.part_badge)
        lay.addStretch()
        self.flag_box = QHBoxLayout()
        self.flag_box.setSpacing(8)
        lay.addLayout(self.flag_box)
        self.sum_dot = Dot()
        self.sum_text = QLabel()
        self.sum_text.setFont(text_font(15))
        self.sum_text.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Preferred)  # 不被系統狀態提示擠壓
        lay.addWidget(self.sum_dot)
        lay.addWidget(self.sum_text)
        self.btn_detect = self._tool("偵測設備", "detect", self.detect)
        self.btn_export = self._tool("取出測試數據", "excel", self.open_export)
        self.btn_plate = self._tool(plate3d_config.load().text(), "cube", self.open_plate_size)  # P3D-10
        self.btn_plate.setToolTip("設定板子尺寸（長、寬、高 mm），只影響 3D 繪圖")
        lay.addWidget(self.btn_detect)
        lay.addWidget(self.btn_export)
        lay.addWidget(self.btn_plate)
        self.btn_settings = QPushButton()
        self.btn_settings.setProperty("kind", "icon")
        self.btn_settings.setIcon(icons.icon("edit", C["ink"], 22))
        self.btn_settings.setIconSize(icons.pixmap("edit", C["ink"], 22).size() / 2)
        self.btn_settings.setToolTip("設備設定")
        self.btn_settings.setCursor(Qt.PointingHandCursor)
        self.btn_settings.setFixedSize(46, 46)
        self.btn_settings.clicked.connect(self.open_settings)
        lay.addWidget(self.btn_settings)
        return bar

    def _update_part_badge(self):
        """PNO-02：主畫面頂端顯示目前判定依據（生效料號或手動設定）。"""
        active = getattr(self.backend, "active_part", "") or ""
        if active:
            self.part_badge.setText(f"料號：{active}")
            self.part_badge.setStyleSheet(
                f"QLabel {{ background:{C['go-soft']}; color:{C['go']}; border:1.5px solid {C['go']};"
                f" border-radius:6px; padding:4px 12px; }}")
        else:
            self.part_badge.setText("手動設定")
            self.part_badge.setStyleSheet(
                f"QLabel {{ background:{C['panel-2']}; color:{C['ink-2']}; border:1px solid {C['line']};"
                f" border-radius:6px; padding:4px 12px; }}")

    def _on_active_part_changed(self):
        """生效料號切換後：更新 badge，並依新的（已套 overlay 的）版面重建主畫面。"""
        self._update_part_badge()
        self.rebuild(self.backend.layout)

    def _tool(self, text, icon, slot):
        b = QPushButton(text)
        b.setProperty("kind", "tool")
        b.setIcon(icons.icon(icon, C["ink"], 20))
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(slot)
        return b

    def _serialbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("panel")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(18, 12, 18, 12)
        col = QVBoxLayout()
        col.setSpacing(2)
        lb = QLabel("編號（按下一片自動產生）")
        lb.setFont(text_font(14))
        lb.setStyleSheet(f"color:{C['ink-2']}")
        col.addWidget(lb)
        line = QHBoxLayout()
        line.setSpacing(6)
        self.serial_label = QLabel("—")
        self.serial_label.setFont(num_font(32, 700))
        self.reread_label = QLabel()
        self.reread_label.setFont(text_font(15))
        self.reread_label.setStyleSheet(f"color:{C['ink-2']}")
        line.addWidget(self.serial_label)
        line.addWidget(self.reread_label, 0, Qt.AlignBottom)
        line.addStretch()
        col.addLayout(line)
        lay.addLayout(col, 1)
        self.clock = QLabel()
        self.clock.setFont(num_font(20))
        self.clock.setStyleSheet(f"color:{C['ink-2']}")
        lay.addWidget(self.clock, 0, Qt.AlignRight | Qt.AlignVCenter)
        return bar

    def _tick(self):
        n = datetime.now()
        self.clock.setText(f"{n.year}/{n.month}/{n.day} {n:%H:%M:%S}")

    def set_flag(self, name: str, text: str | None):
        """系統狀態提示（5.1）：BOOTP 服務停止、無法讀取資料庫、模擬模式。"""
        self.flags[name] = text
        while self.flag_box.count():
            w = self.flag_box.takeAt(0).widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if self.flags.get("sim"):
            lb = QLabel("模擬模式")
            lb.setStyleSheet(f"background:{C['ink']};color:{C['panel']};font-size:17px;font-weight:700;"
                             f"padding:5px 10px;border-radius:4px;letter-spacing:0.15em;")
            self.flag_box.addWidget(lb)
        for key, fg, bg in (("bootp", C["ng"], C["ng-soft"]), ("db", C["warn"], C["warn-soft"]),
                            ("nip", C["ng"], C["ng-soft"]), ("dev", C["ng"], C["ng-soft"]),
                            ("nipm", C["ink-2"], C["panel-2"]), ("maint", C["ink-2"], C["panel-2"]),
                            ("ip", "white", C["warn"]), ("sync", C["warn"], C["warn-soft"]),
                            ("extra", C["warn"], C["warn-soft"])):
            text = self.flags.get(key)
            if text:
                lb = QLabel(f'<span style="color:{fg}">●</span> {html.escape(text)}')
                lb.setStyleSheet(f"background:{bg};color:{fg};font-size:15px;font-weight:700;padding:5px 10px;"
                                 f"border-radius:4px;")
                lb.setMaximumWidth(900 if key in ("ip", "nip", "nipm") else 520)
                lb.setWordWrap(key in ("ip", "nip", "nipm"))
                lb.setToolTip(text)
                self.flag_box.addWidget(lb)

    def _on_seen(self, events):
        """探索事件：更新設備實際使用的 IP（DSC-19），檢查與設定是否不同（DSC-20）。"""
        changed = False
        for e in events:
            if e.ip and self.seen_ips.get(e.mac) != e.ip:
                self.seen_ips[e.mac] = e.ip
                changed = True
        if changed:
            self._check_ips()

    def _check_ips(self):
        """DSC-20：使用中／維修中 DL-EN1 實際使用的 IP 與設定不同時，該台每個探頭方塊加「IP 不符」標示（POS-05），
        頂端提示按住 DL-EN1 的 RST 鍵 3 秒重設，使其重新以 BOOTP 取得設定的 IP。"""
        notes = []
        net = self.backend.equip_net()
        for d in self.layout.get("dl_en1", []):
            try:
                mac = lan.normalize_mac(d.get("mac", ""))
            except ValueError:
                mac = ""
            seen, want = self.seen_ips.get(mac), d.get("ipv4")
            # DSC-23：BOOTP 被拒期間暫停 IP 不符（設備手上沒有 IP，seen_ip 是舊值；不再叫人按 RST）
            bad = lan.ip_mismatch(seen, want) and self._refusal(d) is None
            self.ip_bad[d["key"]] = seen if bad else None
            text = ("IP 不符・維修中" if d.get("maint") else "IP 不符") if bad else ""
            for t in self.dev_tiles.get(d["key"], []):
                t.set_ip(text)
            if bad:
                why = lan.seen_ip_problem(seen, net)
                notes.append(f"{positions.device_label(d.get('key'), d.get('name'))} 實際 IP {seen}"
                             + (f"（{why}）" if why else "") + f"，設定為 {want}")
        self.set_flag("ip", ("IP 不符：" + "；".join(notes) + "。請按住該台 DL-EN1 上的 RST 鍵 3 秒重設，"
                             "使其重新取得設定的 IP") if notes else None)
        if notes:
            log.warning("DL-EN1 IP 不符：%s", "；".join(notes))

    def _refusal(self, d: dict):
        """DSC-23：這台的 BOOTP 拒絕狀態（沒有被拒時為 None）。"""
        watch = getattr(self.backend, "bootp_watch", None)
        return watch.refusal(d.get("mac", "")) if watch is not None else None

    def _refusal_text(self, d: dict) -> str:
        return f"{self._dev_name(d)} 拿不到 IP：{self.backend.bootp_watch.message(d.get('mac', ''))}"

    def _on_bootp_refusals(self):
        """DSC-23：拒絕狀態變更：更新頂端提示、維修中方塊與 IP 不符；使用中方塊在下一次偵測或量測時更新。"""
        live, maint = [], []
        for d in self.layout.get("dl_en1", []):
            refused = self._refusal(d) is not None
            if d.get("maint"):
                for t in self.dev_tiles.get(d["key"], []):
                    t.set_maint("拿不到 IP・維修中" if refused else "")
            if refused:
                (maint if d.get("maint") else live).append(self._refusal_text(d))
        self.set_flag("nip", "；".join(live) if live else None)
        self.set_flag("nipm", "；".join(f"{m}（維修中）" for m in maint) if maint else None)
        self._check_ips()

    def _on_bootp(self, running: bool, reason: str):
        self.set_flag("bootp", None if running or not reason else "BOOTP 服務停止，自動重新啟動中")

    def rebuild(self, layout: dict):
        """依主畫面版面建立位置排與探頭方塊（POS-04、POS-05）；套用設定後不需重啟程式。

        layout 為定義檔格式，含使用中與維修中（"maint": True）與排名稱、點名稱；只有使用中連線、偵測、量測（DSC-15）。
        探頭依設定的第幾排、第幾點放在第 1～5 排的第 1～5 格；位置未定的放在最下方「未設定位置」區。
        """
        self.layout = layout
        self.names = positions.Names.from_definition(layout)
        self.devices = [d for d in layout.get("dl_en1", []) if not d.get("maint")]
        self.definition = {"version": 1, "dl_en1": self.devices}
        old = getattr(self, "station", None)
        if old is not None and hasattr(old, "close"):
            old.close()  # 關閉舊設定的 DL-EN1 連線（DEV-09）
        self.station = self.station_factory(self.definition)
        holder = QWidget()
        holder.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        std = self.backend.standards()
        self.tiles: dict[tuple[str, int], ProbeTile] = {}      # (key, 探頭 id) → 方塊（使用中）
        self.dev_tiles: dict[str, list[ProbeTile]] = {}        # key → 該台所有方塊（含維修中）
        self.ip_bad: dict[str, str | None] = {}
        self.point_pos: dict[tuple[str, int], tuple[int, int] | None] = {}
        placed: dict[tuple[int, int], ProbeTile] = {}
        unplaced: list[ProbeTile] = []
        devs = sorted(layout.get("dl_en1", []), key=lambda d: (lan.row_no(d.get("key")) or 99, d.get("key") or ""))
        for d in devs:
            maint = bool(d.get("maint"))
            for p in sorted(d.get("probes") or [], key=lambda p: p["id"]):
                where = positions.pos(p)
                t = ProbeTile(p["description"], None if maint else (std.get(d["key"]) or {}).get(p["id"]),
                              positions.device_label(d.get("key"), d.get("name")))
                if maint:
                    t.set_maint()
                else:
                    self.tiles[(d["key"], p["id"])] = t
                    self.point_pos[(d["key"], p["id"])] = where
                self.dev_tiles.setdefault(d["key"], []).append(t)
                if where and self.names.in_grid(where) and where not in placed:
                    placed[where] = t
                else:
                    unplaced.append(t)
        # POS-12：只畫有探頭的排與點；欄為任一排有探頭的點，依點的順序
        self.cols = sorted({k for _, k in placed})
        self.rows: list[PositionRow] = []
        for r in sorted({r for r, _ in placed}):
            self.rows.append(PositionRow(self.names.row(r), f"第 {r} 排", [placed.get((r, k)) for k in self.cols]))
        per_line = len(self.cols) or positions.SIZE  # 「未設定位置」區每列的個數等於欄數
        for i in range(0, len(unplaced), per_line):
            first = i == 0
            self.rows.append(PositionRow("未設定位置" if first else "", "請在設備設定\n設定探頭位置" if first else "",
                                         unplaced[i:i + per_line], cols=per_line, unassigned=True))
        for row in self.rows:
            lay.addWidget(row)
        # 顯示名稱（PROPOSAL §5.2）：橫幅、匯出、3D 用；同名時加「（第 N 台 探頭 id）」
        items = []
        for d in self.devices:
            for p in sorted(d["probes"], key=lambda p: p["id"]):
                items.append((positions.display_name(self.names, positions.pos(p), d["key"], d.get("name"),
                                                     p["description"]), d["key"], p["id"]))
        self.point_names = dict(zip(((k, pid) for _, k, pid in items), positions.disambiguate(items)))
        maint = [positions.device_label(d.get("key"), d.get("name")) for d in devs if d.get("maint")]
        self.set_flag("maint", (f"{self._brief(maint)} 維修中" if maint else None))
        self.set_flag("dev", None)
        if not self.devices:
            hint = QLabel("尚未設定「DL-EN1 使用中」的設備，請至「設備設定」設定。")
            hint.setFont(text_font(24, 700))
            hint.setAlignment(Qt.AlignCenter)
            hint.setStyleSheet(f"color:{C['ng']}")
            lay.addWidget(hint)
        lay.addStretch()
        self.rows_area.setWidget(holder)
        self.seen_ips.update({d.mac: d.seen_ip for d in self.backend.cached_devices() if d.seen_ip})
        self._on_bootp_refusals()  # 含 _check_ips
        self._apply_scale(getattr(self, "scale_k", 1.0))
        self._fit_later()

    @staticmethod
    def _brief(items: list[str], n: int = 2) -> str:
        """頂端提示最多列 n 台，其餘以「等 N 台」表示（PROPOSAL §5.5）。"""
        return "、".join(items[:n]) + (f" 等 {len(items)} 台" if len(items) > n else "")

    def _dev_name(self, d: dict) -> str:
        return positions.device_label(d.get("key"), d.get("name"))

    def _point_name(self, key: str, pid: int, d: dict | None = None) -> str:
        if (key, pid) in self.point_names:
            return self.point_names[(key, pid)]
        return positions.device_call(key, (d or {}).get("name"), self._desc(d or {"probes": []}, pid))

    @property
    def live_tiles(self) -> list[ProbeTile]:
        return list(self.tiles.values())

    @property
    def n_probes(self) -> int:
        return sum(len(d["probes"]) for d in self.devices)

    # ------------------------------------------------------------------ 共用

    def _lock(self, busy: bool):
        """倒數、讀取、偵測中：工具按鍵與設備設定停用（5.1 停用規則、MEA-03）。"""
        self.busy = busy
        for b in (self.btn_detect, self.btn_export, self.btn_plate, self.btn_settings):
            b.setEnabled(not busy)

    def _summary(self, mode: str, n_err: int = 0):
        if mode == "detecting":
            self.sum_dot.set_color("ink-2", blink=True)
            self.sum_text.setText(f"偵測設備中（第 {self.detect_count} 次）")
            self.sum_text.setStyleSheet(f"color:{C['ink-2']}")
        elif mode == "ok":
            self.sum_dot.set_color("go")
            self.sum_text.setText(f"{len(self.devices)} 台 DL-EN1、{self.n_probes} 個探頭正常")
            self.sum_text.setStyleSheet(f"color:{C['ink-2']}")
        else:
            self.sum_dot.set_color("ng")
            self.sum_text.setText(f"{n_err} 個量測點異常")
            self.sum_text.setStyleSheet(f"color:{C['ng']};font-weight:700")

    def _meta(self):
        self.serial_label.setText(self.serial or "—")
        self.reread_label.setText(f"重讀 {self.rereads} 次" if self.rereads else "")

    def _clear_tiles(self, dev_color="stale", dev_text="", blink=False):
        for t in self.live_tiles:
            t.down = False
            t.set_blank(dev_color, dev_text, blink)

    def _run(self, fn, signal):
        def work():
            try:
                signal.emit(fn())
            except Exception as exc:  # 背景工作失敗不可讓畫面卡住
                log.exception("背景工作失敗")
                self._relay.failed.emit(str(exc))
        threading.Thread(target=work, daemon=True, name="station").start()

    def _on_worker_failed(self, message: str):
        self._lock(False)
        self.show_device_error([f"設備通訊失敗：{message}"], [])

    # ------------------------------------------------------------------ 偵測（DEV-01～DEV-08）

    def detect(self):
        if self.busy:
            return
        self._retry_timer.stop()
        self._lock(True)
        self.detect_count += 1
        self._clear_tiles("ink-2", "偵測中…", blink=True)
        self._summary("detecting")
        self.banner.set("detecting", icon="detect", word="偵測設備中", word_px=84, spin=True,
                        say=f"第 <b>{self.detect_count}</b> 次偵測<br>正在檢查 {len(self.devices)} 台 DL-EN1 與 "
                            f"{self.n_probes} 個探頭…<br>全部正常後即可開始工作。")
        if not self.devices:
            QTimer.singleShot(0, lambda: self._on_detected([]))
            return
        self._run(self.station.detect, self._relay.detected)

    def _on_detected(self, statuses):
        self._lock(False)
        if not self.devices:
            self.show_device_error(["尚未設定「DL-EN1 使用中」的設備"], [])
            return
        by_key = {s.key: s for s in statuses}
        if any(s.booting for s in statuses):
            self.banner.set("booting", icon="detect", word="設備啟動中", word_px=84, spin=True,
                            say="DL-EN1 啟動中，自動重試")
            self._boot_timer.start(1000)
            return
        errs, n_err = [], 0
        down_devs = []
        std = self.backend.standards()
        # PDT-07：實際放大器比設定多只提示、不擋量測
        extra = [f"{self._dev_name(d)} {by_key[d['key']].notice}" for d in self.devices
                 if by_key.get(d["key"]) is not None and by_key[d["key"]].notice]
        self.set_flag("extra", "；".join(extra) if extra else None)
        for d in self.devices:
            tiles = {pid: self.tiles[(d["key"], pid)] for pid in sorted(p["id"] for p in d["probes"])}
            dev = self._dev_name(d)
            s = by_key.get(d["key"], measure.DeviceStatus(d["key"], reachable=False))
            if self._refusal(d) is not None:
                # DSC-23：BOOTP 拒絕配發：取代「偵測不到」；連得上也一樣（可能連到佔用者），以設備異常計
                if s.reachable:
                    self.backend.bootp_watch.connected(d.get("mac", ""))
                errs.append(self._refusal_text(d))
                for t in tiles.values():
                    t.down = True
                    t.set_result(ERR, device_text="拿不到 IP", device_error=True)
                    n_err += 1
                continue
            if not s.reachable:  # POS-05：該台每個方塊（不論分佈在哪幾排）
                errs.append(f"{dev} DL-EN1 偵測不到")
                down_devs.append(f"{dev} 偵測不到")
                for t in tiles.values():
                    t.down = True
                    t.set_result(ERR, device_text="DL-EN1 偵測不到", device_error=True)
                    n_err += 1
                continue
            if s.error:  # 整台設備異常：連得上，但不能量測（本機錯誤）
                errs.append(f"{dev} {s.error}")
                down_devs.append(f"{dev} {s.error}")
                for t in tiles.values():
                    t.down = False
                    t.set_result(ERR, note=s.error, device_text="設備異常", device_error=True)
                    n_err += 1
                continue
            missing = uncal = 0
            for pid, t in tiles.items():
                t.down = False
                if pid in s.probe_errors:
                    t.set_result(ERR, note=s.probe_errors[pid], device_text="探頭無回應", device_error=True)
                    errs.append(f"{self._point_name(d['key'], pid, d)}探頭無回應（{s.probe_errors[pid]}）")
                    n_err += 1
                elif pid in s.uncalibrated:  # CAL-07：未校準不量測
                    t.set_result(ERR, note="請在設備設定校準", device_text="未校準", device_error=True)
                    uncal += 1
                    n_err += 1
                elif (std.get(d["key"]) or {}).get(pid) is None:
                    t.set_result(ERR, note="未設定允收標準", device_text="未設定允收標準", device_error=True)
                    missing += 1
                    n_err += 1
                else:
                    t.set_blank("go", "設備正常")
            if missing:
                errs.append(f"{dev} 有 {missing} 個探頭未設定允收標準")
            if uncal:
                errs.append(f"{dev} 有 {uncal} 個探頭未校準，請在設備設定以標準件校準")
        self.set_flag("dev", self._brief(down_devs) if down_devs else None)
        if errs:
            self._summary("error", n_err)
            self.show_device_error(errs, [])
            return
        self._summary("ok")
        if self.result is not None:
            # 量測後發生的設備異常已排除：保留畫面上的結果，可重讀或下一片
            self.banner.set("idle", word="待放置", say=f"設備已恢復正常（第 {self.detect_count} 次偵測）。<br>"
                            "按「重讀」重新量測此片，或放上新的一片後按「下一片」。", reread=True, next_=True)
            return
        self.banner.set("idle", word="待放置",
                        say=f"設備正常（第 {self.detect_count} 次偵測），可以開始工作。<br>"
                            "請將表面放到治具上，再按「下一片」。", next_=True)

    @staticmethod
    def _desc(dev, pid):
        return next((p["description"] for p in dev["probes"] if p["id"] == pid), str(pid))

    def show_device_error(self, errs, outs):
        """設備異常（5.3）：列出原因；每 10 秒自動重新偵測（DEV-05、DEV-06）。"""
        def brief(items, n=2):
            """橫幅高度固定（UI-11）：最多列出 n 項，其餘以「等 N 項」表示；各排的異常仍標示在排與探頭上。"""
            text = "、".join(map(html.escape, items[:n]))
            return text + (f" 等 {len(items)} 項" if len(items) > n else "")
        more = f"<br>另有：<b>{brief(outs, 1)}</b>" if outs else ""
        self._err_text = (f"<b>{brief(errs)}</b>{more}<br>請通知工程人員；排除後自動恢復。")
        self._retry_left = self.redetect_s
        self._render_error()
        self._retry_timer.start()

    def _render_error(self):
        self.banner.set("error", icon="err", word="設備異常", sub="FAIL", word_px=84,
                        say=f"{self._err_text}<br><span style='font-size:{self.banner._px(25)}px;color:{C['ink-2']}'>"
                            f"已偵測 <b>{self.detect_count}</b> 次，<b>{self._retry_left}</b> 秒後自動重新偵測</span>")
        self._fade_ok(True)

    def _retry_tick(self):
        if self.busy:
            return
        self._retry_left -= 1
        if self._retry_left <= 0:
            self._retry_timer.stop()
            self.detect()
        else:
            self._render_error()

    # ------------------------------------------------------------------ 量測（MEA-01～MEA-06）

    def next_piece(self):
        """MEA-01：先寫入畫面上的結果，再產生新編號、清空畫面並開始量測。"""
        if self.busy:
            return
        self.flush_result()
        self.serial = make_serial()
        self.rereads = 0
        self._start_measure()

    def reread(self):
        """MEA-05：編號不變，重讀次數加 1。"""
        if self.busy or not self.serial:
            return
        self.rereads += 1
        self._start_measure()

    def flush_result(self) -> str | None:
        """寫入畫面上尚未寫入的結果（MEA-01、MEA-02、UPL-02、DAT-05）；回傳寫入的編號。"""
        r = self.result
        if r is None or r.written:
            return None
        r.rereads = self.rereads
        self.sink.write(r)
        r.written = True
        self.result = None
        if self.sink.real:
            pass  # 寫入資料庫在背景進行，完成時提示（_on_sink_event）
        else:
            self.toast.show_text(f"示範模式：編號 {r.serial} 未寫入資料庫")
        return r.serial

    def _on_sink_event(self, event):
        """DAT-04：寫入成功提示；資料庫無法寫入時頂端顯示待同步筆數，補寫完成後消失。"""
        kind, what, pending = event
        if kind == "written":
            self.toast.show_text(f"編號 {what} 已寫入資料庫")
            self.set_flag("sync", f"待同步 {pending} 筆（寫入資料庫中）" if pending else None)
        else:
            self.set_flag("sync", f"資料庫無法寫入，待同步 {pending} 筆（自動重試）")

    def pending_serial(self) -> str | None:
        return self.result.serial if self.result and not self.result.written else None

    def _start_measure(self):
        self._retry_timer.stop()
        self._lock(True)
        self._meta()
        self._clear_tiles("go", "設備正常")
        self._fade_ok(False)
        self.result = None
        if self.countdown_s < 1:  # MEA-03：等待不到 1 秒，不顯示倒數數字
            self.banner.set("reading", word="讀取中", say=f"請勿移動表面<br>正在讀取 {self.n_probes} 個探頭…")
            self._settle_timer.start(round(self.countdown_s * 1000))
            return
        self._cd_left = round(self.countdown_s)
        self._show_countdown()
        self._cd_timer.start()

    def _show_countdown(self):
        self.banner.set("countdown", word=str(self._cd_left), countdown=True,
                        say=f"請勿移動表面<br>{self._cd_left} 秒後自動讀取探頭數值")

    def _countdown_tick(self):
        self._cd_left -= 1
        if self._cd_left > 0:
            self._show_countdown()
            return
        self._cd_timer.stop()
        self.banner.set("reading", word="讀取中", say=f"正在讀取 {self.n_probes} 個探頭…")
        self._read_now()

    def _read_now(self):
        self._measured_at = datetime.now()
        self._run(self.station.read, self._relay.read_done)

    def _on_read(self, readings):
        self._lock(False)
        self.show_result(readings, self._measured_at)

    def show_result(self, readings, measured_at=None):
        """判定並顯示（JDG-01～JDG-04、UI-03～UI-07）。"""
        by = {(r.key, r.probe_id): r for r in readings}
        std = self.backend.standards()
        points, outs, errs, n_err = [], [], [], 0
        mac = {d["key"]: d.get("mac", "") for d in self.devices}
        # JDG-07：先在整片所有有效量測點（有讀值、有允收標準、未被拒）中找最佳點，供逐點修正判定
        cand = []
        for d in self.devices:
            if self._refusal(d) is not None:
                continue
            sd = std.get(d["key"]) or {}
            for p in d["probes"]:
                r = by.get((d["key"], p["id"]))
                if r is not None and r.value is not None and not r.error and sd.get(p["id"]) is not None:
                    cand.append((r.value, d["key"], p["id"]))
        hi = max((v for v, _k, _p in cand), default=0.0)   # 本次所有有效讀值的最大值；Step3 補償值＝hi−讀值（JDG-07，最高點為 0）
        for d in self.devices:
            missing = 0
            probes = {p["id"]: p for p in d["probes"]}
            refused = self._refusal(d) is not None  # DSC-23：被拒期間不採用讀值，以設備異常計
            if refused:
                errs.append(self._refusal_text(d))
            for pid in sorted(probes):
                tile = self.tiles[(d["key"], pid)]
                tile.down = False
                r = by.get((d["key"], pid)) or measure.ProbeReading(d["key"], pid, None, "", "探頭無回應")
                if refused:
                    r = measure.ProbeReading(d["key"], pid, None, "", "拿不到 IP")
                s = (std.get(d["key"]) or {}).get(pid)
                desc = probes[pid]["description"]
                who = self._point_name(d["key"], pid, d)
                if refused:
                    state = ERR
                    tile.down = True
                    tile.set_result(ERR, device_text="拿不到 IP", device_error=True)
                    n_err += 1
                elif r.error == measure.UNCALIBRATED:  # CAL-07
                    state = ERR
                    tile.set_result(ERR, note="請在設備設定校準", device_text="未校準", device_error=True)
                    errs.append(f"{who}未校準")
                    n_err += 1
                elif r.error or r.value is None:
                    state = ERR
                    tile.set_result(ERR, note=r.error or "無有效數據", device_text="探頭無回應", device_error=True)
                    errs.append(f"{who}探頭無回應（{r.error or '無有效數據'}）")
                    n_err += 1
                elif s is None:
                    state = ERR
                    tile.set_result(ERR, note="未設定允收標準", device_text="未設定允收標準", device_error=True)
                    missing += 1
                    n_err += 1
                else:
                    step3 = hi - r.value  # JDG-07：Step3 補償值＝max(有效讀值) − 該點讀值（最高點為 0、其餘為正）
                    state = measure.judge(step3, s)  # 判定、大字、刻度、註記皆用 Step3（三者統一）；紀錄仍存原始讀值
                    note = (f"超出上限 {f3(step3 - s.upper)}" if state == HI else
                            f"低於下限 {f3(s.lower - step3)}" if state == LO else "")
                    tile.set_result(state, step3, note, scale_value=step3)
                    if state != OK:
                        outs.append(f"{who}{WORD[state]}")
                where = self.point_pos.get((d["key"], pid))
                points.append(PointResult(d["key"], pid, d["name"], desc, mac.get(d["key"], ""), state,
                                          r.value, s, r.raw, r.error or ("未設定允收標準" if s is None else None),
                                          r.offset, hi if state in (OK, HI, LO) else None,
                                          where[0] if where else None, where[1] if where else None,
                                          self.names.row(where[0]) if where else None))
            if missing:
                errs.append(f"{self._dev_name(d)} 有 {missing} 個探頭未設定允收標準")
        verdict = measure.overall(p.state for p in points)
        self.result = InspectionResult(self.serial or make_serial(), measured_at or datetime.now(),
                                       {"pass": "PASS", "fail": "FAIL", "error": "ERROR"}[verdict],
                                       self.rereads, points)
        self._fade_ok(verdict != "pass")
        if verdict == "error":
            self._summary("error", n_err)
            self.show_device_error(errs, outs)
        elif verdict == "fail":
            self._summary("ok")
            self.banner.set("fail", icon="fail", word="不合格", sub="FAIL", reread=True, next_=True,
                            say=f"<b>{'、'.join(map(html.escape, outs))}</b><br>懷疑沒放好可重新放置後按「重讀」；"
                                "<br>確認不良請放到不良品區，放上新的一片後按「下一片」。")
        else:
            self._summary("ok")
            self.banner.set("pass", icon="pass", word="合格", sub="PASS", reread=True, next_=True,
                            say=f"{self.n_probes} 個量測點都在標準範圍內。<br>送往下一站，放上新的一片後按「下一片」。")

    def _fade_ok(self, on: bool):
        """淡化規則（5.5）：不合格或設備異常時，合格方塊透明度 55%。"""
        for t in self.live_tiles:
            t.fade(on and t.state == OK)

    # ------------------------------------------------------------------ 對話框

    def _modal(self, dlg) -> int:
        """對話框嵌入遮罩、置於主畫面中央（UI-09），以模態方式執行。"""
        self.backdrop.host(dlg)
        try:
            return dlg.exec()
        finally:
            self.backdrop.release()

    def open_export(self):
        if not self.busy:
            self._modal(ExportDialog(self.sink, self))

    def plate_snapshot(self):
        """P3D-01、P3D-04、POS-07：以畫面上這一片的結果做成快照；位置為每個探頭的第幾排、第幾點（板子版面，POS-13），
        標籤為顯示名稱「排名稱 位置名稱」；位置未定的探頭列入 unplaced（按下即拒絕）。"""
        plate = plate3d_config.load()
        devices = self.layout.get("dl_en1", [])
        pos = plate3d_config.probe_positions(devices, plate, self.names)
        r = self.result
        pts = []
        for p in r.points:
            xy = pos.get((p.key, p.probe_id))
            if xy is None:
                continue
            value = None if p.state == ERR or p.value is None else p.value  # 設備異常、未校準等視為無數據
            # P3D-07 高度放大以上下限的較大絕對值為基準（JDG-06 上下限可不對稱）
            tol = max(abs(p.std.upper), abs(p.std.lower)) if p.std is not None else lan.DEFAULT_UPPER
            pts.append(plate3d.ProbeReading(f"{lan.row_no(p.key)}-{p.probe_id}", self._point_name(p.key, p.probe_id),
                                            xy[0], xy[1], value, tol, p.state))
        missing = tuple(self._point_name(k, pid) for k, pid in plate3d_config.unplaced(devices))
        return plate3d.Snapshot(r.serial, r.judgment, tuple(pts), missing), plate

    def open_3d(self):
        """P3D-01～P3D-03：有效點不足或同一直線時警告拒絕，否則開啟 3D 繪圖。"""
        if self.busy or self.result is None:
            return
        snap, plate = self.plate_snapshot()
        plate3d.open_plate3d(self, snap, plate)

    def open_plate_size(self):
        """P3D-10：板子尺寸（長、寬、高 mm），儲存後立即生效。"""
        if self.busy:
            return
        from ..plate3d.plate_dialog import PlateDialog
        dlg = PlateDialog(plate3d_config.load(), grid=self.names)
        if self._modal(dlg) and dlg.result_plate is not None:
            plate3d_config.save(dlg.result_plate)
            self.btn_plate.setText(dlg.result_plate.text())
            self.toast.show_text(f"已設定{dlg.result_plate.text()}")

    def open_settings(self):
        """設備設定（5.10）：只能在待放置或結果顯示時使用（UPL-02）。"""
        if self.busy:
            return
        from .settings_dialog import SettingsDialog
        station = self.station if hasattr(self.station, "sample") else None
        dlg = SettingsDialog(self.backend, self, pending_serial=self.pending_serial(),
                             before_save=self.flush_result,
                             calibrator=(lambda: self.station) if station is not None else None)  # CAL-02
        dlg.saved.connect(self._on_settings_saved)
        self._modal(dlg)

    def _on_settings_saved(self, result, preview):
        """儲存後：清除編號與重讀次數 → 依新設定重建主畫面 → 自動偵測設備（5.10 儲存後）。"""
        self.serial, self.rereads, self.result = None, 0, None
        self._meta()
        self.rebuild(result.layout)
        msg = "已儲存設定並更新 BOOTP 對應"
        if preview.reset:
            msg += "；請按住 " + "、".join(preview.reset) + " 上的 RST 鍵 3 秒重設，才會取得新 IP"
        if preview.power_cycle:
            msg += "；請將 " + "、".join(preview.power_cycle) + " 重新連線或重新上電"
        QTimer.singleShot(0, lambda: self.toast.show_text(msg, 6000))
        self.detect()

    def closeEvent(self, e):
        """DAT-05：關閉程式時，畫面上尚未寫入的結果自動寫入。"""
        try:
            self.flush_result()
        finally:
            super().closeEvent(e)
