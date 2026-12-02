"""設備設定對話框（畫面設計規格 5.10；需求規格書 3.10 DSC、3.8 UPL、3.8.3 EDT）。

三個步驟：密碼 → 編輯（偵測到的設備清單 ＋ 偵測到的設備）→ 確認儲存。
設備與 MAC 一律來自偵測或匯入，不提供手動新增或輸入 MAC（DSC-16）。
編輯作用在資料庫內容的副本上，按「確認儲存」前不寫入資料庫或檔案（EDT-02、DSC-12-A1）；
只有「隱藏」按下即寫入資料庫（DSC-13）。
"""

from __future__ import annotations

import html
import ipaddress
import logging
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QGuiApplication, QTextDocument
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QGridLayout, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QAbstractSpinBox, QDoubleSpinBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QStyle, QStyledItemDelegate,
    QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .. import bootp, bootp_watch, calibrate, definition, lan, netinfo, partno, positions
from ..lan import LIVE, MAINT, OTHER, RETIRED, STATUS_NAME, STATUS_SHORT, UNCLASSIFIED
from ..store import StoreError
from .theme import C, tag_style
from .widgets import Backdrop, MessageDialog, Toast, ask_text, pick_path, show_message

log = logging.getLogger(__name__)

SHOW_REPLACE = False  # 「替換…」區塊暫時隱藏（PO 2026-10-15）；改回 True 即恢復（DSC-14）

STATUS_ORDER = (UNCLASSIFIED, LIVE, MAINT, RETIRED, OTHER)
STATUS_HELP = {
    UNCLASSIFIED: "新偵測到、尚未確認身分。不配發 IP、不顯示在主畫面，紀錄保留在清單中。",
    LIVE: "",   # 使用中為正常狀態，不再顯示說明（2026-12-02 PO）
    MAINT: "暫時不使用（例如送修）。主畫面保留該台的探頭並標示「維修中」，但不連線、不量測、不影響判定；保留設定與 IP 配發，第幾台、名稱、探頭位置與 IP 仍保留給它。",
    RETIRED: "已不再使用。不配發 IP、不顯示在主畫面；保留最後的設定供查詢，key、名稱與 IP 讓給其他設備。",
    OTHER: "不是 DL-EN1 的設備（例如協同合作設備、筆電）。只能設定 IP，留空表示不配發。",
}
COLS = ("", "設備", "名稱", "MAC", "IPv4", "最後出現", "次數")
# 探頭清單的欄（POS-01：第幾排、第幾點）
P_ID, P_EN, P_DESC, P_ROW, P_PT, P_CAL, P_BTN, P_UP, P_LO = range(9)


def fmt_time(ts: datetime | None, full: bool = False) -> str:
    if ts is None:
        return "—"
    if not full and ts.date() == datetime.now().date():
        return ts.strftime("%H:%M:%S")
    return ts.strftime("%Y-%m-%d %H:%M")


def tag_html(status: str, hidden: bool = False, keyence_hint: bool = False) -> str:
    bg, fg = tag_style(status)
    out = (f'<span style="background:{bg};color:{fg};font-weight:700">&nbsp;{STATUS_SHORT[status]}&nbsp;</span>')
    if hidden:
        out += f' <span style="color:{C["ink-2"]};border:1px solid {C["line"]}">&nbsp;已隱藏&nbsp;</span>'
    if keyence_hint:
        out += f' <span style="background:{C["go-soft"]};color:{C["go"]}">&nbsp;可能是 DL-EN1&nbsp;</span>'
    return out


def _btn(text, kind=None, slot=None, width=None) -> QPushButton:
    b = QPushButton(text)
    if kind:
        b.setProperty("kind", kind)
    if slot:
        b.clicked.connect(slot)
    if width:
        b.setFixedWidth(width)
    b.setCursor(Qt.PointingHandCursor)
    return b


def _label(text="", name=None, wrap=False) -> QLabel:
    lb = QLabel(text)
    if name:
        lb.setObjectName(name)
    lb.setWordWrap(wrap)
    return lb


def _set_prop(w, name, value):
    if w.property(name) != value:
        w.setProperty(name, value)
        w.style().unpolish(w)
        w.style().polish(w)


class HtmlDelegate(QStyledItemDelegate):
    """以 HTML 繪製「設備」欄的類型標籤；選取列先畫選取底色（清單列狀態，5.10）。"""

    ROLE = Qt.UserRole + 1

    def _doc(self, index, option):
        doc = QTextDocument()
        doc.setDefaultFont(option.font)
        doc.setDocumentMargin(0)
        doc.setHtml(index.data(self.ROLE) or "")
        return doc

    def paint(self, painter, option, index):
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        doc = self._doc(index, option)
        painter.save()
        painter.translate(option.rect.x() + 8, option.rect.y() + (option.rect.height() - doc.size().height()) / 2)
        doc.drawContents(painter)
        painter.restore()

    def sizeHint(self, option, index):
        doc = self._doc(index, option)
        return QSize(int(doc.idealWidth()) + 16, int(doc.size().height()) + 10)


class _Relay(QObject):
    """背景執行緒（ARP 探測）回到畫面執行緒。"""
    probed = Signal(str, object)
    calibrated = Signal(object)    # 校準完成（calibrate.CalResult）
    scanned = Signal(str, object)  # 探頭偵測完成（MAC, measure.ProbeScan 或錯誤訊息，PDT-01）


