"""共用小元件：提示訊息（5.9）、背景遮罩、指示點（5.7）。"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QPropertyAnimation, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPushButton,
    QVBoxLayout, QWidget,
)

from .theme import C


class Toast(QLabel):
    """畫面底部置中、距底 24px；淡入 0.2 秒，顯示 3.2 秒後淡出（5.9、第 7 節）。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("toast")
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignCenter)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._fx = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._fx)
        self._anim = QPropertyAnimation(self._fx, b"opacity", self)
        self._timer = QTimer(self, singleShot=True, timeout=self._fade_out)
        self.hide()
        self.history: list[str] = []

    def show_text(self, text: str, ms: int = 3200):
        self.history.append(text)
        self.setText(text)
        parent = self.parentWidget()
        self.setMaximumWidth(int(parent.width() * 0.8))
        self.adjustSize()
        self.move((parent.width() - self.width()) // 2, parent.height() - self.height() - 24)
        self.raise_()
        self.show()
        self._anim.stop()
        self._anim.setDuration(200)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()
        self._timer.start(ms)

    def _fade_out(self):
        self._anim.stop()
        self._anim.setDuration(300)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.setEasingCurve(QEasingCurve.InQuad)
        self._anim.finished.connect(self.hide, Qt.SingleShotConnection)
        self._anim.start()


class Backdrop(QWidget):
    """對話框背景遮罩：黑色 45%（5.8、5.10），並把對話框置於主畫面中央（UI-09）。

    對話框嵌入遮罩內，不另開視窗：Wayland 不允許程式指定視窗位置，嵌入後在任何桌面環境都能精確置中；
    對話框改變大小（例如設備設定切換步驟）或主畫面改變大小時重新置中。遮罩擋住主畫面的點擊。
    """

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._dialog: QWidget | None = None
        self.hide()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, int(255 * 0.45)))

    def cover(self):
        self.setGeometry(QRect(0, 0, self.parentWidget().width(), self.parentWidget().height()))
        self.raise_()
        self.show()
        self.center()

    def host(self, dialog: QWidget):
        """嵌入對話框並置中；對話框可提供 fit() 依可用空間調整大小。"""
        self._dialog = dialog
        dialog.setParent(self, Qt.Widget)
        dialog.installEventFilter(self)
        self.cover()
        if hasattr(dialog, "fit"):
            dialog.fit()
        else:
            dialog.adjustSize()
        self.center()

    def release(self):
        if self._dialog is not None:
            self._dialog.removeEventFilter(self)
            self._dialog = None
        self.hide()

    def center(self):
        d = self._dialog
        if d is not None:
            w, h = min(d.width(), self.width()), min(d.height(), self.height())
            if (w, h) != (d.width(), d.height()):
                d.resize(w, h)
            d.move((self.width() - w) // 2, (self.height() - h) // 2)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._dialog is not None and hasattr(self._dialog, "fit"):
            self._dialog.fit()
        self.center()

    def eventFilter(self, obj, event):
        if obj is self._dialog and event.type() == QEvent.Resize:
            self.center()
        return False


class Dot(QWidget):
    """12px 圓點：go 正常、ng 異常、stale 未知、閃爍為偵測中（5.7）。"""

    def __init__(self, color: str = "stale", size: int = 12, parent=None):
        super().__init__(parent)
        self._color = color
        self._on = True
        self.setFixedSize(size, size)
        self._blink = QTimer(self, interval=500, timeout=self._toggle)

    def set_color(self, color: str, blink: bool = False):
        self._color = color
        self._on = True
        self._blink.start() if blink else self._blink.stop()
        self.update()

    def _toggle(self):
        self._on = not self._on
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c = QColor(C[self._color])
        c.setAlphaF(1.0 if self._on else 0.2)
        p.setBrush(c)
        p.setPen(Qt.NoPen)
        p.drawEllipse(self.rect())


class MessageDialog(QDialog):
    """確認、警告訊息框：與其他對話框相同，嵌入遮罩並置於主畫面中央（UI-09）。"""

    def __init__(self, title: str, text: str, buttons: tuple[str, ...], primary: int, kind: str = "info"):
        super().__init__(None, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName("message")
        border = {"warn": C["ng"], "ask": C["ink-2"]}.get(kind, C["line"])
        self.setStyleSheet(f"#message {{ background:{C['panel']}; border:2px solid {border}; border-radius:8px; }}")
        self.setFixedWidth(520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(14)
        head = QLabel(title)
        head.setObjectName("h1")
        if kind == "warn":
            head.setStyleSheet(f"color:{C['ng']}")
        lay.addWidget(head)
        body = QLabel(text)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setStyleSheet("font-size:16px; line-height:150%;")
        lay.addWidget(body)
        row = QHBoxLayout()
        row.addStretch()
        self.buttons = []
        for i, t in enumerate(buttons):
            b = QPushButton(t)
            if i == primary:
                b.setProperty("kind", "primary")
                b.setDefault(True)
            b.setMinimumWidth(110)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=i: self.done(i + 1))
            row.addWidget(b)
            self.buttons.append(b)
        lay.addLayout(row)


def show_message(origin: QWidget, text: str, *, title: str = "設備設定", buttons=("確定",), primary: int = -1,
                 kind: str = "info") -> int:
    """在主畫面中央顯示訊息框，回傳按下的按鍵索引；按 Esc 或關閉回傳 -1。"""
    win = origin.window()
    host = win.centralWidget() if isinstance(win, QMainWindow) else win
    backdrop = Backdrop(host)
    dlg = MessageDialog(title, text, tuple(buttons), primary if primary >= 0 else len(buttons) - 1, kind)
    backdrop.host(dlg)
    try:
        return dlg.exec() - 1
    finally:
        backdrop.release()
        backdrop.deleteLater()


class TextInputDialog(QDialog):
    """文字輸入框：與訊息框相同，嵌入遮罩並置於主畫面中央（UI-09）。Enter 確定、Esc 取消。"""

    def __init__(self, title: str, label: str, text: str = "", placeholder: str = ""):
        super().__init__(None, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName("message")
        self.setStyleSheet(f"#message {{ background:{C['panel']}; border:2px solid {C['ink-2']}; border-radius:8px; }}")
        self.setFixedWidth(520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(14)
        head = QLabel(title)
        head.setObjectName("h1")
        lay.addWidget(head)
        lay.addWidget(QLabel(label))
        self.edit = QLineEdit(text)
        self.edit.setPlaceholderText(placeholder)
        self.edit.setMinimumHeight(34)
        self.edit.returnPressed.connect(lambda: self.done(2))
        lay.addWidget(self.edit)
        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton("取消")
        ok = QPushButton("確定")
        ok.setProperty("kind", "primary")
        ok.setDefault(True)
        for b, r in ((cancel, 1), (ok, 2)):
            b.setMinimumWidth(110)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, r=r: self.done(r))
            row.addWidget(b)
        lay.addLayout(row)
        self.edit.setFocus()


def ask_text(origin: QWidget, label: str, *, title: str = "設備設定", text: str = "",
             placeholder: str = "") -> str | None:
    """在主畫面中央顯示文字輸入框，回傳輸入字串（已去頭尾空白）；取消或留空回傳 None。"""
    win = origin.window()
    host = win.centralWidget() if isinstance(win, QMainWindow) else win
    backdrop = Backdrop(host)
    dlg = TextInputDialog(title, label, text, placeholder)
    backdrop.host(dlg)
    try:
        if dlg.exec() != 2:
            return None
        value = dlg.edit.text().strip()
        return value or None
    finally:
        backdrop.release()
        backdrop.deleteLater()


def pick_path(parent: QWidget, title: str, start: str, *, mode: str = "open", name_filter: str = "") -> str | None:
    """選檔／存檔／選資料夾（mode："open"、"save"、"dir"）；取消回傳 None。

    不用系統（GTK／portal）視窗：App 全螢幕時系統視窗會被擋在後面，看不到也關不掉，整個 App 像卡住
    （2026-10-07 實測）。改用 Qt 內建視窗，並與其他對話框一樣嵌入遮罩置於畫面中央（UI-09）。
    """
    win = parent.window()
    host = win.centralWidget() if isinstance(win, QMainWindow) else win
    backdrop = Backdrop(host)
    dlg = QFileDialog(None, title, start)
    dlg.setOption(QFileDialog.DontUseNativeDialog, True)
    if mode == "dir":
        dlg.setFileMode(QFileDialog.Directory)
        dlg.setOption(QFileDialog.ShowDirsOnly, True)
    elif mode == "save":
        dlg.setAcceptMode(QFileDialog.AcceptSave)
        dlg.setFileMode(QFileDialog.AnyFile)
    else:
        dlg.setFileMode(QFileDialog.ExistingFile)
    if name_filter:
        dlg.setNameFilter(name_filter)
    # fit()：遮罩會呼叫它依可用空間定大小（沒有它會被 adjustSize 縮成最小）
    dlg.fit = lambda d=dlg, b=backdrop: d.resize(max(560, min(900, b.width() - 48)),
                                                 max(380, min(620, b.height() - 48)))
    backdrop.host(dlg)
    try:
        if dlg.exec() != QDialog.Accepted or not dlg.selectedFiles():
            return None
        return dlg.selectedFiles()[0]
    finally:
        backdrop.release()
        backdrop.deleteLater()
