"""App 的服務層：設定檔、資料庫、定義檔、dnsmasq 與探索，供畫面使用（3.10 DSC、DSC-06、DSC-07）。

啟動順序（DSC-07-G1）：依資料庫產生定義檔與 BOOTP 主機對應 → 啟動 dnsmasq 與 ARP 監聽 → 探索開始記錄。
畫面只透過本類別存取資料；背景執行緒的事件以 Qt signal 轉回畫面執行緒。
"""

from __future__ import annotations

import ipaddress
import logging
import threading

from PySide6.QtCore import QObject, QTimer, Signal

from . import arpwatch, bootp_watch, lan, netinfo, positions, sync
from .config import Config
from .discovery import Recorder, RequestParser
from .dnsmasq import DnsmasqService
from .store import StoreError

log = logging.getLogger(__name__)
dnsmasq_log = logging.getLogger("dnsmasq")


class Backend(QObject):
    devices_seen = Signal(list)        # 探索事件已寫入資料庫（list[SeenEvent]）
    bootp_state = Signal(bool, str)    # dnsmasq 執行中？、原因（DSC-07「BOOTP 服務停止」）
    db_state = Signal(bool)            # 探索寫入資料庫是否正常（DSC-05）
    bootp_refusals = Signal()          # 使用中／維修中設備的 BOOTP 拒絕狀態有變更（DSC-23）
    active_part_changed = Signal()     # 生效料號切換（PNO-02）：主畫面更新 badge 與版面

    def __init__(self, cfg: Config, store, files: sync.Files, dnsmasq_cmd=None, *,
                 simulate: bool = False, equip_net: ipaddress.IPv4Interface | None = None,
                 probe=None, arp_cmd=None):
        super().__init__()
        self.cfg, self.store, self.files = cfg, store, files
        self.simulate = simulate
        self._equip_net = equip_net
        self._probe = probe or netinfo.probe
        self.startup_result: sync.StartupResult | None = None
        self.definition: dict = {"version": 1, "dl_en1": []}   # 連線用（只含使用中）；已套生效料號 overlay
        self.layout: dict = self.definition                    # 主畫面版面（使用中 ＋ 維修中）；已套生效料號 overlay
        self._base_definition = self.definition                # 手動設定基準（未套料號），供切回手動還原
        self._base_layout = self.layout
        self.active_part: str = ""                             # 生效料號（PNO-02）；"" 為手動設定模式
        self._active_positions: list | None = None
        self.names = positions.Names.default()                 # 排名稱與點名稱（POS-03）
        self.bootp_ok = True
        self.bootp_reason = ""
        self._db_ok = True
        self._parser = RequestParser(cfg.equip_if)
        self._recorder = Recorder(store, self._recorded, on_db_state=self.mark_db)
        cmd = None if simulate else dnsmasq_cmd  # 模擬模式不啟動 dnsmasq（DSC-07-A6）
        self.dnsmasq = DnsmasqService(cmd, self._on_line, self._on_dnsmasq_state)
        # DSC-19：已有 IP 的設備上電只送 ARP 位址偵測封包；監聽程式結束後自動重新啟動，不需清除殘留
        # （App 結束後它在下一個封包寫入失敗時自行結束）
        self.arpwatch = DnsmasqService(None if simulate else arp_cmd, self._on_arp_line, None,
                                       restart_delay=30.0, name="ARP 監聽", stop_command=None,
                                       clear_old=False)
        self._cache: list[lan.LanDevice] = []
        # DSC-23：BOOTP 拒絕配發的狀態（只在記憶體中，App 重新啟動後歸零）；逾時與連線後的確認每 5 秒檢查
        self.bootp_watch = bootp_watch.BootpWatch(interface=cfg.equip_if)
        self._bootp_timer = QTimer(self)
        self._bootp_timer.setInterval(5000)
        self._bootp_timer.timeout.connect(self._bootp_tick)

    # ------------------------------------------------------------ 生命週期

    def start(self) -> sync.StartupResult:
        # 設備網段（DSC-08）：取自設備網卡目前的位址與遮罩，用來判斷 IP 是否有效（DSC-19、DSC-20）
        if self._equip_net is not None:
            net = self._equip_net
            log.info("設備網段 %s（啟動參數指定）", net.network)
        elif (net := netinfo.interface_address(self.cfg.equip_if)) is not None:
            log.info("設備網段 %s（取自設備網卡 %s 的位址 %s）", net.network, self.cfg.equip_if, net)
        else:
            net = self.cfg.fallback_net
            log.warning("設備網卡 %s 沒有 IPv4 位址，設備網段改用設定檔的 %s", self.cfg.equip_if, net.network)
        r = sync.startup(self.store, self.files, net)
        self.startup_result = r
        self._base_definition, self._base_layout = r.definition, r.layout
        self.names = r.names or positions.Names.default()
        self._db_ok = r.db_ok
        if r.devices is not None:
            self._cache = r.devices
        self._load_active_part()      # PNO-02：重開機後記住生效料號
        self._refresh_effective()
        self._watch_layout()
        if not self.simulate:
            self._recorder.start()
            self._bootp_timer.start()
        self.dnsmasq.start()
        self.arpwatch.start()
        return r

    def shutdown(self):
        self.dnsmasq.stop()
        self.arpwatch.stop()
        if not self.simulate:
            self._recorder.stop()

    # ------------------------------------------------------------ 探索

    def _on_line(self, line: str):
        dnsmasq_log.info("%s", line)
        if self.bootp_watch.feed(line):
            self.bootp_refusals.emit()
        events = self._parser.feed(line)
        if events:
            self._recorder.put(events)

    def _on_arp_line(self, line: str):
        events = arpwatch.feed(line)
        if events:
            e = events[0]
            log.info("ARP 位址偵測：%s 使用 %s", e.mac, e.ip)
            if self.bootp_watch.arp(e.mac, e.ip):  # DSC-23：被拒之後 ARP 顯示使用設定的 IP 即恢復，不等資料庫寫入
                self.bootp_refusals.emit()
            self._recorder.put(events)
        elif not line.startswith("ARP "):
            log.info("ARP 監聽：%s", line)

    def _bootp_tick(self):
        if self.bootp_watch.tick():
            self.bootp_refusals.emit()

    def _watch_layout(self):
        """DSC-23：只追蹤主畫面版面中的設備（使用中與維修中）。"""
        watched = {}
        for d in self.layout.get("dl_en1", []):
            try:
                mac = lan.normalize_mac(d.get("mac", ""))
            except ValueError:
                continue
            watched[mac] = bootp_watch.Watched(positions.device_label(d.get("key"), d.get("name")),
                                               d.get("ipv4"), bool(d.get("maint")))
        self.bootp_watch.watch(watched)

    def _recorded(self, events):
        self.devices_seen.emit(events)

    def _on_dnsmasq_state(self, running: bool, reason: str):
        self.bootp_ok = running or not reason
        self.bootp_reason = reason
        self.bootp_state.emit(running, reason)

    # ------------------------------------------------------------ 設備

    def equip_net(self) -> ipaddress.IPv4Interface:
        """DSC-08：設備網卡目前位址；沒有位址時用 site.conf 的 PC_IP／NET_PREFIX。"""
        if self._equip_net is not None:
            return self._equip_net
        return netinfo.equipment_network(self.cfg.equip_if, self.cfg.fallback_net)

    def load_devices(self) -> list[lan.LanDevice]:
        """讀取 lan_device；無法連線時拋出 StoreError。"""
        devices = self.store.load()
        self._cache = devices
        return devices

    def cached_devices(self) -> list[lan.LanDevice]:
        """資料庫無法連線時：上次讀到的資料 ＋ 尚未寫入的探索事件（DSC-05-G1）。"""
        out = {d.mac: d.copy() for d in self._cache}
        for e in self._recorder.pending():
            d = out.setdefault(e.mac, lan.LanDevice(mac=e.mac, first_seen=e.at))
            if e.count:
                d.last_seen, d.last_request = e.at, e.kind
                d.seen_count += e.count
            d.hostname = e.hostname or d.hostname
            d.seen_ip = e.ip or d.seen_ip
        return list(out.values())

    def set_hidden(self, mac: str, hidden: bool):
        self.store.set_hidden(mac, hidden)

    def record_calibration(self, rec: dict) -> bool:
        """CAL-08：寫入校準紀錄；資料庫無法寫入時記錄日誌，不影響校準流程。"""
        try:
            self.store.write_calibration(rec)
            return True
        except (StoreError, AttributeError) as exc:
            log.error("校準紀錄無法寫入資料庫：%s；內容=%s", exc, rec)
            return False

    def apply(self, old, new, summary: str = "", deleted=(), names: positions.Names | None = None) -> sync.ApplyResult:
        """names：排名稱與點名稱有變更時才傳入（POS-03）；None 表示不變。"""
        restart = self.dnsmasq.restart if self.dnsmasq.command else None
        result = sync.apply(self.store, self.files, self.equip_net(), old, new, restart, summary, deleted, names)
        self._base_definition, self._base_layout = result.definition, result.layout
        self.names = result.names or self.names
        self._cache = list(new)
        self._refresh_effective()     # 設定變更後重套生效料號 overlay（PNO）
        self._watch_layout()
        self.bootp_refusals.emit()
        return result

    def load_names(self) -> positions.Names:
        """排名稱與點名稱；資料庫無法連線時沿用上次讀到的（啟動時取自定義檔，DSC-06）。"""
        try:
            self.names = self.store.load_names()
        except (StoreError, AttributeError) as exc:
            log.warning("無法讀取排名稱與點名稱，沿用上次的：%s", exc)
        return self.names

    def probe(self, ip: str, own_mac: str | None = None) -> netinfo.ProbeResult:
        """IP 佔用探測（阻斷約 1 秒；由畫面在背景執行緒呼叫，DSC-10-A3）。"""
        return self._probe(ip, self.cfg.equip_if, own_mac)

    def probe_async(self, ip: str, own_mac: str | None, callback):
        threading.Thread(target=lambda: callback(self.probe(ip, own_mac)), daemon=True,
                         name="ip-probe").start()

    # ------------------------------------------------------------ 其他

    def check_password(self, password: str) -> bool:
        return self.cfg.check_password(password)

    def standards(self) -> dict:
        """JDG-06：依目前定義檔各探頭的允許誤差（取代 config.toml 的 [standards]）；已含生效料號 overlay（PNO）。"""
        return lan.standards(self.definition)

    # ------------------------------------------------------------ 允收料號（PNO-02）

    def _load_active_part(self) -> None:
        """啟動時讀回生效料號（PNO-02，重開機後記住）；讀取失敗時退回手動模式。"""
        try:
            name = self.store.get_state("active_part") or ""
            positions = self.store.load_part(name) if name else None
        except (StoreError, AttributeError) as exc:
            log.warning("無法讀取生效料號狀態，改為手動設定模式：%s", exc)
            name, positions = "", None
        if name and not positions:          # 料號已被刪除或無法讀取 → 退回手動
            log.warning("生效料號「%s」無資料，改為手動設定模式", name)
            name, positions = "", None
        self.active_part, self._active_positions = name, positions

    def _refresh_effective(self) -> None:
        """依生效料號重算 self.definition/self.layout（PNO overlay）；手動模式用手動基準。"""
        if self.active_part and self._active_positions and self._cache:
            from . import partno
            self.definition, self.layout = partno.effective_views(
                self._cache, self.names, self._active_positions)
        else:
            self.definition, self.layout = self._base_definition, self._base_layout

    def set_active_part(self, name: str) -> None:
        """PNO-02：切換生效料號（name="" 為手動設定模式），持久化並重算有效定義與版面。
        呼叫端須先以 partno.missing_positions 通過子集檢查（PNO-03）。切換後發出 active_part_changed。"""
        name = name or ""
        self.store.set_state("active_part", name)       # 持久化（StoreError 由呼叫端處理，含升級提示）
        self.active_part = name
        self._active_positions = self.store.load_part(name) if name else None
        self._refresh_effective()
        self._watch_layout()
        self.active_part_changed.emit()

    def backups(self):
        return sync.backups(self.files)

    def read_definition(self, path):
        return sync.read_definition_file(path, self.equip_net())

    @property
    def db_ok(self) -> bool:
        return self._db_ok

    def mark_db(self, ok: bool):
        if ok != self._db_ok:
            self._db_ok = ok
            self.db_state.emit(ok)


__all__ = ["Backend", "StoreError"]