class SettingsDialog(QDialog):
    saved = Signal(object, object)  # (sync.ApplyResult, lan.Preview)

    def __init__(self, backend, parent=None, *, pending_serial: str | None = None, before_save=None,
                 calibrator=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName("settings")
        self.setModal(True)
        self.backend = backend
        self.pending_serial = pending_serial      # 畫面上尚未寫入的量測結果編號（UPL-02）
        self.before_save = before_save            # 儲存前先寫入該結果
        self.calibrator = calibrator              # () → 量測用 Station（校準取樣，CAL-02）；None 表示不可校準
        self.original: dict[str, lan.LanDevice] = {}
        self.work: dict[str, lan.LanDevice] = {}
        self.remembered: dict[str, dict] = {}
        self.replaced_from: dict[str, str] = {}   # 新機 MAC → 舊機 MAC（DSC-14 探測時辨識舊機）
        self.ip_checks: dict[str, tuple[str, str, str]] = {}  # mac → (ip, 狀態, 文字)
        self.free_limits = True                              # JDG-06 rev3：上下限固定自己輸入（勾選框鎖定、預設勾）
        self.part_mode = False                               # PNO-02：False＝手動設定、True＝料號設定（表格編輯只寫料號表）
        self.ip_check_macs: dict[str, str | None] = {}       # mac → ARP 回應者的 MAC（DSC-22 與 DSC-10 合併用）
        self.selected: str | None = None
        self.read_only = False
        self.issues: list[lan.Issue] = []
        self.preview: lan.Preview | None = None
        self.names = positions.Names.default()           # 排名稱與點名稱（編輯中，POS-03）
        self.names_original = positions.Names.default()  # 資料庫中的
        self._filling = False
        self._relay = _Relay()
        self._relay.probed.connect(self._on_probed)
        self._relay.scanned.connect(self._on_scanned)
        self._scans: dict = {}     # MAC → 最近一次探頭偵測結果（PDT-01，只供顯示每列的狀態）
        self._scanning: str | None = None
        self._refresh_timer = QTimer(self, singleShot=True, interval=300, timeout=self._auto_refresh)

        self.setStyleSheet(f"#settings {{ background: {C['panel']}; border: 1px solid {C['line']}; }}")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._header())
        self.pages = QStackedWidget()
        self.pages.addWidget(self._password_page())
        self.pages.addWidget(self._edit_page())
        self.pages.addWidget(self._confirm_page())
        outer.addWidget(self.pages, 1)
        self.toast = Toast(self)
        backend.devices_seen.connect(lambda _events: self._refresh_timer.start())
        if hasattr(backend, "bootp_refusals"):  # DSC-23：資訊列的 BOOTP 狀態
            backend.bootp_refusals.connect(self._render_info)
        self._size_for(0)

    # ================================================================ 版面

    def _size_for(self, page: int):
        self._page_size = page
        self.fit()

    def fit(self):
        """依可用空間決定大小（5.10 容器）：嵌在主畫面時以主畫面為準，否則以螢幕為準。置中由遮罩負責（UI-09）。

        密碼步驟為小視窗；編輯與確認步驟佔滿主畫面（UI-10）。
        """
        if self.isWindow():
            area = (self.parentWidget().screen() if self.parentWidget() else QGuiApplication.primaryScreen()
                    ).availableGeometry().size()
        else:
            area = self.parentWidget().size()
        if getattr(self, "_page_size", 0) == 0:
            w, h = min(560, int(area.width() * 0.96)), 300
        else:
            w, h = area.width(), area.height()
        self.resize(w, h)

    def _header(self) -> QWidget:
        bar = QFrame()
        bar.setStyleSheet(f"QFrame {{ border-bottom: 1px solid {C['line']}; }}")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(22, 12, 14, 12)
        lay.addWidget(_label("設備設定", "h1"))
        lay.addStretch()
        close = QPushButton("✕")
        close.setFlat(True)
        close.setStyleSheet(f"QPushButton {{ border: none; background: transparent; font-size: 22px;"
                            f" color: {C['ink-2']}; padding: 0 6px; }}")
        close.setCursor(Qt.PointingHandCursor)
        close.setToolTip("關閉")
        close.clicked.connect(self.reject)
        lay.addWidget(close)
        return bar

    def _footer(self, left: list, right: list) -> QFrame:
        bar = QFrame()
        bar.setStyleSheet(f"QFrame#footer {{ border-top: 1px solid {C['line']}; }}")
        bar.setObjectName("footer")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(22, 14, 22, 14)
        lay.setSpacing(10)
        for w in left:
            lay.addWidget(w)
        lay.addStretch()
        for w in right:
            lay.addWidget(w)
        return bar

    # ---------------------------------------------------------------- 步驟一：密碼（UPL-01）

    def _password_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        body = QWidget()
        b = QVBoxLayout(body)
        b.setContentsMargins(22, 16, 22, 16)
        b.setSpacing(8)
        b.addWidget(_label("工程人員密碼", "h2"))
        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.Password)
        self.pw_edit.setMaximumWidth(360)
        self.pw_edit.returnPressed.connect(self._check_password)
        self.pw_edit.textEdited.connect(lambda _: (_set_prop(self.pw_edit, "error", False), self.pw_msg.setText("")))
        b.addWidget(self.pw_edit)
        self.pw_msg = _label("", "note")
        self.pw_msg.setStyleSheet(f"color: {C['ng']}; font-weight: 700; font-size: 13px;")
        b.addWidget(self.pw_msg)
        b.addWidget(_label("此功能會變更 DL-EN1 的 IP 配發與畫面配置，限工程人員使用。", "note", True))
        b.addStretch()
        lay.addWidget(body, 1)
        self.btn_pw_ok = _btn("確認", "primary", self._check_password, 132)
        lay.addWidget(self._footer([], [_btn("取消", None, self.reject, 132), self.btn_pw_ok]))
        return page

    def _check_password(self):
        pw = self.pw_edit.text()
        if not pw:
            _set_prop(self.pw_edit, "error", True)
            self.pw_msg.setText("請輸入密碼")
            return
        if not self.backend.check_password(pw):
            _set_prop(self.pw_edit, "error", True)
            self.pw_msg.setText("密碼錯誤" if self.backend.cfg.engineer_password_sha256
                                else "尚未設定工程人員密碼（config.toml 的 engineer_password_sha256）")
            self.pw_edit.selectAll()
            return
        self.pw_edit.clear()
        self.enter_edit()

    def enter_edit(self):
        """通過密碼後載入資料並進入編輯步驟（測試可直接呼叫）。"""
        self.load()
        self.pages.setCurrentIndex(1)
        self._size_for(1)

    # ---------------------------------------------------------------- 步驟二：編輯

    def _edit_page(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("editBody")
        body.setStyleSheet(f"#editBody {{ background: {C['panel']}; }}")
        b = QVBoxLayout(body)
        b.setContentsMargins(22, 16, 22, 16)
        b.setSpacing(16)

        self.db_banner = _label("", None, True)
        self.db_banner.setStyleSheet(f"background:{C['warn-soft']};color:{C['warn']};font-weight:700;"
                                     f"font-size:15px;padding:8px 12px;border-radius:4px;")
        self.db_banner.hide()
        b.addWidget(self.db_banner)

        cols = QHBoxLayout()
        cols.setSpacing(16)
        for panel in (self._list_panel(), self._detail_panel()):  # 兩欄均分寬度，不隨內容改變
            sp = panel.sizePolicy()
            sp.setHorizontalPolicy(QSizePolicy.Ignored)
            sp.setHorizontalStretch(1)
            panel.setSizePolicy(sp)
            cols.addWidget(panel, 1)
        b.addLayout(cols, 1)

        msg_title = QHBoxLayout()
        msg_title.addWidget(_label("檢查訊息", "h2"))
        msg_title.addStretch()
        b.addLayout(msg_title)
        self.msg_list = QListWidget()
        self.msg_list.setMinimumHeight(72)
        self.msg_list.setMaximumHeight(140)
        self.msg_list.itemClicked.connect(self._on_message_clicked)
        b.addWidget(self.msg_list)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.edit_scroll = scroll

        self.dirty_label = _label("")
        self.dirty_label.setStyleSheet(f"color:{C['warn']};font-weight:700;font-size:15px;")
        self.btn_import = _btn("匯入…", "small", self._import)
        self.btn_restore = _btn("從備份還原…", "small", self._restore)
        self.btn_download = _btn("下載目前設定", "small", self._download)
        self.btn_refresh = _btn("重新整理", None, lambda: self._refresh(manual=True), 132)
        self.btn_save = _btn("儲存", "primary", self._go_confirm, 132)
        self.btn_close = _btn("關閉", None, self.reject, 132)
        # 儲存鍵停用時說明原因，點擊跳到第一個錯誤
        self.save_hint = QLabel()
        self.save_hint.setStyleSheet(f"color:{C['ng']};font-weight:700;font-size:15px;")
        self.save_hint.setTextFormat(Qt.RichText)
        self.save_hint.linkActivated.connect(lambda _l: self._show_first_problem())
        outer.addWidget(self._footer(
            [self.btn_import, self.btn_restore, self.btn_download, self.dirty_label],
            [self.save_hint, self.btn_refresh, self.btn_save, self.btn_close]))
        return page

    def _panel(self) -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setObjectName("panel2")
        f.setStyleSheet(f"QFrame#panel2 {{ background:{C['panel-2']}; border:1px solid {C['line']}; border-radius:6px; }}")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        return f, lay

    def _list_panel(self) -> QWidget:
        f, lay = self._panel()
        title = QHBoxLayout()
        title.addWidget(_label("偵測到的設備清單", "h2"))
        title.addWidget(_label("送出 BOOTP／DHCP 請求的設備每台一列，自動更新", "note"))
        title.addStretch()
        lay.addLayout(title)
        self.list_hint = _label("", None, True)
        self.list_hint.setStyleSheet(f"font-size:15px;color:{C['ink-2']};")
        lay.addWidget(self.list_hint)

        t = self.table = QTableWidget(0, len(COLS))
        t.setHorizontalHeaderLabels(COLS)
        t.verticalHeader().hide()
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setShowGrid(False)
        t.setMinimumHeight(270)
        t.setFocusPolicy(Qt.NoFocus)
        h = t.horizontalHeader()
        h.setHighlightSections(False)
        h.setSectionResizeMode(QHeaderView.ResizeToContents)
        h.setSectionResizeMode(2, QHeaderView.Stretch)
        h.setMinimumSectionSize(28)
        t.setItemDelegateForColumn(1, HtmlDelegate(t))
        t.itemSelectionChanged.connect(self._on_row_selected)
        lay.addWidget(t, 1)

        row = QHBoxLayout()
        self.btn_hide = _btn("隱藏", "small", self._toggle_hidden)
        self.btn_up = _btn("上移", "small", lambda: self._move(-1))
        self.btn_down = _btn("下移", "small", lambda: self._move(1))
        self.btn_delete = _btn("刪除", "small-danger", self._delete)  # DSC-18：按下後確認，即從資料庫刪除
        for w in (self.btn_hide, self.btn_up, self.btn_down, self.btn_delete):
            row.addWidget(w)
        self.move_hint = _label("", "note")  # 上移／下移無法使用時說明原因（DSC-17）
        row.addWidget(self.move_hint)
        row.addStretch()
        self.chk_hidden = QCheckBox("顯示已隱藏（0）")
        self.chk_hidden.toggled.connect(lambda _: self._render_list())
        row.addWidget(self.chk_hidden)
        lay.addLayout(row)
        return f

    def _detail_panel(self) -> QWidget:
        f, lay = self._panel()
        lay.addWidget(_label("偵測到的設備", "h2"))
        self.detail_empty = _label("在左側清單選擇一台設備。", "label", True)
        lay.addWidget(self.detail_empty)

        self.detail = QWidget()
        d = QVBoxLayout(self.detail)
        d.setContentsMargins(0, 0, 0, 0)
        d.setSpacing(10)
        self.info = QLabel()
        self.info.setTextFormat(Qt.RichText)
        self.info.setStyleSheet(f"background:{C['panel']};border:1px solid {C['line']};padding:8px 10px;"
                                f"font-size:15px;")
        self.info.setWordWrap(True)
        d.addWidget(self.info)

        form = self.form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)
        self.status_box = QComboBox()
        self.status_box.setProperty("kind", "status")
        for s in STATUS_ORDER:
            self.status_box.addItem(STATUS_NAME[s], s)
        self.status_box.currentIndexChanged.connect(self._on_status_changed)
        status_col = QVBoxLayout()
        status_col.setSpacing(4)
        status_col.addWidget(self.status_box)
        self.status_help = _label("", "note", True)
        status_col.addWidget(self.status_help)
        self._form_row("設備", status_col)

        # 位置標籤（EDT-05，畫面上稱「第 N 台」，POS-06）：第 1～10 台；已被其他使用中／維修中設備佔用的不可選
        self.row_box = QComboBox()
        self.row_box.setObjectName("key")
        self.row_box.addItem("請選擇", "")
        for k in lan.ROW_KEYS:
            self.row_box.addItem(lan.row_label(k), k)
        self.row_box.currentIndexChanged.connect(lambda _i: self._on_field_edited())
        self._form_row("第幾台", self.row_box)
        self.name_edit = self._line("例：前排", "name")
        self._form_row("DL-EN1 名稱", self.name_edit)
        ip_col = QVBoxLayout()
        ip_col.setSpacing(4)
        self.ip_edit = self._line("例：192.168.10.11", "ipv4", num=True)
        self.ip_edit.editingFinished.connect(self._start_probe_selected)
        ip_col.addWidget(self.ip_edit)
        self.ip_note = _label("", "note", True)
        ip_col.addWidget(self.ip_note)
        self._form_row("IPv4", ip_col)
        self.port_edit = self._line("64000（未填寫時）", "port", num=True)
        self._form_row("TCP 埠 port", self.port_edit)
        # 2026-10-07 PO：設定頁不顯示 TCP 埠（不開發模擬器，DL-EN1 固定 64000）；定義檔或匯入的值照舊保留
        self.max_spin = QSpinBox()
        self.max_spin.setRange(1, 15)
        self.max_spin.setProperty("num", True)
        self.max_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.max_spin.setMaximumWidth(120)
        self.max_spin.valueChanged.connect(self._on_probe_count)  # 探頭清單跟著增減（EDT-06）
        count_row = QWidget()
        cr = QHBoxLayout(count_row)
        cr.setContentsMargins(0, 0, 0, 0)
        cr.addWidget(self.max_spin)
        self.enabled_label = _label("", "note")   # 「（啟用 M）」（PDT-03）
        cr.addWidget(self.enabled_label)
        self.btn_scan = _btn("探頭偵測", "small", self._scan_probes)  # PDT-01
        self.btn_scan.setToolTip("讀取這台 DL-EN1 實際連接的放大器數量與各探頭狀態，更新下方清單（儲存後生效）")
        cr.addWidget(self.btn_scan)
        cr.addStretch()
        self._form_row("探頭數量", count_row)
        d.addLayout(form)

        self.note_box = _label("", None, True)
        self.note_box.setStyleSheet(f"background:{C['panel']};border:1px solid {C['line']};padding:10px 12px;"
                                    f"font-size:15px;line-height:150%;")
        d.addWidget(self.note_box)

        self.probe_box = QWidget()
        pb = QVBoxLayout(self.probe_box)
        pb.setContentsMargins(0, 0, 0, 0)
        pb.setSpacing(6)
        # 允收料號（PNO-02／04／06）版面對齊 docs/pm/part-number-tolerance/prototype.html：
        # ①模式切換列（裸排、無底色）：連體分段開關在左，匯入／匯出靠右（.seg／.iobtns）
        moderow = QHBoxLayout()
        seg = QFrame()                        # .seg：外框圓角、兩顆零間距無邊框、選中填深色
        seg.setObjectName("modeseg")
        seg.setStyleSheet(f"#modeseg {{ border:1.5px solid {C['ink-2']}; border-radius:0;"
                          f" background:{C['panel-2']}; }}")
        segl = QHBoxLayout(seg)
        segl.setContentsMargins(0, 0, 0, 0)
        segl.setSpacing(0)
        self.btn_manual = QPushButton("手動設定")      # PNO-02 模式切換
        self.btn_partmode = QPushButton("料號設定")
        # 直角：深色塊填滿到邊不留缺口；選中時分隔線融入深色；未選滑過給淡底提示可按
        _seg_base = (f"border:0;border-radius:0;padding:8px 16px;font-weight:700;font-size:15px;"
                     f"background:transparent;color:{C['ink-2']};")
        _seg_on = f"background:{C['ink']};color:{C['panel']};"
        _seg_hover = f"background:{C['line']};color:{C['ink']};"
        self.btn_manual.setStyleSheet(
            f"QPushButton{{{_seg_base}}}"
            f"QPushButton:hover:!checked{{{_seg_hover}}}"
            f"QPushButton:checked{{{_seg_on}}}")
        self.btn_partmode.setStyleSheet(
            f"QPushButton{{{_seg_base}border-left:1.5px solid {C['ink-2']};}}"
            f"QPushButton:hover:!checked{{{_seg_hover}}}"
            f"QPushButton:checked{{{_seg_on}border-left-color:{C['ink']};}}")
        grp = QButtonGroup(self)
        for b in (self.btn_manual, self.btn_partmode):
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            grp.addButton(b)
            segl.addWidget(b)
        self.btn_manual.setChecked(True)
        self.btn_manual.clicked.connect(lambda: self._set_part_mode(False))
        self.btn_partmode.clicked.connect(lambda: self._set_part_mode(True))
        moderow.addWidget(seg)
        moderow.addStretch()
        self.btn_part_import = _btn("匯入料號", "small", self._part_import)
        self.btn_part_export = _btn("匯出料號", "small", self._part_export)
        moderow.addWidget(self.btn_part_import)
        moderow.addWidget(self.btn_part_export)
        pb.addLayout(moderow)
        # ②料號選擇列 .pnrow：自己的淺灰圓角面板＝標籤＋下拉＋載入，生效料號狀態靠右（綠色粗體）
        self.part_panel = QFrame()
        self.part_panel.setObjectName("pnrow")
        self.part_panel.setStyleSheet(f"#pnrow {{ background:{C['panel-2']}; border:1px solid {C['line']};"
                                      f" border-radius:7px; }}")
        partbar = QHBoxLayout(self.part_panel)
        partbar.setContentsMargins(16, 10, 12, 10)   # 左內縮對齊上方分段開關的文字起點（框1＋16）
        partbar.setSpacing(10)
        part_lab = _label("料號", "label")
        part_lab.setStyleSheet("font-weight:700;font-size:15px;")
        partbar.addWidget(part_lab)
        self.part_combo = QComboBox()
        # 寬度放得下 15 個全形字（料號名稱長度上限）＋左右內距與下拉箭頭
        self.part_combo.setMinimumWidth(QFontMetrics(self.part_combo.font()).horizontalAdvance("全" * 15) + 56)
        self.part_combo.setStyleSheet(f"QComboBox {{ padding:7px 10px; border:1px solid {C['line']};"
                                      f" border-radius:5px; background:{C['panel']}; }}"
                                      f"QComboBox QAbstractItemView {{ background:{C['panel']};"
                                      f" selection-background-color:{C['go-soft']}; selection-color:{C['ink']};"
                                      f" outline:0; }}")
        # 自訂樣式會讓預設 popup 不捲動；指定 QListView 並限制可見筆數，料號多時才會出現捲軸
        self.part_combo.setView(QListView())
        self.part_combo.setMaxVisibleItems(12)
        self.part_combo.view().setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.part_combo.setToolTip("依料號名稱排序；料號多時可捲動。選取後立即生效")
        self.part_combo.currentTextChanged.connect(self._on_part_combo)   # 選取即載入，不需「載入」鍵
        partbar.addWidget(self.part_combo)
        self.btn_part_delete = _btn("刪除料號", "small-danger", self._part_delete)  # PNO-04：破壞性，按下後確認
        self.btn_part_delete.setToolTip("從料號表刪除目前選取的料號（無法復原）")
        partbar.addWidget(self.btn_part_delete)
        # 生效料號狀態 .state：靠右、綠色粗體（固定佔位，切換模式時不留殘影）
        self.part_active_label = _label("", "note")
        self.part_active_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.part_active_label.setStyleSheet(f"color:{C['go']};font-weight:700;font-size:14px;")
        partbar.addWidget(self.part_active_label, 1)
        pb.addWidget(self.part_panel)
        # 已安裝的探頭 標題（在料號面板下方）
        hdr = QHBoxLayout()
        hdr.addWidget(_label("已安裝的探頭", "label", True))
        hdr.addStretch()
        # JDG-06（2026-12-02 PO）：移除「自己輸入上下限」勾選框；上下限一律為輸入框（free_limits 固定 True）
        pb.addLayout(hdr)
        pt = self.probe_table = QTableWidget(0, 9)
        pt.setHorizontalHeaderLabels(("探頭 ID", "啟用", "位置名稱", "第幾排", "第幾點", "校準", "", "上限", "下限"))
        pt.verticalHeader().hide()
        pt.setSelectionBehavior(QAbstractItemView.SelectRows)
        pt.setSelectionMode(QAbstractItemView.SingleSelection)
        pt.setMinimumHeight(180)
        pt.setMaximumHeight(180)
        for col, width in ((P_ID, 70), (P_EN, 118), (P_ROW, 118), (P_PT, 118), (P_CAL, 150), (P_BTN, 80), (P_UP, 104), (P_LO, 104)):
            pt.horizontalHeader().setSectionResizeMode(col, QHeaderView.Fixed)
            pt.setColumnWidth(col, width)
        pt.horizontalHeader().setSectionResizeMode(P_DESC, QHeaderView.Stretch)
        # 「位置名稱」是伸縮欄：面板窄時會被其餘固定欄擠到標題看不清（曾被壓成「置名」），給個下限
        pt.horizontalHeader().setMinimumSectionSize(88)
        pt.itemChanged.connect(self._on_item_changed)
        pt.itemSelectionChanged.connect(self._update_probe_buttons)
        pb.addWidget(pt)
        prow = QHBoxLayout()
        self.btn_probe_add = _btn("新增探頭", "small", self._add_probe)
        self.btn_probe_del = _btn("刪除探頭", "small", self._del_probe)
        prow.addWidget(self.btn_probe_add)
        prow.addWidget(self.btn_probe_del)
        prow.addStretch()
        self.btn_part_saveas = _btn("另存為料號", "small", self._part_saveas)   # 底部（對齊原型）
        self.btn_part_saveas.setToolTip("把目前各探頭的位置與上下限存成新料號（PNO-04）")
        self.btn_part_save = _btn("儲存（回存料號）", "small", self._part_save)
        self.btn_part_save.setToolTip("以目前各探頭的位置與上下限更新（覆蓋）目前生效的料號（PNO-04）")
        prow.addWidget(self.btn_part_saveas)
        prow.addWidget(self.btn_part_save)
        self.btn_names = QPushButton("版面設定 ✏️")  # 板子版面與排、點名稱區塊：預設隱藏，按下開啟／隱藏
        self.btn_names.setProperty("kind", "small")
        self.btn_names.setCheckable(True)
        self.btn_names.setToolTip("板子版面（幾排、每排幾點）與排名稱、點名稱")
        self.btn_names.setCursor(Qt.PointingHandCursor)
        prow.addWidget(self.btn_names)
        pb.addLayout(prow)
        self.names_box = self._names_block()
        self.names_box.hide()
        self.btn_names.toggled.connect(self.names_box.setVisible)
        pb.addWidget(self.names_box)
        d.addWidget(self.probe_box)

        self.replace_row = QWidget()
        rr = QHBoxLayout(self.replace_row)
        rr.setContentsMargins(0, 0, 0, 0)
        self.btn_replace = _btn("替換…", "small", self._open_replace)
        rr.addWidget(self.btn_replace)
        rr.addWidget(_label("DL-EN1 故障換新機時使用", "note"))
        rr.addStretch()
        d.addWidget(self.replace_row)

        self.replace_area = QFrame()
        self.replace_area.setStyleSheet(f"QFrame#ra {{ border:2px solid {C['ink-2']}; border-radius:6px;"
                                        f" background:{C['panel']}; }}")
        self.replace_area.setObjectName("ra")
        ra = QVBoxLayout(self.replace_area)
        ra.setContentsMargins(12, 10, 12, 10)
        self.replace_title = _label("", "h2")
        ra.addWidget(self.replace_title)
        ra.addWidget(_label("新機（只列出偵測到的設備；KEYENCE 優先、最近出現的在前）", "label", True))
        self.replace_box = QComboBox()
        ra.addWidget(self.replace_box)
        ra.addWidget(_label("新機取得此台全部設定（key、名稱、IP、埠、探頭、順序）並設為使用中；"
                            "此台改為「DL-EN1 已停用」並保留原設定。新機須先上電讓系統偵測到。", "note", True))
        rb = QHBoxLayout()
        rb.addStretch()
        rb.addWidget(_btn("取消", "small", lambda: self.replace_area.hide()))
        self.btn_replace_ok = _btn("確認替換", "small", self._do_replace)
        rb.addWidget(self.btn_replace_ok)
        ra.addLayout(rb)
        self.replace_area.hide()
        d.addWidget(self.replace_area)
        d.addStretch()
        lay.addWidget(self.detail, 1)
        self.detail.hide()
        return f

    def _names_block(self) -> QWidget:
        """板子版面（POS-10）與排、點名稱（POS-03、POS-09）：全機共用一組，在任一台 DL-EN1 底下修改都是同一組。"""
        box = QFrame()
        box.setObjectName("namesBox")
        box.setStyleSheet(f"QFrame#namesBox {{ border:1px solid {C['line']}; border-radius:6px; background:{C['panel']}; }}")
        g = QGridLayout(box)
        g.setContentsMargins(10, 8, 10, 8)
        g.setHorizontalSpacing(6)
        g.setVerticalSpacing(6)
        g.addWidget(_label("板子版面與排、點名稱（全機共用；探頭位置選項、主畫面、3D、匯出檔使用）", "label", True),
                    0, 0, 1, 7)
        grid_row = QHBoxLayout()  # POS-10：幾排、每排幾點
        self.grid_boxes: dict[str, QComboBox] = {}
        for kind, title in (("rows", "排數"), ("points", "每排點數")):
            grid_row.addWidget(_label(title, "label"))
            sel = QComboBox()
            sel.setObjectName(f"grid_{kind}")
            for v in range(1, positions.SIZE + 1):
                sel.addItem(str(v), v)
            sel.setFixedWidth(80)
            sel.currentIndexChanged.connect(lambda _i: self._on_grid_changed())
            self.grid_boxes[kind] = sel
            grid_row.addWidget(sel)
            grid_row.addSpacing(12)
        grid_row.addWidget(_label("改小時，超出版面的探頭改為未定", "note"))
        grid_row.addStretch()
        g.addLayout(grid_row, 1, 0, 1, 7)
        self.name_edits: dict[str, list[QLineEdit]] = {}
        self.btn_names_default: dict[str, QPushButton] = {}
        for r, (kind, title) in enumerate((("rows", "排名稱"), ("points", "點名稱")), start=2):
            g.addWidget(_label(title, "label"), r, 0)
            edits = []
            for i in range(positions.SIZE):
                e = QLineEdit()
                e.setObjectName(f"{kind}{i + 1}")
                e.setMaxLength(positions.NAME_MAX)
                e.setMinimumWidth(70)
                e.textEdited.connect(lambda _t: self._on_names_edited())
                g.addWidget(e, r, i + 1)
                edits.append(e)
            self.name_edits[kind] = edits
            b = _btn("恢復預設", "small", lambda _=False, k=kind: self._names_default(k))
            self.btn_names_default[kind] = b
            g.addWidget(b, r, positions.SIZE + 1)
        return box

    def _form_row(self, text, field):
        lb = _label(text, "label")
        lb.setFixedWidth(120)
        self.form.addRow(lb, field)

    def _line(self, placeholder, name, num=False) -> QLineEdit:
        e = QLineEdit()
        e.setPlaceholderText(placeholder)
        e.setObjectName(name)
        if num:
            e.setProperty("num", True)
        e.textEdited.connect(lambda _t: self._on_field_edited())
        return e

    # ---------------------------------------------------------------- 步驟三：確認儲存

    def _confirm_page(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.confirm_body = QWidget()
        self.confirm_body.setObjectName("confirmBody")
        self.confirm_body.setStyleSheet(f"#confirmBody {{ background:{C['panel']}; }}")
        self.confirm_lay = QVBoxLayout(self.confirm_body)
        self.confirm_lay.setContentsMargins(22, 16, 22, 16)
        self.confirm_lay.setSpacing(10)
        scroll.setWidget(self.confirm_body)
        outer.addWidget(scroll, 1)
        self.btn_back = _btn("返回修改", None, self._back_to_edit, 132)
        self.btn_commit = _btn("確認儲存", "primary", self._commit, 132)
        outer.addWidget(self._footer([], [self.btn_back, self.btn_commit]))
        return page

    # ================================================================ 資料

    def load(self):
        try:
            devices = self.backend.load_devices()
            self.read_only = False
        except StoreError as exc:
            log.error("設備設定：無法讀取資料庫：%s", exc)
            devices = self.backend.cached_devices()
            self.read_only = True
        self.original = {d.mac: d.copy() for d in devices}
        self.work = {d.mac: d.copy() for d in devices}
        self.names_original = self.backend.names if self.read_only else self.backend.load_names()
        self.names = self.names_original
        self.remembered.clear()
        self.replaced_from.clear()
        self._import_label = ""
        self.ip_checks.clear()
        if self.read_only:
            self.db_banner.setText("無法讀取資料庫：清單為上次讀到的資料與尚未寫入的探索紀錄，暫時無法儲存。"
                                   "資料庫恢復後按「重新整理」。")
        self.db_banner.setVisible(self.read_only)
        if self.selected not in self.work:
            first = next(iter(self._visible_devices()), None)
            self.selected = first.mac if first else None
        self.part_mode = False
        self._render_all()
        self._part_refresh()
        active = getattr(self.backend, "active_part", "") or ""   # PNO-02：開啟時若有生效料號，進料號模式顯示
        if active:
            self.part_combo.setCurrentText(active)
            if not self._enter_part_mode(active, quiet=True):
                try:
                    self.backend.set_active_part("")   # 料號已不符機台 → 停留手動
                except StoreError:
                    pass
                self._part_refresh()
        self._sync_mode_buttons()

    def _devices(self) -> list[lan.LanDevice]:
        return list(self.work.values())

    def _visible_devices(self):
        show = self.chk_hidden.isChecked()
        return [d for d in lan.list_order(self._devices()) if show or not d.hidden or d.mac == self.selected]

    def is_dirty(self) -> bool:
        if set(self.work) - set(self.original):
            return True
        if self.names != self.names_original:  # 只改排名稱、點名稱也算變更（POS-03）
            return True
        return any(self.work[m].settings() != self.original[m].settings() for m in self.work)

    def _refresh(self, manual=False):
        """重新讀取資料庫：探索欄位更新、新設備加入；編輯中的設定保留（DSC-02 自動更新）。"""
        try:
            fresh = self.backend.load_devices()
        except StoreError:
            if manual:
                self.toast.show_text("無法讀取資料庫，清單未更新")
            return
        if self.read_only:  # 資料庫恢復：重新載入
            self.load()
            self.toast.show_text("資料庫已恢復，清單已重新載入")
            return
        new_unknown = 0
        for f in fresh:
            for target in (self.original, self.work):
                d = target.get(f.mac)
                if d is None:
                    target[f.mac] = f.copy()
                    if target is self.work and f.status == UNCLASSIFIED:
                        new_unknown += 1
                    continue
                d.first_seen, d.last_seen, d.seen_count = f.first_seen, f.last_seen, f.seen_count
                d.last_request, d.hostname, d.vendor_class = f.last_request, f.hostname, f.vendor_class
                d.seen_ip = f.seen_ip
                if target is self.original or not d.is_dl_en1:  # 編輯中設為 DL-EN1 者已取消隱藏
                    d.hidden, d.hidden_at = f.hidden, f.hidden_at
        self._render_list()
        self._render_info()
        if new_unknown:
            self.toast.show_text(f"偵測到 {new_unknown} 台新設備，已以「不明設備」加入清單")
        elif manual:
            self.toast.show_text("清單已更新")

    def _auto_refresh(self):
        if self.pages.currentIndex() in (1, 2):
            self._refresh()

    # ================================================================ 呈現

    def _render_all(self):
        self._validate()
        self._render_list()
        self._render_detail()
        self._render_messages()
        self._update_buttons()

    def _validate(self):
        self.issues = lan.validate(self._devices(), self.backend.equip_net(), self.names) + self._name_issues()

    def _name_issues(self) -> list:
        """排名稱、點名稱：1～10 字、不可空白、同類不可重複（POS-03）。"""
        out = []
        for kind, label in (("rows", "排"), ("points", "點")):
            for i, why in positions.name_errors(kind, self._name_values(kind)):
                out.append(lan.Issue(None, "names", f"第 {i + 1} {label}名稱{why}"))
        return out

    def _name_values(self, kind: str) -> list[str]:
        return list(getattr(self.names, kind))

    def _row_issue_macs(self) -> set:
        macs = {i.mac for i in self.issues if i.mac}
        return macs

    def _render_list(self):
        t = self.table
        devs = self._visible_devices()
        hidden_n = sum(1 for d in self._devices() if d.hidden)
        self.chk_hidden.setText(f"顯示已隱藏（{hidden_n}）")
        unk = sum(1 for d in self._devices() if d.status == UNCLASSIFIED and not d.hidden)
        if not self._devices():
            self.list_hint.setText("尚無偵測到的設備；設備上電並送出 BOOTP／DHCP 請求後會自動出現在清單中。")
        elif unk:
            self.list_hint.setText(f"有 {unk} 台不明設備，請在右側選擇設備類型；不需要的設備可以隱藏。")
        else:
            self.list_hint.setText(f"已隱藏 {hidden_n} 台。" if hidden_n else "")
        self.list_hint.setVisible(bool(self.list_hint.text()))

        bad = self._row_issue_macs()
        net = self.backend.equip_net().network
        self._filling = True
        t.setRowCount(0)
        t.setRowCount(len(devs))
        sel_row = None
        for r, d in enumerate(devs):
            selected = d.mac == self.selected
            if selected:
                sel_row = r
            fg = C["ng"] if d.mac in bad else (C["ink"] if d.is_dl_en1 or d.status == UNCLASSIFIED else C["ink-2"])
            ip = d.ipv4 if d.assigns_ip else (f"不配發・使用 {d.seen_ip}" if d.seen_ip else "不配發")
            if not d.assigns_ip and lan.seen_ip_problem(d.seen_ip, self.backend.equip_net()):
                ip += "（不在設備網段）"
            if d.assigns_ip:
                try:
                    if ipaddress.IPv4Address(d.ipv4) not in net:
                        ip = f"{d.ipv4}（IP 不在設備網段）"
                except ValueError:
                    pass
            name = d.name or "—"
            if d.status in lan.DL_STATUSES and lan.row_no((d.config or {}).get("key")):
                name = f"{lan.row_label(d.config['key'])}・{name}"
            cells = ["✘" if d.mac in bad else "", "", name, d.mac, ip,
                     fmt_time(d.last_seen), str(d.seen_count)]
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, d.mac)
                item.setForeground(Qt.white if selected else self._qcolor(fg))
                if c in (3, 4, 5, 6):
                    item.setFont(self._num_font())
                if c == 6:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                t.setItem(r, c, item)
            t.item(r, 1).setData(HtmlDelegate.ROLE,
                                 tag_html(d.status, d.hidden, d.status == UNCLASSIFIED and d.keyence))
        if sel_row is not None:
            t.selectRow(sel_row)
        else:
            t.clearSelection()
        self._filling = False

    @staticmethod
    def _qcolor(hex_):
        from PySide6.QtGui import QColor
        return QColor(hex_)

    @staticmethod
    def _num_font():
        from .theme import num_font
        return num_font(15)

    def _render_info(self):
        d = self.work.get(self.selected)
        if not d:
            return
        badge = (f' <span style="background:{C["go-soft"]};color:{C["go"]};font-size:13px">'
                 f'&nbsp;KEYENCE｜可能是 DL-EN1&nbsp;</span>' if d.keyence else "")
        rows = [("MAC", f'<b style="font-family:\'Barlow Semi Condensed\';font-size:17px">{d.mac}</b>{badge}'),
                ("首次出現", fmt_time(d.first_seen, full=True) if d.first_seen else "尚未出現（匯入建立）"),
                ("最後出現", f"{fmt_time(d.last_seen)}（{d.last_request or '—'}，共 {d.seen_count} 次）"
                 if d.last_seen else "—")]
        if d.seen_ip:  # DSC-19：ARP 位址偵測封包中設備自己使用的 IP
            seen = d.seen_ip
            bad = lan.seen_ip_problem(d.seen_ip, self.backend.equip_net())
            if bad:
                seen += f'　<span style="color:{C["ng"]}">✘ {html.escape(bad)}，量測 PC 無法連線</span>'
            if d.assigns_ip and lan.ip_mismatch(d.seen_ip, d.ipv4):
                seen += f'　<span style="color:{C["warn"]}">⚠ 與設定的 {d.ipv4} 不同</span>'
            rows.append(("實際使用 IP", seen))
        watch = getattr(self.backend, "bootp_watch", None)
        r = watch.refusal(d.mac) if watch is not None else None
        if r is not None:  # DSC-23：BOOTP 拒絕配發
            rows.append(("BOOTP", f'<span style="color:{C["ng"]};font-weight:700">✘ 拒絕配發（{html.escape(r.text)}），'
                                  f'最近 {datetime.fromtimestamp(r.last):%H:%M:%S}</span>'))
        if d.hostname:
            rows.append(("主機名稱", html.escape(d.hostname)))
        if d.vendor_class:
            rows.append(("廠商識別", html.escape(d.vendor_class)))
        self.info.setText("<table cellspacing=0 cellpadding=2>" + "".join(
            f'<tr><td style="color:{C["ink-2"]};padding-right:14px">{k}</td><td>{v}</td></tr>'
            for k, v in rows) + "</table>")

    def _render_detail(self):
        d = self.work.get(self.selected)
        self.detail.setVisible(d is not None)
        self.detail_empty.setVisible(d is None)
        self.replace_area.hide()
        if d is None:
            return
        self._filling = True
        self._render_info()
        self.status_box.setCurrentIndex(STATUS_ORDER.index(d.status))
        self.status_box.setEnabled(not self.read_only)
        self.status_help.setText(STATUS_HELP[d.status])
        self.status_help.setVisible(bool(STATUS_HELP[d.status]))   # 空說明（如使用中）不留空行
        dl = d.is_dl_en1
        cfg = d.config or {}
        for row, visible in ((1, dl), (2, dl), (3, dl or d.status == OTHER), (5, dl)):
            self.form.setRowVisible(row, visible)
        self.form.setRowVisible(self.port_edit, False)  # TCP 埠一律隱藏（2026-10-07 PO）
        self._fill_rows(d)
        self.name_edit.setText(cfg.get("name") or "")
        self.ip_edit.setText(d.ipv4 or "" if (dl or d.status == OTHER) else "")
        self.port_edit.setText("" if cfg.get("port") is None else str(cfg.get("port")))
        n = len(cfg.get("probes") or [])  # 探頭數量即清單筆數（EDT-06）
        self.max_spin.setValue(n if 1 <= n <= 15 else 4)
        self.probe_box.setVisible(dl)
        self.probe_table.setRowCount(0)
        for p in cfg.get("probes") or []:
            zero = {f: p[f] for f in lan.ZERO_FIELDS if f in p} or None
            scan = self._scans.get(d.mac)
            lo, up = lan.probe_limits(p)
            self._append_probe_row(p.get("id"), p.get("description", ""), zero, up, lo,
                                   p.get("row"), p.get("point"), positions.is_enabled(p),
                                   (scan.short(p["id"]), scan.text(p["id"])) if scan and p.get("id") in scan.states
                                   else ("", ""))
        self._refresh_pos_options()
        self._fill_names()
        self.replace_row.setVisible(SHOW_REPLACE and d.status == LIVE and self.original.get(d.mac) is not None
                                    and self.original[d.mac].status == LIVE)
        for w in (self.name_edit, self.ip_edit, self.port_edit):
            w.setReadOnly(self.read_only)
        self.row_box.setEnabled(not self.read_only)
        self.max_spin.setEnabled(not self.read_only)
        self.probe_table.setEnabled(not self.read_only)

        if d.status == OTHER:
            self.note_box.setText("只能設定 IP。若它其實是 DL-EN1，請將「設備」改為「DL-EN1 使用中」。")
        elif d.status == UNCLASSIFIED:
            self.note_box.setText("尚未確認身分：不配發 IP、不顯示在主畫面，紀錄會保留在清單中。"
                                  "確認後請選擇設備類型；不需要的設備可以在左側「隱藏」。")
        elif d.status == RETIRED:
            if cfg:
                self.note_box.setText(
                    f"最後的設定：{lan.row_label(cfg.get('key')) if cfg.get('key') else '第幾台未設定'}、"
                    f"DL-EN1 名稱 {cfg.get('name') or '—'}、"
                    f"IP {d.ipv4 or '—'}、探頭 {len(cfg.get('probes') or [])} 個。\n"
                    "已停用的設備不佔用第幾台、名稱、探頭位置與 IP。改回「DL-EN1 使用中」或「維修中」會帶回這些設定，"
                    "並重新檢查是否與現有設備重複。")
            else:
                self.note_box.setText("沒有保留的設定。改回「DL-EN1 使用中」或「維修中」後再填寫設定。")
        self.note_box.setVisible(d.status in (OTHER, UNCLASSIFIED, RETIRED))
        self._filling = False
        self._render_field_errors()
        self._render_ip_note()

    def _fill_rows(self, d):
        """第幾台選單：目前的選取；其他使用中／維修中設備佔用的標示佔用者並停用（每個編號一台）。"""
        used = {(x.config or {}).get("key"): x for x in self._devices()
                if x.status in lan.DL_STATUSES and x.mac != d.mac}
        model = self.row_box.model()
        for i, k in enumerate(lan.ROW_KEYS, start=1):
            other = used.get(k)
            name = (other.config or {}).get("name") or other.mac if other else ""
            self.row_box.setItemText(i, f"{lan.row_label(k)}（已由 {name} 使用）" if other else lan.row_label(k))
            model.item(i).setEnabled(other is None)
            model.item(i).setForeground(self._qcolor(C["ink-2"] if other else C["ink"]))
        key = (d.config or {}).get("key") or ""
        idx = self.row_box.findData(key)
        self.row_box.setCurrentIndex(idx if idx >= 0 else 0)

    def _append_probe_row(self, pid, desc, zero=None, upper=lan.DEFAULT_UPPER, lower=lan.DEFAULT_LOWER, row=None, point=None,
                          enabled=True, status=("", "")):
        r = self.probe_table.rowCount()
        self.probe_table.insertRow(r)
        en = QTableWidgetItem(status[0])  # PDT-02：啟用勾選；文字為探頭偵測的狀態（短字，完整說明在提示）
        en.setFlags((en.flags() | Qt.ItemIsUserCheckable) & ~Qt.ItemIsEditable)
        en.setCheckState(Qt.Checked if enabled else Qt.Unchecked)
        if status[0] and status[0] != "正常":
            en.setForeground(self._qcolor(C["ng"]))
        en.setToolTip((f"探頭偵測：{status[1]}\n" if status[1] else "") + "勾選才量測、判定、設定位置，並顯示在主畫面與 3D")
        self.probe_table.setItem(r, P_EN, en)
        id_item = QTableWidgetItem("" if pid is None else str(pid))
        id_item.setFlags(id_item.flags() & ~Qt.ItemIsEditable)  # ID 自動編號，不可手動修改
        id_item.setFont(self._num_font())
        self.probe_table.setItem(r, P_ID, id_item)
        self.probe_table.setItem(r, P_DESC, QTableWidgetItem(desc))
        for col, value in ((P_ROW, row), (P_PT, point)):  # POS-01：未定、1～5
            box = QComboBox()
            box.addItem(positions.UNSET, None)
            for v in range(1, positions.SIZE + 1):
                box.addItem(str(v), v)
            box.setCurrentIndex(max(0, box.findData(value)) if value else 0)
            box.setEnabled(not self.read_only)
            box.setStyleSheet("QComboBox { padding: 0 6px; font-size: 15px; border-width: 1px; }")
            box.setFixedHeight(self.probe_table.verticalHeader().defaultSectionSize() - 2)
            box.view().setMinimumWidth(300)  # 選項含佔用者，展開時較寬
            box.setToolTip("探頭在板子下方的第幾排（由前到後）" if col == P_ROW else "探頭在該排的第幾點（由左到右）")
            box.currentIndexChanged.connect(lambda _i, b=box, c=col: self._on_pos_changed(b, c))
            box.setProperty("last", value)
            self.probe_table.setCellWidget(r, col, box)
        cal = QTableWidgetItem()
        cal.setFlags(cal.flags() & ~Qt.ItemIsEditable)
        self.probe_table.setItem(r, P_CAL, cal)
        self._set_zero(r, zero)
        btn = QPushButton("校準")
        btn.setProperty("kind", "small")
        btn.setCursor(Qt.PointingHandCursor)
        btn.clicked.connect(lambda _=False, b=btn: self._calibrate(self._button_row(b)))
        self.probe_table.setCellWidget(r, P_BTN, btn)
        # JDG-06：上限、下限，判定為 下限 ≤ 讀值 ≤ 上限；依勾選框用下拉或輸入框
        self.probe_table.setCellWidget(r, P_UP, self._limit_widget(upper, "允收上限：讀值 ≤ 此值為合格"))
        self.probe_table.setCellWidget(r, P_LO, self._limit_widget(lower, "允收下限：讀值 ≥ 此值為合格"))

    def _limit_widget(self, value, tip):
        return self._limit_spin(value, tip) if getattr(self, "free_limits", False) else self._limit_combo(value, tip)

    def _limit_combo(self, value, tip):
        """JDG-06：上限／下限選單（選項 +50…0…−50 mm）；非選項值（自由輸入過）照原值保留。"""
        box = QComboBox()
        opts = sorted(lan.LIMIT_OPTIONS, reverse=True)
        if value not in opts:  # AC-12：非選項值插入並選取，值不變
            opts = sorted(opts + [value], reverse=True)
        for v in opts:
            box.addItem(lan.limit_text(v), v)
        box.setCurrentIndex(max(0, next((i for i, v in enumerate(opts) if v == value), 0)))
        box.setEnabled(not self.read_only)
        box.setToolTip(tip)
        box.setStyleSheet("QComboBox { padding: 0 6px; font-size: 15px; border-width: 1px; }")
        box.setFixedHeight(self.probe_table.verticalHeader().defaultSectionSize() - 2)  # 不超出列高
        box.currentIndexChanged.connect(lambda _i: self._on_field_edited())
        return box

    def _limit_spin(self, value, tip):
        """JDG-06 rev2：上限／下限輸入框，範圍 −50～50 mm、步進 0.1、小數 1 位。"""
        sp = QDoubleSpinBox()
        sp.setRange(lan.LIMIT_MIN, lan.LIMIT_MAX)
        sp.setDecimals(1)
        sp.setSingleStep(0.1)
        sp.setSuffix(" mm")
        sp.setValue(round(value, 1))
        sp.setEnabled(not self.read_only)
        sp.setToolTip(tip)
        sp.setStyleSheet("QDoubleSpinBox { padding: 0 4px; font-size: 15px; border-width: 1px; }")
        sp.setFixedHeight(self.probe_table.verticalHeader().defaultSectionSize() - 2)
        sp.valueChanged.connect(lambda _v: self._on_field_edited())
        return sp

    @staticmethod
    def _limit_value(w):
        """不分下拉或輸入框讀出上限／下限的值。"""
        return w.value() if isinstance(w, QDoubleSpinBox) else (w.currentData() if w is not None else None)

    def _on_limit_mode(self, checked):
        """JDG-06 rev2：切換上下限的輸入模式；保留目前的值，不算變更。"""
        self.free_limits = checked
        for r in range(self.probe_table.rowCount()):
            for col, tip in ((P_UP, "允收上限：讀值 ≤ 此值為合格"), (P_LO, "允收下限：讀值 ≥ 此值為合格")):
                v = self._limit_value(self.probe_table.cellWidget(r, col))
                self.probe_table.setCellWidget(r, col, self._limit_widget(v if v is not None else 0.0, tip))

    # ------------------------------------------------------------ 允收料號（PNO-02／03／04／06）

    def _machine_positions(self):
        """目前工作設備中所有已設定位置（排,點）的探頭（跨設備攤平；PNO-03）。"""
        probes = [p for d in self.work.values() for p in ((d.config or {}).get("probes") or [])]
        return partno.machine_positions(probes)

    def _current_positions(self):
        """由目前工作設備收集 (排,點,上限,下限)（PNO-04 另存為料號）。"""
        out = []
        for d in self.work.values():
            for p in (d.config or {}).get("probes") or []:
                r, pt = p.get("row"), p.get("point")
                if r and pt:
                    lo, up = lan.probe_limits(p)
                    out.append({"row": int(r), "point": int(pt), "upper": up, "lower": lo})
        return out

    def _pos_text(self, p):
        # 超出機台名稱格時退回純文字（匯入告警可能列到機台沒有的位置，不可因此崩潰）
        try:
            return f"{self.names.row(p['row'])}·{self.names.point(p['point'])}"
        except (IndexError, TypeError):
            return f"第{p['row']}排·第{p['point']}點"

    def _part_refresh(self):
        if not hasattr(self, "part_combo"):
            return
        try:
            names = self.backend.store.list_parts()
        except Exception as exc:
            log.warning("讀取料號清單失敗：%s", exc)
            names = []
        names = sorted(names, key=str)      # 一律依名稱排序（DB collation 與 Python 排序可能不同）
        cur = self.part_combo.currentText()
        self.part_combo.blockSignals(True)
        self.part_combo.clear()
        self.part_combo.addItems(names)
        if cur in names:
            self.part_combo.setCurrentText(cur)
        self.part_combo.blockSignals(False)
        editable = not self.read_only
        active = getattr(self.backend, "active_part", "") or ""
        self.btn_manual.setEnabled(editable)
        self.btn_partmode.setEnabled(bool(names) and editable)
        self.btn_part_save.setEnabled(bool(active) and editable)
        self.btn_part_saveas.setEnabled(editable)
        self.btn_part_import.setEnabled(editable)
        self.part_combo.setEnabled(editable and bool(names))
        self.btn_part_delete.setEnabled(editable and bool(names))
        self._sync_mode_buttons()
        # 手動模式右側留白（左側「判定依據」標籤與按下的分段已表達，不重複）；料號模式顯示生效料號
        self.part_active_label.setText(f"生效料號：{active}" if active else "")

    def _sync_mode_buttons(self):
        self.btn_manual.setChecked(not self.part_mode)
        self.btn_partmode.setChecked(self.part_mode)
        self.part_panel.setVisible(self.part_mode)   # 手動設定隱藏料號列，料號設定才顯示

    def _set_part_mode(self, on: bool):
        """切換手動／料號模式（PNO-02）。料號模式顯示料號列，並以下拉目前選取的料號立即生效。"""
        if self.read_only:
            self._sync_mode_buttons()
            return
        if on == self.part_mode:
            self._sync_mode_buttons()
            return
        if on:
            # 料號會覆蓋表格上下限，未儲存的裝置變更會遺失 → 先確認（不然是無聲吃掉）
            if self.is_dirty() and show_message(
                    self, "目前設備設定有尚未儲存的變更。\n\n切到料號設定會套用料號的上下限，"
                          "這些未儲存的變更將會遺失。要繼續嗎？",
                    title="切換到料號設定", buttons=("取消", "捨棄變更並繼續"), primary=0, kind="warn") != 1:
                self._sync_mode_buttons()
                return
            self.part_mode = True            # 顯示料號列；下拉選取即載入
            self._sync_mode_buttons()
            self._part_refresh()
            # 下拉已有選取時直接載入（再選同一筆不會觸發變更事件，故在此載入）
            name = self.part_combo.currentText().strip()
            if name:
                self._enter_part_mode(name)
            else:
                self.toast.show_text("尚無料號，請先用「另存為料號」或「匯入料號」建立")
            self._update_buttons()
            return
        self._exit_part_mode()
        self._sync_mode_buttons()

    def _on_part_combo(self, _text):
        if self.part_mode and self.part_combo.currentText().strip():   # 料號模式下換料號即重新套用
            self._enter_part_mode(self.part_combo.currentText().strip())

    def _part_load(self):
        """把下拉目前選定的料號設為生效（子集檢查通過才套用）。"""
        name = self.part_combo.currentText().strip()
        if not name:
            self._warn("請先選擇料號；若清單是空的，請先用「另存為料號」或「匯入料號」。")
            return
        self._enter_part_mode(name)

    def _part_delete(self):
        """刪除料號（PNO-04）：破壞性、不可復原，先確認；刪掉生效中的料號會切回手動設定。"""
        name = self.part_combo.currentText().strip()
        if not name:
            self._warn("請先選擇要刪除的料號。")
            return
        active = (getattr(self.backend, "active_part", "") or "") == name
        extra = "\n\n這是目前生效的料號，刪除後會切回手動設定（判定改用機台本身的設定）。" if active else ""
        if show_message(self, f"確定要刪除料號「{name}」？刪除後無法復原。{extra}",
                        title="刪除料號", buttons=("取消", "刪除"), primary=0, kind="warn") != 1:
            return
        try:
            removed = self.backend.store.delete_part(name)
        except Exception as exc:
            self._warn(f"刪除料號失敗：{exc}")
            return
        if not removed:
            self._warn(f"料號「{name}」已不存在。")
        if active:                      # 生效料號沒了 → 回到機台本身的設定，不自動改用其他料號
            self._exit_part_mode()
            self._sync_mode_buttons()
        self._part_refresh()
        self.toast.show_text(f"已刪除料號「{name}」" + ("，已切回手動設定" if active else ""))

    def _enter_part_mode(self, name, quiet: bool = False) -> bool:
        """進入料號模式：子集檢查 → 生效 → 表格顯示該料號的上下限／啟用（可編輯）。回傳是否成功。"""
        try:
            positions = self.backend.store.load_part(name)
        except Exception as exc:
            self._warn(f"讀取料號失敗：{exc}")
            return False
        if not positions:
            self._warn(f"料號「{name}」沒有資料。")
            return False
        missing = partno.missing_positions(positions, self._machine_positions())
        if missing:   # PNO-03：位置對不上 → 告警、不套用、列出料號全部位置
            allpos = "、".join(self._pos_text(p) for p in positions)
            miss = "、".join(self._pos_text(p) for p in missing)
            self._warn(f"料號「{name}」有位置不在目前機台，無法套用。\n\n"
                       f"料號需要的位置：{allpos}\n缺少（請在手動設定補齊）：{miss}")
            return False
        try:
            self.backend.set_active_part(name)   # 產線生效 + overlay（PNO-02/03）
        except Exception as exc:
            self._warn(f"無法設定生效料號：{exc}")
            return False
        for d in self.work.values():             # 把料號上下限／啟用套到表格（就地編輯用）
            partno.apply_overlay(positions, (d.config or {}).get("probes") or [])
        self.original = {m: d.copy() for m, d in self.work.items()}  # overlay 本身不算裝置變更
        self.part_mode = True
        self._render_all()
        self._part_refresh()
        if not quiet:
            self.toast.show_text(f"已切到料號模式：{name}（產線判定依此料號；此模式「儲存回料號」只寫料號表）")
        return True

    def _exit_part_mode(self):
        """切回手動設定：清除生效料號、還原裝置設定到表格。

        未曾載入料號（只是切去看了料號列）就不重讀，否則會把使用者未儲存的裝置編輯一起丟掉。
        """
        had_active = bool(getattr(self.backend, "active_part", ""))
        self.part_mode = False
        if not had_active:
            self._part_refresh()
            self._update_buttons()
            return
        try:
            self.backend.set_active_part("")
        except Exception as exc:
            log.warning("切回手動時清除生效料號失敗：%s", exc)
        self.load()   # 重新從裝置設定載入（還原 overlay 前的值）
        self.toast.show_text("已切回手動設定")

    def _part_saveas(self):
        try:
            clean = partno.validated(self._current_positions())
        except partno.PartError as exc:
            self._warn(f"目前設定無法存成料號：{exc}")
            return
        name = partno.clean_name(ask_text(self, "料號名稱：", title="另存為料號",
                                          placeholder="輸入新料號名稱") or "")
        if not name:
            return
        try:
            if self.backend.store.part_exists(name) and show_message(
                    self, f"料號「{name}」已存在，是否以目前設定覆蓋？", title="另存為料號",
                    buttons=("取消", "覆蓋"), primary=1, kind="warn") != 1:
                return
            self.backend.store.save_parts({name: clean})
        except Exception as exc:
            self._warn(f"無法儲存料號：{exc}")
            return
        self._part_refresh()
        self.part_combo.setCurrentText(name)
        self.toast.show_text(f"已儲存料號「{name}」（{len(clean)} 點）")

    def _part_save(self):
        """PNO-04 儲存：以目前各探頭位置與上下限更新（覆蓋）目前生效的料號。"""
        name = getattr(self.backend, "active_part", "") or ""
        if not name:
            self._warn("目前沒有生效料號可回存。請先「載入（生效）」一個料號，或用「另存為料號」。")
            return
        try:
            clean = partno.validated(self._current_positions())
        except partno.PartError as exc:
            self._warn(f"目前設定無法存成料號：{exc}")
            return
        if show_message(self, f"以目前各探頭的位置與上下限更新（覆蓋）料號「{name}」？",
                        title="儲存回料號", buttons=("取消", "更新"), primary=1, kind="warn") != 1:
            return
        try:
            self.backend.store.save_parts({name: clean})
            self.backend.set_active_part(name)   # 重新套用（位置／上下限可能已變）
        except Exception as exc:
            self._warn(f"無法儲存料號：{exc}")
            return
        self._part_refresh()
        self.toast.show_text(f"已更新料號「{name}」（{len(clean)} 點）")

    def _part_import(self):
        path = pick_path(self, "匯入料號（選 Excel 檔）", self._usb_start(), mode="open",
                         name_filter="Excel (*.xlsx)")
        if not path:
            return
        try:
            file_parts = partno.read_xlsx(path)   # PNO-06 第一道：格式／內容驗證
        except partno.PartError as exc:
            self._warn(f"料號檔不合法，未匯入：\n\n{exc}")
            return
        bad = partno.check_against_machine(file_parts, self._machine_positions())   # 第二道：與機台比對
        if bad:   # 任一不符 → 中止整個匯入，只列不支援的料號（PNO-06）
            lines = [f"・{b['name']}　缺：" + "、".join(self._pos_text(m) for m in b["missing"])
                     for b in bad[:15]]
            more = f"\n…共 {len(bad)} 個料號不符" if len(bad) > 15 else ""
            self._warn(f"檔案中有 {len(bad)} 個料號需要本機沒有的位置，已中止匯入（未寫入任何料號）：\n\n"
                       + "\n".join(lines) + more + "\n\n請先在手動設定把機台探頭設到這些位置。")
            return
        existing = [n for n in file_parts if self.backend.store.part_exists(n)]
        overwrite = False
        if existing:
            dup = "、".join(existing[:10]) + ("…" if len(existing) > 10 else "")
            choice = show_message(self, f"檔案含 {len(file_parts)} 個料號，其中 {len(existing)} 個已存在"
                                  f"（{dup}）。\n\n已存在的要如何處理？", title="匯入料號",
                                  buttons=("取消", "保留現有", "全部覆蓋"), primary=1, kind="warn")
            if choice <= 0:
                return
            overwrite = choice == 2
        to_write = partno.merge(file_parts, existing, overwrite)
        try:
            n = self.backend.store.save_parts(to_write)
        except Exception as exc:
            self._warn(f"匯入失敗：{exc}")
            return
        self._part_refresh()
        if self.part_mode:   # 料號模式下匯入：表格上下限要跟著新資料走，不能停在舊值
            active = getattr(self.backend, "active_part", "") or ""
            if active:
                if active in to_write:          # 生效料號被這次匯入覆蓋 → 重新套用新的上下限
                    self._enter_part_mode(active, quiet=True)
            elif self.part_combo.currentText().strip():   # 原本無料號可選 → 套用現在選到的那筆
                self._enter_part_mode(self.part_combo.currentText().strip(), quiet=True)
        self.toast.show_text(f"已匯入 {n} 個料號" + (f"（{len(existing)} 個略過）" if existing and not overwrite else ""))

    def _part_export(self):
        try:
            all_parts = self.backend.store.load_all_parts()
        except Exception as exc:
            self._warn(f"讀取料號失敗：{exc}")
            return
        if not all_parts:
            self._warn("目前沒有料號可匯出。")
            return
        chosen = self._pick_export_parts(sorted(all_parts, key=str))   # None＝取消
        if chosen is None:
            return
        parts = {n: all_parts[n] for n in chosen}
        path = pick_path(self, "匯出料號到", self._usb_start() + "/料號.xlsx", mode="save",
                         name_filter="Excel (*.xlsx)")
        if not path:
            return
        if not path.endswith(".xlsx"):
            path += ".xlsx"
        try:
            n = partno.write_xlsx(path, parts)
        except Exception as exc:
            self._warn(f"匯出失敗：{exc}")
            return
        self.toast.show_text(f"已匯出 {n} 個料號到 {path}")

    def _pick_export_parts(self, names):
        """匯出選取器（PNO-06）：預設全不勾、可搜尋、全選／全不選；回傳勾選清單或 None（取消）。

        與其他對話框一致：無系統標題列、嵌入遮罩置於畫面中央（UI-09），不要跳在左上角不易發現。
        """
        backdrop = Backdrop(self)
        dlg = QDialog(None, Qt.Dialog | Qt.FramelessWindowHint)
        dlg.setObjectName("message")
        dlg.setStyleSheet(f"#message {{ background:{C['panel']}; border:2px solid {C['ink-2']};"
                          f" border-radius:8px; }}")
        dlg.setFixedWidth(560)
        v = QVBoxLayout(dlg)
        v.setContentsMargins(22, 18, 22, 18)
        v.setSpacing(12)
        head = QLabel("匯出料號")
        head.setObjectName("h1")
        v.addWidget(head)
        v.addWidget(_label("勾選要匯出的料號（預設全不勾；按「全選」＝全部匯出）", "label", True))
        bar = QHBoxLayout()
        search = QLineEdit()
        search.setPlaceholderText("搜尋料號名稱…")
        search.setMinimumHeight(34)
        btn_all = QPushButton("全選")
        btn_none = QPushButton("全不選")
        bar.addWidget(search, 1)
        bar.addWidget(btn_all)
        bar.addWidget(btn_none)
        v.addLayout(bar)
        lst = QListWidget()
        lst.setMinimumHeight(320)             # 清單佔滿，料號多時捲動
        lst.setStyleSheet(f"QListWidget {{ background:{C['panel']}; border:1px solid {C['line']};"
                          f" border-radius:6px; }} QListWidget::item {{ padding:5px 4px; }}")
        for n in names:
            it = QListWidgetItem(n)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            lst.addItem(it)
        v.addWidget(lst, 1)
        search.textChanged.connect(
            lambda q: [lst.item(i).setHidden(bool(q.strip()) and q.strip() not in lst.item(i).text())
                       for i in range(lst.count())])
        btn_all.clicked.connect(
            lambda: [lst.item(i).setCheckState(Qt.Checked)
                     for i in range(lst.count()) if not lst.item(i).isHidden()])
        btn_none.clicked.connect(
            lambda: [lst.item(i).setCheckState(Qt.Unchecked) for i in range(lst.count())])
        foot = QHBoxLayout()
        foot.addStretch()
        cancel = QPushButton("取消")
        ok = QPushButton("匯出")
        ok.setProperty("kind", "primary")
        cancel.clicked.connect(dlg.reject)
        ok.clicked.connect(dlg.accept)
        for b in (cancel, ok):
            b.setMinimumWidth(110)
            b.setCursor(Qt.PointingHandCursor)
            foot.addWidget(b)
        v.addLayout(foot)
        backdrop.host(dlg)                    # 嵌入遮罩、置中
        try:
            if dlg.exec() != QDialog.Accepted:
                return None
        finally:
            backdrop.release()
            backdrop.deleteLater()
        chosen = [lst.item(i).text() for i in range(lst.count()) if lst.item(i).checkState() == Qt.Checked]
        if not chosen:
            self._warn("沒有勾選任何料號。")
            return None
        return chosen

    @staticmethod
    def _usb_start():
        """匯入匯出的起始目錄：優先已掛載的隨身碟，否則家目錄（EXP-06）。

        與主畫面「下載測試數據」共用同一份偵測（detect_data_dir），避免兩處行為分歧。
        """
        from .main_window import detect_data_dir   # 函式內匯入：main_window 也會匯入本模組
        return str(detect_data_dir())

    def _button_row(self, btn) -> int:
        for r in range(self.probe_table.rowCount()):
            if btn in (self.probe_table.cellWidget(r, P_BTN), self.probe_table.cellWidget(r, P_ROW),
                       self.probe_table.cellWidget(r, P_PT)):
                return r
        return -1

    # ---------------------------------------------------------------- 探頭位置（POS-01、POS-02、POS-09）

    def _row_pos(self, r: int) -> tuple:
        rb, pb = self.probe_table.cellWidget(r, P_ROW), self.probe_table.cellWidget(r, P_PT)
        return (rb.currentData() if rb else None, pb.currentData() if pb else None)

    def _occupied(self, skip_row: int | None = None) -> dict:
        """（排, 點）→ 佔用者的設備稱呼：使用中與維修中（含本次尚未儲存的編輯）；選取中設備以清單上的值為準。"""
        used = {}
        for d in self._devices():
            if not d.is_dl_en1 or not d.config:
                continue
            cfg = d.config
            if d.mac == self.selected:
                rows = [(r, self._row_pos(r), self._desc(r)) for r in range(self.probe_table.rowCount())]
            else:
                rows = [(None, (p.get("row"), p.get("point")), p.get("description", "")) for p in cfg.get("probes") or []]
            for r, (row, pt), desc in rows:
                if row and pt and not (d.mac == self.selected and r == skip_row):
                    used.setdefault((row, pt), positions.device_call(cfg.get("key"), cfg.get("name"), desc))
        return used

    def _desc(self, r: int) -> str:
        item = self.probe_table.item(r, P_DESC)
        return item.text().strip() if item else ""

    def _refresh_pos_options(self):
        """選單規則（PROPOSAL §5.3）：第幾排滿了標示「（已滿）」；第幾點列出所選排中已被其他探頭佔用的點並停用。"""
        model_color = lambda bad: self._qcolor(C["ink-2"] if bad else C["ink"])  # noqa: E731
        for r in range(self.probe_table.rowCount()):
            rb, pb = self.probe_table.cellWidget(r, P_ROW), self.probe_table.cellWidget(r, P_PT)
            if rb is None or pb is None:
                continue
            used = self._occupied(skip_row=r)
            on = self._row_enabled(r) and not self.read_only  # PDT-03：未啟用的探頭位置固定未定
            rb.setEnabled(on)
            pb.setEnabled(on)
            rb.blockSignals(True)
            pb.blockSignals(True)
            nr, np_ = self.names.grid_rows, self.names.grid_points
            for i in range(1, positions.SIZE + 1):
                full = all((i, k) in used for k in range(1, np_ + 1))
                rb.setItemText(i, f"{i}（{self.names.row(i)}，已滿）" if full else f"{i}（{self.names.row(i)}）")
                rb.model().item(i).setForeground(model_color(full))
                rb.model().item(i).setEnabled(i <= nr)
                rb.view().setRowHidden(i, i > nr)  # POS-10：只列出版面內的排
            row = rb.currentData()
            for k in range(1, positions.SIZE + 1):
                who = used.get((row, k)) if row else None
                pb.setItemText(k, f"{k}（已由 {who} 使用）" if who else f"{k}（{self.names.point(k)}）")
                pb.model().item(k).setEnabled(k <= np_ and (who is None or pb.currentData() == k))
                pb.model().item(k).setForeground(model_color(who is not None))
                pb.view().setRowHidden(k, k > np_)  # POS-10：只列出版面內的點
            rb.blockSignals(False)
            pb.blockSignals(False)

    def _on_pos_changed(self, box, col):
        if self._filling:
            return
        r = self._button_row(box)
        if r < 0:
            return
        row, pt = self._row_pos(r)
        if col == P_ROW and row and pt and (row, pt) in self._occupied(skip_row=r):
            pb = self.probe_table.cellWidget(r, P_PT)
            pb.blockSignals(True)
            pb.setCurrentIndex(0)  # 改了排之後原本的點在新的排已被佔用：點改回未定
            pb.blockSignals(False)
            self.toast.show_text(f"第 {r + 1} 列（ID {r + 1}）{self.names.row(row)} {self.names.point(pt)} 已被使用，"
                                 "請重新選擇點")
            pt = None
        if col == P_PT:
            old = box.property("last")
            item = self.probe_table.item(r, P_DESC)
            new_desc = positions.auto_description(item.text() if item else "", old, pt, self.names,
                                                  self.names_original)
            if item is not None and new_desc != item.text():
                self._filling = True
                item.setText(new_desc)
                self._filling = False
        for c in (P_ROW, P_PT):
            w = self.probe_table.cellWidget(r, c)
            w.setProperty("last", w.currentData())
        self._refresh_pos_options()
        self._on_field_edited()

    # ---------------------------------------------------------------- 排與點名稱（POS-03）

    def _fill_names(self):
        size = {"rows": self.names.grid_rows, "points": self.names.grid_points}
        for kind, box in self.grid_boxes.items():
            box.blockSignals(True)
            box.setCurrentIndex(box.findData(size[kind]))
            box.blockSignals(False)
            box.setEnabled(not self.read_only)
        for kind, edits in self.name_edits.items():
            for i, (e, v) in enumerate(zip(edits, getattr(self.names, kind))):
                if e.text() != v:
                    e.setText(v)
                e.setReadOnly(self.read_only)
                e.setVisible(i < size[kind])  # 版面外的名稱不顯示但保留（POS-10）
            self.btn_names_default[kind].setEnabled(not self.read_only)

    def _on_grid_changed(self):
        """POS-10、POS-11：改版面；超出新版面的探頭（各台，含已停用）立即改為未定，檢查訊息列出。"""
        if self._filling:
            return
        self._on_field_edited()  # 先把選取中設備的探頭清單寫回
        self.names = self.names.with_grid(self.grid_boxes["rows"].currentData(), self.grid_boxes["points"].currentData())
        n = 0
        for d in self.work.values():
            probes = [dict(p) for p in (d.config or {}).get("probes") or []]
            out = [p for p in probes if positions.outside_grid(p, self.names)]
            for p in out:
                positions.set_pos(p, None, None)
            if out:
                d.config = {**d.config, "probes": probes}
                n += len(out)
        log.info("設備設定：板子版面改為 %s（未儲存），%d 個探頭改為未定", self.names.grid_text(), n)
        self._fill_names()
        if n:
            self.toast.show_text(f"版面改為 {self.names.grid_text()}：{n} 個探頭超出版面，已改為未定")
        self._after_change(rebuild_detail=True)

    def _grid_warnings(self) -> list[str]:
        """POS-11：本次因版面改小而改為未定的探頭（與儲存前的位置比較），以及版面只有 1 排或 1 點的提示。"""
        out = []
        for mac, d in self.work.items():
            o = self.original.get(mac)
            if not d.config or o is None or not o.config:
                continue
            now = {p.get("id"): p for p in d.config.get("probes") or []}
            for p in o.config.get("probes") or []:
                where = positions.pos(p)
                q = now.get(p.get("id"))
                if where and positions.outside_grid(p, self.names) and q is not None and not positions.pos(q):
                    call = positions.device_call(d.config.get("key"), d.config.get("name"), q.get("description"))
                    out.append(f"{call}（原第 {where[0]} 排第 {where[1]} 點）超出版面 {self.names.grid_text()}，改為未定")
        if self.names.grid_rows == 1 or self.names.grid_points == 1:
            out.append(f"版面只有 {'1 排' if self.names.grid_rows == 1 else '每排 1 點'}，探頭都在同一直線上，"
                       "3D 繪圖將無法使用")
        return out

    def _on_names_edited(self):
        if self._filling:
            return
        rows = tuple(e.text().strip() for e in self.name_edits["rows"])
        points = tuple(e.text().strip() for e in self.name_edits["points"])
        self.names = self.names.with_names(rows, points)
        self._refresh_pos_options()
        self._after_change()

    def _names_default(self, kind: str):
        d = positions.Names.default()
        self.names = self.names.with_names(d.rows if kind == "rows" else None, d.points if kind == "points" else None)
        self._fill_names()
        self._refresh_pos_options()
        self._after_change()

    def _set_zero(self, r: int, zero: dict | None):
        """探頭列的歸零基準（CAL-06）：存於 ID 欄的資料，顯示於校準欄。"""
        self.probe_table.item(r, P_ID).setData(Qt.UserRole, dict(zero) if zero else None)
        item = self.probe_table.item(r, P_CAL)
        if zero:
            try:
                when = datetime.fromisoformat(zero["zeroed_at"]).strftime("%m/%d %H:%M")
            except (KeyError, TypeError, ValueError):
                when = "?"
            item.setText(f"{when}（{zero.get('zero_offset', 0):+.4f}）")
            item.setForeground(self._qcolor(C["ink-2"]))
        else:
            item.setText("未校準")
            item.setForeground(self._qcolor(C["warn"]))

    def _render_field_errors(self):
        mine = {i.field for i in self.issues if i.mac == self.selected}
        for fld, w in (("key", self.row_box), ("name", self.name_edit), ("port", self.port_edit),
                       ("max_probes", self.max_spin)):
            _set_prop(w, "error", fld in mine)
        ip_bad = "ipv4" in mine
        _set_prop(self.ip_edit, "error", ip_bad)
        self.probe_table.setStyleSheet(f"QTableWidget {{ border: 2px solid {C['ng']}; }}"
                                       if "probes" in mine else "")
        bad_names = {i.message for i in self.issues if i.field == "names"}
        for kind, label in (("rows", "排"), ("points", "點")):
            for i, e in enumerate(self.name_edits[kind]):
                _set_prop(e, "error", any(m.startswith(f"第 {i + 1} {label}名稱") for m in bad_names))

    def _render_ip_note(self):
        d = self.work.get(self.selected)
        if not d or not (d.is_dl_en1 or d.status == OTHER):
            return
        mine = [i for i in self.issues if i.mac == d.mac and i.field == "ipv4"]
        check = self.ip_checks.get(d.mac)
        color, bold = C["ink-2"], False
        if mine:  # 資料表中的衝突優先顯示（5.10 IPv4 檢查）
            text, color, bold = mine[0].message, C["ng"], True
        elif not d.ipv4:
            text = "留空表示不配發 IP。" if d.status == OTHER else ""
        elif not self._needs_probe(d):
            text = ""   # 使用中的 IP、未變更：不再顯示說明（2026-12-02 PO）
        elif check and check[0] == d.ipv4:
            text = check[2]
            color = {"checking": C["ink-2"], "ok": C["go"], "taken": C["warn"], "warn": C["warn"]}[check[1]]
            bold = check[1] in ("taken", "warn")
        else:
            text = "尚未檢查網路上是否已有設備使用此 IP（離開欄位後自動檢查）"
        self.ip_note.setText(text)
        self.ip_note.setVisible(bool(text))   # 空說明不留空行
        self.ip_note.setStyleSheet(f"font-size:13px;color:{color};{'font-weight:700;' if bold else ''}")

    def _problems(self) -> list:
        return list(self.issues)

    def _ip_warnings(self) -> list:
        """ARP 探測到網路上已有其他設備使用此 IP：只提示，不阻擋儲存（DSC-10）。"""
        out = []
        for mac, (ip, st, text) in self.ip_checks.items():
            d = self.work.get(mac)
            if st == "taken" and d and d.ipv4 == ip and d.assigns_ip:
                out.append(lan.Issue(mac, "ipv4", text, d.label()))
        # DSC-22：不在線的佔用者，只檢查新設定或變更的 IP；不阻擋儲存
        devs = self._devices()
        for d in devs:
            if not (d.assigns_ip and d.ipv4 and self._needs_probe(d)):
                continue
            check = self.ip_checks.get(d.mac)
            online = self.ip_check_macs.get(d.mac) if check and check[0] == d.ipv4 else None
            old_mac = self.replaced_from.get(d.mac)
            for o in lan.offline_occupants(devs, d.ipv4, d.mac):
                if o.mac == online:
                    continue  # 已由 DSC-10 的 ARP 探測回報（在線），合併為一條
                text = ("舊機仍記得此 IP，請勿再接上網路" if o.mac == old_mac  # DSC-14：不論是否在線
                        else lan.offline_occupant_text(o, d.ipv4))
                out.append(lan.Issue(d.mac, "ipv4", text, d.label()))
            holder = bootp_watch.lease_holder(d.ipv4, d.mac)
            if holder:
                out.append(lan.Issue(d.mac, "ipv4", bootp_watch.lease_text(d.ipv4, holder), d.label()))
        return out

    def _save_blocked_reason(self) -> str:
        if self.read_only:
            return "無法連線資料庫，不能儲存"
        bad = self._problems()
        if bad:
            return f'✘ 有 {len(bad)} 項錯誤，儲存前須修正　<a href="#" style="color:{C["ng"]};">查看</a>'
        return ""

    def _show_first_problem(self):
        bad = self._problems()
        if bad and bad[0].mac in self.work:
            self.select(bad[0].mac)
        self.edit_scroll.ensureWidgetVisible(self.msg_list)

    def _render_messages(self):
        self.msg_list.clear()
        bad = self._problems()
        _set_prop(self.msg_list, "error", bool(bad))
        if bad:
            for i in bad:
                item = QListWidgetItem("✘ " + i.text())
                item.setForeground(self._qcolor(C["ng"]))
                item.setData(Qt.UserRole, i.mac)
                self.msg_list.addItem(item)
            self._add_ip_warnings()
            return
        devs = self._devices()
        cnt = lambda s: sum(1 for d in devs if d.status == s)  # noqa: E731
        probes = sum(len((d.config or {}).get("probes") or []) for d in devs if d.status == LIVE)
        text = (f"✔ 檢查通過：DL-EN1 使用中 {cnt(LIVE)} 台（{probes} 個探頭）、維修中 {cnt(MAINT)} 台、"
                f"已停用 {cnt(RETIRED)} 台、其他設備 {cnt(OTHER)} 台、不明設備 {cnt(UNCLASSIFIED)} 台，可以儲存。")
        if self._checking():
            text += "（背景檢查 IP 中，不影響儲存）"
        item = QListWidgetItem(text)
        f = item.font()
        f.setBold(True)
        item.setFont(f)
        item.setForeground(self._qcolor(C["go"]))
        self.msg_list.addItem(item)
        self._add_ip_warnings()

    def _add_ip_warnings(self):
        for text in self._grid_warnings() + self._probe_warnings():  # POS-11、PDT-03、PDT-06
            item = QListWidgetItem(f"⚠ {text}（仍可儲存）")
            item.setForeground(self._qcolor(C["warn"]))
            self.msg_list.addItem(item)
        for i in self._ip_warnings():
            item = QListWidgetItem(f"⚠ {i.text()}（仍可儲存）")
            item.setForeground(self._qcolor(C["warn"]))
            item.setData(Qt.UserRole, i.mac)
            self.msg_list.addItem(item)

    def _checking(self) -> bool:
        return any(st == "checking" and self.work.get(m) and self.work[m].ipv4 == ip
                   for m, (ip, st, _t) in self.ip_checks.items())

    def _update_buttons(self):
        d = self.work.get(self.selected)
        dirty = self.is_dirty()
        self.dirty_label.setText("● 有尚未儲存的變更" if dirty else "")
        # 儲存鍵只跟設定變更走，與偵測（探索、ARP 探測）無關；設定有錯時按下才列出錯誤（EDT-03）
        self.btn_save.setEnabled(dirty and not self.part_mode)   # 料號模式：裝置「儲存」停用（PNO-05 不寫 dl_en1_config）
        if self.part_mode:
            reason = "料號模式：裝置「儲存」已停用，請用「儲存（回存料號）」寫入料號表"
        else:
            reason = self._save_blocked_reason() if dirty else ""
        self.save_hint.setText(reason)
        self.save_hint.setToolTip("\n".join(i.text() for i in self._problems()))
        o = self.original.get(self.selected)
        can_hide = d is not None and not d.is_dl_en1 and not (o and o.is_dl_en1) and not self.read_only
        self.btn_hide.setEnabled(can_hide)
        self.btn_hide.setText("取消隱藏" if d and d.hidden else "隱藏")
        self.btn_delete.setEnabled(d is not None and not self.read_only)  # 任何設備皆可刪除（DSC-18）
        # 上移／下移（DSC-17）：任何設備皆可，到頂停用「上移」、到底停用「下移」，其餘兩鍵皆可用
        shown = [x.mac for x in self._visible_devices()]
        idx = shown.index(d.mac) if d is not None and d.mac in shown else None
        movable = idx is not None and d.mac in self.original and not self.read_only
        self.btn_up.setEnabled(movable and idx > 0)
        self.btn_down.setEnabled(movable and idx < len(shown) - 1)
        if d is not None and self.read_only:
            hint = "無法連線資料庫，暫時無法調整順序"
        elif d is not None and d.mac not in self.original:
            hint = "匯入的新設備請先儲存，再調整順序"
        else:
            hint = ""
        self.move_hint.setText(hint)
        for b in (self.btn_import, self.btn_restore):
            b.setEnabled(not self.read_only)
        self._update_probe_buttons()

    def _update_probe_buttons(self):
        """選取探頭列時即更新「刪除探頭」可用狀態；數量 1～15（EDT-06）。"""
        last = self.probe_table.rowCount() - 1  # PDT-05：只能刪最後一支
        cur = self.probe_table.currentRow()
        self.btn_probe_del.setEnabled(cur == last and last >= 1 and not self.read_only)
        self.btn_probe_del.setToolTip("刪除最後一支探頭（拆掉最末端的放大器時）" if cur == last or cur < 0 else
                                      "中間的探頭請取消啟用（ID 由放大器的位置決定，刪除會讓後面的探頭對錯）")
        d = self.work.get(self.selected)
        self.btn_scan.setEnabled(bool(d and d.status == LIVE and d.ipv4 and self.calibrator is not None
                                      and not self.read_only and self._scanning is None))
        self.btn_scan.setToolTip("讀取這台 DL-EN1 實際連接的放大器數量與各探頭狀態，更新下方清單（儲存後生效）"
                                 if self.calibrator is not None else "量測來源無法偵測探頭")
        n_on = sum(self._row_enabled(r) for r in range(self.probe_table.rowCount()))
        self.enabled_label.setText(f"（啟用 {n_on}）")
        self.btn_probe_add.setEnabled(self.probe_table.rowCount() < 15 and not self.read_only)
        why = self._cannot_calibrate()
        saved_ids = self._saved_probe_ids()
        for r in range(self.probe_table.rowCount()):
            b = self.probe_table.cellWidget(r, P_BTN)
            if b is not None:
                reason = why or (None if r + 1 in saved_ids else "新增的探頭請先儲存")
                if reason is None and not self._row_enabled(r):
                    reason = "未啟用的探頭不能校準"  # PDT-03
                b.setEnabled(reason is None)
                b.setToolTip(reason or "以標準件校準此探頭（歸零）")

    # ================================================================ 校準（CAL）

    def _saved_probe_ids(self) -> set:
        o = self.original.get(self.selected)
        return {p["id"] for p in ((o.config or {}).get("probes") or [])} if o else set()

    def _cannot_calibrate(self) -> str | None:
        """CAL-01：只有已儲存、沒有未儲存變更的「DL-EN1 使用中」設備可校準。"""
        d, o = self.work.get(self.selected), self.original.get(self.selected)
        if self.read_only:
            return "資料庫無法連線，暫時不能校準"
        if self.calibrator is None:
            return "量測來源無法校準"
        if d is None or o is None or o.status != LIVE or d.status != LIVE:
            return "只有已儲存的「DL-EN1 使用中」設備可以校準"
        if d.settings() != o.settings():
            return "這台設備有尚未儲存的變更，請先儲存再校準"
        return None

    def _calibrate(self, row: int):
        """CAL-01～CAL-05：提示放好標準件 → 放大器清除歸零、取樣、歸零、驗證 → 資料庫跟著放大器更新 → 顯示結果。"""
        if row < 0 or self._cannot_calibrate():
            return
        o = self.original[self.selected]
        cfg = o.config or {}
        pid = row + 1
        probe = next((p for p in cfg.get("probes") or [] if p["id"] == pid), None)
        if probe is None:
            return
        cs = self.backend.cfg.calibration
        what = f"{positions.device_call(cfg.get('key'), cfg.get('name'), probe['description'])}（探頭 ID {pid}）"
        if show_message(self, f"校準 {what}\n\n請將標準件放在治具上，確認放好、不再移動後按「開始校準」。\n"
                              f"將先清除放大器原本的歸零，讀取 {cs.samples} 次確認穩定後歸零（放大器斷電後仍記住），"
                              f"再讀 {cs.verify} 次驗證。\n\n注意：開始後原本的歸零即清除，"
                              "失敗或取消時此探頭為「未校準」，須重新校準成功才能量測。",
                        title="探頭校準", buttons=("取消", "開始校準"), primary=1, kind="ask") != 1:
            return
        dev = {"key": cfg.get("key"), "name": cfg.get("name"), "mac": o.mac, "probes": cfg.get("probes") or []}
        res = self._run_calibration(dev, pid, what)
        self._finish_calibration(o, pid, what, res)

    def _run_calibration(self, dev: dict, pid: int, what: str):
        """背景執行取樣，期間顯示進度與「取消校準」（CAL-01）。"""
        cs = self.backend.cfg.calibration
        cancel = threading.Event()
        box: dict = {}
        dlg = MessageDialog("探頭校準", f"校準中：{what}\n約數秒，請勿移動標準件…", ("取消校準",), 0, "ask")

        def done(res):
            box["res"] = res
            dlg.done(100)

        self._relay.calibrated.connect(done)
        station = self.calibrator()

        def work():
            try:
                res = calibrate.run(station, dev, pid, cs, cancel)
            except Exception as exc:  # 背景工作失敗不可讓畫面卡住
                log.exception("校準失敗")
                res = calibrate.CalResult(dev["key"], pid, dev.get("mac"), None, reason=f"校準失敗：{exc}")
            self._relay.calibrated.emit(res)

        threading.Thread(target=work, daemon=True, name="calibrate").start()
        backdrop = Backdrop(self.window())
        backdrop.host(dlg)
        try:
            if dlg.exec() != 100:  # 按下取消：通知背景停止，等它結束（下一次讀取前即停止）
                cancel.set()
                end = datetime.now().timestamp() + 5
                while "res" not in box and datetime.now().timestamp() < end:
                    QGuiApplication.processEvents()
        finally:
            backdrop.release()
            backdrop.deleteLater()
            self._relay.calibrated.disconnect(done)
        return box.get("res") or calibrate.CalResult(dev["key"], pid, dev.get("mac"), None,
                                                     result=calibrate.CANCEL, reason="工程人員取消")

    def _finish_calibration(self, o, pid: int, what: str, res):
        """CAL-05：顯示結果。放大器的歸零已清除時，資料庫跟著更新：通過記下新的歸零基準，否則清除為未校準。
        CAL-08：每次皆留紀錄。"""
        lines = [what]
        if res.mean is not None:
            lines.append(f"取樣 {len(res.samples)} 次：平均 {res.mean:.4f} mm，標準差 {res.sigma:.4f} mm")
        if res.verify:
            lines.append("驗證：" + "、".join(f"{v:+.4f}" for v in res.verify)
                         + (f"（平均 {res.verify_mean:+.4f}，每次須在 ±{res.bound:.4f} 內）" if res.bound else ""))
        if res.new_offset is not None:
            old = "未校準" if res.old_offset is None else f"{res.old_offset:+.4f}"
            lines.append(f"歸零基準：{old} → {res.new_offset:+.4f}")
        saved = self._save_zero(o, pid, res) if res.cleared else False
        self.backend.record_calibration(calibrate.record(res, self.backend.cfg.station_id, saved and res.ok))
        if res.ok and saved:
            lines.append("\n✔ 驗證通過。放大器已歸零（斷電後仍記住），已寫入資料庫。")
            show_message(self, "\n".join(lines), title="探頭校準", buttons=("關閉",), kind="info")
            return
        if res.ok:
            lines.append("\n✘ 放大器已歸零，但無法寫入資料庫，設定頁顯示的校準狀態與放大器不同；請在資料庫恢復後重新校準。")
        elif res.cleared:
            lines.append(f"\n✘ 校準{'已取消' if res.result == calibrate.CANCEL else '未通過'}：{res.reason}\n"
                         "放大器原本的歸零已清除，此探頭為「未校準」，請重新校準。")
        elif res.result == calibrate.CANCEL:
            self.toast.show_text("已取消校準，放大器與設定不變")
            return
        else:
            lines.append(f"\n✘ 校準未開始：{res.reason}\n放大器原本的歸零未變更。")
        show_message(self, "\n".join(lines), title="探頭校準", buttons=("關閉",), kind="warn")

    def _save_zero(self, o, pid: int, res) -> bool:
        """立即寫入資料庫並更新定義檔（同 DSC-18）：通過記下歸零基準，否則清除；本次其他設備尚未儲存的編輯保留。"""
        old = [x.copy() for x in self.original.values()]
        new = [x.copy() for x in old]
        nd = next(x for x in new if x.mac == o.mac)
        probe = next(p for p in nd.config["probes"] if p["id"] == pid)
        if res.ok:
            probe["zero_offset"] = round(res.new_offset, 6)
            probe["zeroed_at"] = res.at.isoformat(timespec="seconds")
        elif "zero_offset" in probe:
            lan.clear_zero(nd.config, {pid})
        else:
            return True  # 原本就是未校準：不需改變
        if self.before_save:
            try:
                self.before_save()  # 主畫面將重建：先寫入畫面上未寫入的結果（UPL-02）
            except Exception as exc:
                log.exception("寫入校準結果前寫入量測結果失敗")
                self._warn(f"畫面上的量測結果寫入失敗，校準結果未寫入資料庫：{exc}")
                return False
            self.pending_serial = None
        try:
            result = self.backend.apply(old, new, summary=f"校準 {o.label()} 探頭 {pid}")
        except Exception as exc:
            log.error("寫入校準結果失敗：%s", exc)
            self._warn(f"無法寫入校準結果，資料庫與檔案維持原狀。\n\n原因：{exc}")
            return False
        log.info("校準：%s 探頭 %d 歸零基準 %s → %s", o.label(), pid, res.old_offset,
                 res.new_offset if res.ok else "未校準")
        self.original[o.mac] = nd.copy()
        self.work[o.mac] = nd.copy()
        self.saved.emit(result, lan.Preview())  # 主畫面以新的歸零基準重建
        self._render_all()
        return True

    # ================================================================ 操作

    def _on_row_selected(self):
        if self._filling:
            return
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        mac = self.table.item(rows[0].row(), 0).data(Qt.UserRole)
        if mac != self.selected:
            self.select(mac)

    def select(self, mac: str):
        self.selected = mac
        if self.work[mac].hidden and not self.chk_hidden.isChecked():
            self.chk_hidden.setChecked(True)
        self._render_list()
        self._render_detail()
        self._update_buttons()

    def _on_message_clicked(self, item):
        mac = item.data(Qt.UserRole)
        if mac and mac in self.work:
            self.select(mac)

    def _on_status_changed(self, index):
        if self._filling or self.selected is None:
            return
        status = STATUS_ORDER[index]
        lan.set_status(self._devices(), self.selected, status, self.backend.equip_net(),
                       self.backend.cfg.ip_range, self.remembered)
        self._after_change(rebuild_detail=True)
        self._start_probe_selected()

    def _on_field_edited(self):
        """每次輸入即重新檢查；輸入中不重建表單（5.10 即時檢查）。"""
        if self._filling or self.selected is None:
            return
        d = self.work[self.selected]
        if d.is_dl_en1:
            cfg = d.config = dict(d.config or {})
            cfg["key"] = self.row_box.currentData() or ""
            cfg["name"] = self.name_edit.text().strip()
            port = self.port_edit.text().strip()
            if port:
                cfg["port"] = int(port) if port.isdigit() else port
            else:
                cfg.pop("port", None)
            probes = []
            for r in range(self.probe_table.rowCount()):  # ID 依串接順序 1～N（EDT-06）
                desc = self._desc(r)
                zero = self.probe_table.item(r, P_ID).data(Qt.UserRole) if self.probe_table.item(r, P_ID) else None
                probe = {"id": r + 1, "description": desc, **(zero or {})}
                up = self._limit_value(self.probe_table.cellWidget(r, P_UP))
                lo = self._limit_value(self.probe_table.cellWidget(r, P_LO))
                if up is not None and up != lan.DEFAULT_UPPER:  # 預設值（+0.2 mm）不寫入
                    probe["upper"] = round(up, 1)
                if lo is not None and lo != lan.DEFAULT_LOWER:  # 預設值（−0.2 mm）不寫入
                    probe["lower"] = round(lo, 1)
                row, pt = self._row_pos(r)  # POS-01：未定時不寫入；只設其一照實寫入，由檢查擋下
                if not self._row_enabled(r):  # PDT-03：未啟用的探頭沒有位置
                    probe["enabled"] = False
                    row = pt = None
                if row is not None:
                    probe["row"] = row
                if pt is not None:
                    probe["point"] = pt
                probes.append(probe)
            cfg["probes"] = probes
            cfg["max_probes"] = len(probes)
            # 保持 3.7.1 欄位順序
            d.config = {k: cfg[k] for k in ("key", "name", "port", "max_probes", "probes") if k in cfg}
        if d.is_dl_en1 or d.status == OTHER:
            ip = self.ip_edit.text().strip()
            d.ipv4 = ip or None
        self._after_change()

    def _after_change(self, rebuild_detail=False):
        self._validate()
        self._render_list()
        if rebuild_detail:
            self._render_detail()
        else:
            self._render_field_errors()
            self._render_ip_note()
            self._refresh_pos_options()
        self._render_messages()
        self._update_buttons()

    def _on_probe_count(self, n: int):
        """探頭數量改變：清單在末端新增（預設位置名稱「探頭 N」）或移除探頭，使筆數等於數量（EDT-06）。"""
        if self._filling:
            return
        t = self.probe_table
        self._filling = True
        while t.rowCount() < n:
            pid = t.rowCount() + 1
            self._append_probe_row(pid, f"探頭 {pid}")
        while t.rowCount() > n:
            t.removeRow(t.rowCount() - 1)
        self._filling = False
        self._on_field_edited()

    def _add_probe(self):
        if self.probe_table.rowCount() >= 15:
            return
        self.max_spin.setValue(self.probe_table.rowCount() + 1)  # 經 _on_probe_count 新增一列
        self.probe_table.setCurrentCell(self.probe_table.rowCount() - 1, P_DESC)

    def _del_probe(self):
        """PDT-05：只能刪除最後一支（拆掉最末端的放大器）；中間的探頭請取消啟用，ID 由放大器的位置決定。"""
        r = self.probe_table.currentRow()
        if r != self.probe_table.rowCount() - 1 or r < 1:
            return
        self._filling = True
        self.probe_table.removeRow(r)
        self.max_spin.setValue(self.probe_table.rowCount())
        self._filling = False
        self._on_field_edited()

    # ---------------------------------------------------------------- 啟用與探頭偵測（PDT）

    def _row_enabled(self, r: int) -> bool:
        item = self.probe_table.item(r, P_EN)
        return item is None or item.checkState() == Qt.Checked

    def _on_item_changed(self, item):
        if self._filling:
            return
        if item.column() == P_EN and not self._row_enabled(item.row()):  # PDT-03：取消勾選 → 位置改為未定
            for c in (P_ROW, P_PT):
                w = self.probe_table.cellWidget(item.row(), c)
                if w is not None:
                    w.blockSignals(True)
                    w.setCurrentIndex(0)
                    w.setProperty("last", None)
                    w.blockSignals(False)
        self._on_field_edited()
        if item.column() == P_EN:
            self._update_probe_buttons()

    def _scan_probes(self):
        """PDT-01：讀取選取的那一台實際連接的放大器數量與各 ID 狀態（背景執行，只用讀取命令）。"""
        d = self.work.get(self.selected)
        if d is None or not d.is_dl_en1 or not d.ipv4 or self.calibrator is None or self._scanning:
            return
        station, cfg = self.calibrator(), d.config or {}
        mac, ip, port, key = d.mac, d.ipv4, cfg.get("port"), cfg.get("key")
        self._scanning = mac
        self.btn_scan.setText("偵測中…")
        self._update_probe_buttons()

        def work():
            try:
                res = station.scan(ip, port, key)
            except Exception as exc:  # 連不上或設備回應錯誤：維持清單
                log.warning("探頭偵測 %s（%s）失敗：%s", mac, ip, exc)
                res = str(exc)
            self._relay.scanned.emit(mac, res)

        threading.Thread(target=work, daemon=True, name="probe-scan").start()

    def _on_scanned(self, mac: str, res):
        self._scanning = None
        self.btn_scan.setText("探頭偵測")
        d = self.work.get(mac)
        who = lan.row_label((d.config or {}).get("key")) if d else mac
        if isinstance(res, str):
            self.toast.show_text(self._scan_failed_text(mac, who))
            self._update_probe_buttons()
            return
        self.apply_scan(mac, res)

    def _scan_failed_text(self, mac: str, who: str) -> str:
        """探頭偵測失敗的說明（PDT-01 修訂、DSC-23）：尚未儲存優先（偵測連的是畫面上的 IP），其次是 BOOTP 拒絕配發。"""
        d, o = self.work.get(mac), self.original.get(mac)
        watch = getattr(self.backend, "bootp_watch", None)
        if d is not None and d.ipv4 and not (o is not None and o.assigns_ip and o.ipv4 == d.ipv4):
            text = f"偵測不到{who}：設定尚未儲存，BOOTP 還沒有配發 {d.ipv4}；請先儲存"
            # 設備手上有另一個 IP（最近沒有在要 IP）：DL-EN1 記住舊 IP，須按 RST 才會重新要 IP
            if d.seen_ip and d.seen_ip != d.ipv4 and not (watch is not None and watch.requesting(mac)):
                text += "，儲存後按住該台 DL-EN1 的 RST 鍵 3 秒"
            return text
        reason = watch.message(mac) if watch is not None else None
        if reason:
            return f"偵測不到{who}：拿不到 IP，{reason}"
        return f"偵測不到{who}，清單未變更"

    def apply_scan(self, mac: str, scan):
        """依探頭偵測結果，從清單末端新增或移除探頭（PDT-01）：新增的狀態正常者啟用，感測頭錯誤者不啟用（PDT-02）。
        只改畫面上的清單，儲存後生效。"""
        self._scans[mac] = scan
        d = self.work.get(mac)
        if d is None or not d.config:
            return
        probes = [dict(p) for p in d.config.get("probes") or []]
        before = len(probes)
        while len(probes) < scan.count:
            pid = len(probes) + 1
            p = {"id": pid, "description": f"探頭 {pid}"}
            if scan.states.get(pid, "ok") != "ok":
                p["enabled"] = False
            probes.append(p)
        del probes[max(scan.count, 1):]
        d.config = {**d.config, "probes": probes, "max_probes": len(probes)}
        n = len(probes)
        log.info("設備設定：探頭偵測 %s 連接 %d 台（清單 %d → %d，未儲存）", mac, scan.count, before, n)
        bad = sum(1 for pid in range(1, n + 1) if scan.states.get(pid, "ok") != "ok")
        msg = f"偵測到 {scan.count} 支探頭" + (f"（{bad} 支異常）" if bad else "")
        msg += "，清單未變更" if n == before else f"，清單 {before} → {n} 支（儲存後生效）"
        self.toast.show_text(msg)
        if mac == self.selected:
            self._render_detail()
        self._after_change()

    def _probe_warnings(self) -> list[str]:
        """PDT-06：從清單末端移除的探頭（與儲存前比較）；PDT-03：沒有啟用探頭的設備。"""
        out = []
        for mac, d in self.work.items():
            if not d.is_dl_en1 or not d.config:
                continue
            cfg, o = d.config, self.original.get(mac)
            now = {p.get("id") for p in cfg.get("probes") or []}
            for p in ((o.config or {}).get("probes") or []) if o and o.is_dl_en1 else []:
                if p.get("id") not in now:
                    where = positions.pos(p)
                    at = f"（原第 {where[0]} 排第 {where[1]} 點）" if where else ""
                    out.append(f"將移除：{lan.row_label(cfg.get('key'))} ID {p['id']} {p.get('description', '')}{at}。"
                               "若拔掉的是中間的放大器，後面探頭的 ID 會往前補，請確認位置並重新校準")
            if d.status in (LIVE, MAINT) and cfg.get("probes") and not positions.enabled_probes(cfg["probes"]):
                out.append(f"{positions.device_label(cfg.get('key'), cfg.get('name'))} 沒有啟用的探頭，"
                           "主畫面不會顯示這一台的探頭")
        return out

    def _toggle_hidden(self):
        """隱藏：只影響清單顯示，按下即寫入資料庫、不需儲存（DSC-13）。"""
        d = self.work.get(self.selected)
        if d is None or d.is_dl_en1:
            return
        hidden = not d.hidden
        try:
            self.backend.set_hidden(d.mac, hidden)
        except StoreError as exc:
            self._warn(f"無法寫入資料庫：{exc}")
            return
        for target in (self.original, self.work):
            if d.mac in target:
                target[d.mac].hidden = hidden
                target[d.mac].hidden_at = datetime.now() if hidden else None
        self.toast.show_text(f"已隱藏 {d.mac}（不影響 IP 配發與探索）" if hidden else f"已取消隱藏 {d.mac}")
        if hidden and not self.chk_hidden.isChecked():
            nxt = next((x for x in self._visible_devices() if x.mac != d.mac and not x.hidden), None)
            self.selected = nxt.mac if nxt else None
            self._render_detail()
        self._render_list()
        self._update_buttons()

    def _delete(self):
        """刪除（DSC-18）：確認後立即從資料庫刪除該設備，不需按「儲存」；本次其他尚未儲存的編輯保留。

        使用中、維修中或配發 IP 的設備：一併更新定義檔與 BOOTP 主機對應（必要時重新啟動 dnsmasq），
        主畫面依新的設定重建。之後該 MAC 再送出請求時，以不明設備重新出現（DSC-01）。
        """
        d = self.work.get(self.selected)
        if d is None or self.read_only:
            return
        o = self.original.get(d.mac)
        if o is None:  # 匯入後尚未儲存的設備：只從畫面移除
            del self.work[d.mac]
            self._after_delete(d.mac, f"已移除 {d.label()}（尚未儲存的匯入設備）")
            return
        what = [f"將從設備清單與資料庫刪除 {o.label()}（{o.mac}，{lan.STATUS_NAME[o.status]}）。"]
        if o.status in lan.DL_STATUSES:
            n = len((o.config or {}).get("probes") or [])
            what.append(f"主畫面將移除{positions.device_label((o.config or {}).get('key'), o.name or '—')}的 {n} 個探頭，"
                        "其設定（第幾台、名稱、探頭與探頭位置）一併刪除。")
        if o.assigns_ip:
            what.append(f"不再配發 IP {o.ipv4}，BOOTP 對應會更新。")
        if o.status == LIVE and sum(x.status == LIVE for x in self.original.values()) == 1:
            what.append("⚠ 這是最後一台「DL-EN1 使用中」：刪除後主畫面沒有可量測的設備，無法量測，"
                        "直到再將設備設為使用中並儲存。")
        if d.mac in self.original and self.is_dirty() and d.settings() != o.settings():
            what.append("這台設備尚未儲存的修改也會一併捨棄。")
        what.append("刪除後無法還原；之後若該設備再送出請求，會以「不明設備」重新出現。\n\n確定要刪除嗎？")
        if not self._confirm_delete("\n".join(what)):
            return
        if (o.status in lan.DL_STATUSES) and self.before_save:
            try:
                self.before_save()  # 主畫面將重建：先寫入畫面上未寫入的結果（UPL-02）
            except Exception as exc:
                log.exception("刪除設備前寫入量測結果失敗")
                self._warn(f"畫面上的量測結果寫入失敗，未刪除：{exc}")
                return
            self.pending_serial = None
        old = [x.copy() for x in self.original.values()]
        new = [x.copy() for x in old if x.mac != d.mac]
        try:
            result = self.backend.apply(old, new, summary=f"刪除設備 {o.label()}（{o.mac}）", deleted=[d.mac])
        except Exception as exc:
            log.error("刪除設備失敗：%s", exc)
            self._warn(f"無法刪除，資料庫與檔案維持原狀。\n\n原因：{exc}")
            return
        log.info("刪除設備：%s %s（%s）", o.mac, o.label(), lan.STATUS_NAME[o.status])
        del self.original[d.mac]
        del self.work[d.mac]
        if o.status in lan.DL_STATUSES or o.assigns_ip:
            self.saved.emit(result, lan.diff(old, new))  # 主畫面依新設定重建；每個探頭都有允許誤差（JDG-06）
        self._after_delete(d.mac, f"已刪除 {o.label()}")

    def _after_delete(self, mac: str, message: str):
        for m in (self.remembered, self.ip_checks, self.replaced_from):
            m.pop(mac, None)
        nxt = next(iter(self._visible_devices()), None)
        self.selected = nxt.mac if nxt else None
        self.toast.show_text(message)
        self._render_all()

    def _move(self, step):
        """上移／下移：按下即寫入資料庫（DSC-17）；只影響設定頁清單，主畫面順序依位置標籤（EDT-05）。

        任何設備皆可移動，與清單上看得到的相鄰設備交換位置。只寫入順序（`sort_order`），
        其他尚未儲存的編輯（包括設備類型）保留在畫面上，待「儲存」時寫入。
        """
        if not self.selected:
            return
        shown = [x.mac for x in self._visible_devices()]
        order = [x.mac for x in lan.list_order(self._devices())]
        old = [d.copy() for d in self.original.values()]
        new = [d.copy() for d in old]
        lan.renumber(new, order) if self._needs_renumber(new) else None
        if not lan.move(new, self.selected, step, visible=set(shown)):
            return
        try:
            self.backend.apply(old, new, summary="調整設備清單順序")
        except Exception as exc:
            log.error("調整順序失敗：%s", exc)
            self._warn(f"無法儲存順序，順序未變更。\n\n原因：{exc}")
            return
        for d in new:
            self.original[d.mac].sort_order = d.sort_order
            if d.mac in self.work:
                self.work[d.mac].sort_order = d.sort_order
        moved = self.work[self.selected]
        log.info("調整清單順序並儲存：%s %s", moved.label(), "上移" if step < 0 else "下移")
        self.toast.show_text(f"已儲存順序：{moved.label()} {'上移' if step < 0 else '下移'}")
        self._after_change()

    @staticmethod
    def _needs_renumber(devices) -> bool:
        nums = [d.sort_order for d in devices]
        return None in nums or len(set(nums)) != len(nums)

    # ---------------------------------------------------------------- IP 探測（DSC-10）

    def _needs_probe(self, d: lan.LanDevice) -> bool:
        """新設定或變更的 IP 才探測；IP 未變更者不探測（DSC-10-A1）。"""
        o = self.original.get(d.mac)
        old_ip = o.ipv4 if o is not None and o.assigns_ip else None
        return bool(d.assigns_ip and d.ipv4 != old_ip)

    def _start_probe_selected(self):
        if self.selected:
            self.start_probe(self.selected)

    def start_probe(self, mac: str):
        d = self.work.get(mac)
        if not d or not d.ipv4 or not self._needs_probe(d):
            self._render_ip_note()
            return
        if lan.ip_problem(d.ipv4, self.backend.equip_net()) or lan.occupant(self._devices(), d.ipv4, mac):
            self._render_ip_note()
            return
        cur = self.ip_checks.get(mac)
        if cur and cur[0] == d.ipv4 and cur[1] != "checking":
            return
        self.ip_checks[mac] = (d.ipv4, "checking", "檢查中…（ARP 探測）")
        ip = d.ipv4
        self.backend.probe_async(ip, mac, lambda result: self._relay.probed.emit(mac, result))
        self._render_ip_note()
        self._render_messages()
        self._update_buttons()

    def _on_probed(self, mac: str, result: netinfo.ProbeResult):
        d = self.work.get(mac)
        if d is None or d.ipv4 != result.ip:
            return  # IP 已再修改，結果作廢
        old_mac = self.replaced_from.get(mac)
        if result.status == netinfo.TAKEN and old_mac and result.mac == old_mac:
            st = "warn"  # 替換時舊機仍在線上：只提示，不阻擋（DSC-14-A4）
        else:
            st = {netinfo.FREE: "ok", netinfo.SELF: "ok", netinfo.TAKEN: "taken", netinfo.UNKNOWN: "warn"}[result.status]
        self.ip_checks[mac] = (result.ip, st, result.text(old_mac))
        self.ip_check_macs[mac] = result.mac if result.status == netinfo.TAKEN else None
        self._render_list()
        self._render_field_errors()
        self._render_ip_note()
        self._render_messages()
        self._update_buttons()

    # ---------------------------------------------------------------- 替換（DSC-14）

    def _open_replace(self):
        d = self.work.get(self.selected)
        if not d or d.status != LIVE:
            return
        cfg = d.config or {}
        self.replace_title.setText(f"替換 {cfg.get('name')}（{cfg.get('key')}）")
        self.replace_box.clear()
        for c in lan.replace_candidates(self._devices(), d.mac):
            hint = "｜可能是 DL-EN1" if c.keyence else ""
            self.replace_box.addItem(f"{c.mac}　{STATUS_SHORT[c.status]}　最後出現 {fmt_time(c.last_seen)}{hint}", c.mac)
        empty = self.replace_box.count() == 0
        if empty:
            self.replace_box.addItem("沒有可用的新機：請先將新機接上設備網路並上電")
        self.replace_box.setEnabled(not empty)
        self.btn_replace_ok.setEnabled(not empty)
        self.replace_area.show()

    def _do_replace(self):
        old_mac, new_mac = self.selected, self.replace_box.currentData()
        if not new_mac:
            return
        lan.replace(self._devices(), old_mac, new_mac)
        self.replaced_from[new_mac] = old_mac
        log.info("設備設定：替換（未儲存）舊機=%s 新機=%s", old_mac, new_mac)
        self.selected = new_mac
        self._after_change(rebuild_detail=True)
        self.start_probe(new_mac)

    # ---------------------------------------------------------------- 匯入、還原、下載（UPL）

    def _import(self):
        from .main_window import detect_data_dir  # 起始目錄：有隨身碟→檢測數據，否則家目錄（EXP-06、UPL-03）
        path = pick_path(self, "匯入定義檔", str(detect_data_dir()), name_filter="DL-EN1 定義檔 (*.json)")
        if path:
            self.import_file(Path(path))

    def import_file(self, path: Path, label: str | None = None):
        try:
            defn = self.backend.read_definition(path)
        except bootp.DefinitionError as exc:
            self._warn("定義檔有錯誤，未匯入：\n" + "\n".join(f"• {w}：{r}" for w, r in exc.errors[:30]))
            log.warning("匯入定義檔失敗 file=%s 原因=%s", path, exc.errors)
            return
        except OSError as exc:
            self._warn(f"無法讀取檔案：{exc}")
            return
        imported = lan.import_definition(self._devices(), defn)
        self.work = {d.mac: d for d in imported}
        # 帶有排名稱與點名稱（POS-03）、板子版面（POS-10）時一併套用，沒有時保留目前的設定
        got = positions.Names.from_definition(defn)
        if "position_names" in defn:
            self.names = self.names.with_names(got.rows, got.points)
        if "position_grid" in defn:
            self.names = self.names.with_grid(got.grid_rows, got.grid_points)
        log.info("匯入定義檔（未儲存）file=%s DL-EN1 %d 台", path, len(defn["dl_en1"]))
        self._import_label = label or f"匯入 {path.name}"
        self._validate()
        self._render_all()
        if not self.issues:
            self._go_confirm()

    def _restore(self):
        files = self.backend.backups()
        if not files:
            self._info("目前沒有備份。")
            return
        labels = []
        for f in files:
            stamp = f.name.rsplit(".", 1)[-1]
            try:
                labels.append(datetime.strptime(stamp, "%Y%m%d-%H%M%S-%f").strftime("%Y-%m-%d %H:%M:%S"))
            except ValueError:
                labels.append(f.name)
        choice, ok = QInputDialog.getItem(self, "從備份還原", "選擇備份（最近 20 份）：", labels, 0, False)
        if ok:
            self.import_file(files[labels.index(choice)], label=f"從備份還原 {choice}")

    def _download(self):
        from .main_window import detect_data_dir  # 起始目錄：有隨身碟→檢測數據，否則家目錄（EXP-06、UPL-03）
        defn = lan.definition_from(self.original.values(), self.names_original)
        path = pick_path(self, "下載目前設定", str(detect_data_dir() / "dl-en1.json"), mode="save",
                         name_filter="DL-EN1 定義檔 (*.json)")
        if not path:
            return
        try:
            Path(path).write_text(definition.dumps(defn), encoding="utf-8")
        except OSError as exc:
            self._warn(f"無法寫入檔案：{exc}")
            return
        self.toast.show_text(f"已下載目前設定：{path}")

    # ---------------------------------------------------------------- 確認儲存

    def _go_confirm(self):
        if self.read_only:
            self._warn("無法連線資料庫，暫時無法儲存。")
            return
        bad = self._problems()
        if bad:
            self._show_first_problem()
            lines = "\n".join("・" + i.text() for i in bad[:8])
            more = f"\n…另有 {len(bad) - 8} 項" if len(bad) > 8 else ""
            self._warn(f"設定有 {len(bad)} 項錯誤，請修正後再儲存：\n{lines}{more}")
            return
        self.preview = lan.diff(self.original.values(), self._devices(),
                                old_names=self.names_original, new_names=self.names)
        self._render_confirm()
        self.pages.setCurrentIndex(2)

    def _back_to_edit(self):
        self.pages.setCurrentIndex(1)
        self._render_all()

    def _render_confirm(self):
        lay = self.confirm_lay
        while lay.count():
            w = lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        p = self.preview
        lay.addWidget(_label("確認儲存", "h2"))
        if p.empty:
            lay.addWidget(_label("沒有任何變更。", "label"))
        for item in p.items:
            lines = "".join(
                (f'<br><span style="background:{C["ng-soft"]};color:{C["ng"]};font-weight:700">'
                 f'&nbsp;{html.escape(t)}&nbsp;</span>' if hot else f"<br>{html.escape(t)}")
                for t, hot in item.lines)
            box = QLabel(f'<b>【{item.tag}】{html.escape(item.title)}</b>{lines}')
            box.setTextFormat(Qt.RichText)
            box.setWordWrap(True)
            box.setStyleSheet(f"background:{C['panel-2']};border:1px solid {C['line']};border-radius:6px;"
                              f"padding:10px 14px;font-size:15px;")
            lay.addWidget(box)
        impacts = []
        conflicts = [i.text() for i in self._ip_warnings()]
        if conflicts:
            impacts.append(("下列 IP 可能已被其他設備使用（在線或曾經使用），儲存後可能發生 IP 衝突或拿不到 IP：", conflicts))
        if p.reset:
            impacts.append(("請按住下列 DL-EN1 上的 RST 鍵 3 秒重設，才會取得新 IP：", p.reset))
        if p.power_cycle:
            impacts.append(("下列設備須重新連線或重新上電，才會取得新 IP：", p.power_cycle))
        if p.no_standard:
            impacts.append(("下列探頭尚未設定允收標準，量測時將顯示設備異常：", p.no_standard))
        if p.paused_points:
            impacts.append(("下列量測點改為維修中，主畫面保留但不量測：", p.paused_points))
        if p.removed_points:
            impacts.append(("下列量測點將從主畫面移除：", p.removed_points))
        if impacts:
            text = "<br>".join(f"<b>{h}</b><br>" + "、".join(html.escape(x) for x in items)
                               for h, items in impacts)
            box = QLabel(text)
            box.setTextFormat(Qt.RichText)
            box.setWordWrap(True)
            box.setStyleSheet(f"background:{C['ng-soft']};color:{C['ng']};border:2px solid {C['ng']};"
                              f"border-radius:6px;padding:10px 14px;font-size:15px;")
            lay.addWidget(box)
        if self.pending_serial:
            note = _label(f"畫面上編號 {self.pending_serial} 的量測結果會先寫入資料庫，再套用設定。", None, True)
            note.setStyleSheet(f"background:{C['panel']};border:1px solid {C['line']};padding:10px 12px;font-size:15px;")
            lay.addWidget(note)
        lay.addStretch()
        self.btn_commit.setEnabled(not p.empty and not self.read_only)

    def _commit(self):
        """先寫入畫面上未寫入的結果（UPL-02）→ 寫入資料庫、產生檔案、重新啟動 dnsmasq；失敗全部還原。"""
        if self.preview is None or self.preview.empty:
            return
        if self.before_save:
            try:
                self.before_save()
            except Exception as exc:
                log.exception("儲存設定前寫入量測結果失敗")
                self._warn(f"畫面上的量測結果寫入失敗，未套用設定：{exc}")
                return
            self.pending_serial = None
        summary = getattr(self, "_import_label", "") or self.preview.summary()
        for key, old, new in self.preview.replaced:
            log.info("替換 DL-EN1 key=%s 舊 MAC=%s 新 MAC=%s", key, old, new)
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            names = self.names if self.names != self.names_original else None  # 名稱有變更才寫入（POS-03）
            result = self.backend.apply(list(self.original.values()), self._devices(),
                                        summary=f"{summary}（{self.preview.summary()}）", names=names)
        except Exception as exc:
            QGuiApplication.restoreOverrideCursor()
            self._warn(f"套用失敗，資料庫與檔案已還原，現場維持原設定。\n\n原因：{exc}")
            return
        QGuiApplication.restoreOverrideCursor()
        self.original = {m: d.copy() for m, d in self.work.items()}
        self.names_original = self.names
        self.saved.emit(result, self.preview)
        self.accept()

    # ================================================================ 關閉

    def reject(self):
        if self.pages.currentIndex() > 0 and self.is_dirty():
            if not self._ask("有尚未儲存的變更，確定要關閉並放棄這些變更嗎？"):
                return
        super().reject()

    # 以下可在測試中替換
    def _ask(self, text: str) -> bool:
        return show_message(self, text, buttons=("取消", "確定"), primary=1, kind="ask") == 1

    def _warn(self, text: str):
        show_message(self, text, kind="warn")

    def _confirm_delete(self, text: str) -> bool:
        return show_message(self, text, title="刪除設備", buttons=("取消", "刪除"), primary=0, kind="warn") == 1

    def _info(self, text: str):
        show_message(self, text)
