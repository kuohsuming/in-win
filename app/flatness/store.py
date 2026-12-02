"""資料表 lan_device 的讀寫（DSC-01、DSC-05、DSC-12、DSC-13）。

MySQLStore 為正式實作；MemoryStore 供測試與無資料庫的開發使用，行為相同。
App 帳號只有 SELECT、INSERT、UPDATE（INS-05），因此這裡沒有刪除。

每次操作各自建立連線：探索執行緒與畫面同時使用時不共用連線，資料庫重新啟動後也不需重連邏輯。
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .lan import UNCLASSIFIED, LanDevice
from .positions import Names

log = logging.getLogger(__name__)


class StoreError(RuntimeError):
    """資料庫無法連線或寫入失敗。"""


@dataclass
class SeenEvent:
    """探索到的一個請求封包（DSC-01、DSC-19）；count 為 0 表示只補主機名稱或廠商識別。"""
    mac: str
    kind: str                    # "BOOTP"、"DHCP" 或 "ARP"（位址偵測封包）
    at: datetime
    hostname: str | None = None
    vendor_class: str | None = None
    count: int = 1
    ip: str | None = None        # ARP：設備實際使用的 IP（DSC-19）


def read_env(path: Path) -> dict:
    """讀取 db.env（KEY=VALUE，每行一項）。"""
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class MemoryStore:
    """記憶體內的 lan_device；available=False 模擬資料庫無法連線。"""

    def __init__(self, devices=()):
        self._rows = {d.mac: d.copy() for d in devices}
        self._lock = threading.RLock()
        self.available = True
        self.inspections: dict[str, tuple[dict, list[dict]]] = {}  # serial → (主檔, 明細)
        self.calibrations: list[dict] = []
        self.names: Names | None = None  # plate_position_name（POS-03）；None 表示沒有資料
        self.parts: dict[str, list[dict]] = {}  # part_tolerance（PNO-01）：料號 → 位置上下限
        self.state: dict[str, str] = {}         # station_state（PNO-02）：key-value（如 active_part）

    def _check(self):
        if not self.available:
            raise StoreError("無法連線資料庫（測試）")

    def load(self) -> list[LanDevice]:
        with self._lock:
            self._check()
            return [d.copy() for d in self._rows.values()]

    def load_names(self) -> Names:
        """排名稱與點名稱（POS-03）；沒有資料時為預設名稱（POS-09）。"""
        with self._lock:
            self._check()
            return self.names or Names.default()

    def record(self, events) -> None:
        with self._lock:
            self._check()
            for e in events:
                d = self._rows.get(e.mac)
                if d is None:
                    d = self._rows[e.mac] = LanDevice(mac=e.mac, updated_at=e.at)
                if e.count:
                    d.first_seen = d.first_seen or e.at
                    d.last_seen = max(d.last_seen or e.at, e.at)
                    d.seen_count += e.count
                    d.last_request = e.kind
                    if d.status == UNCLASSIFIED:  # DSC-13：不明設備再次出現時自動取消隱藏
                        d.hidden, d.hidden_at = False, None
                d.hostname = e.hostname or d.hostname
                d.vendor_class = e.vendor_class or d.vendor_class
                d.seen_ip = e.ip or d.seen_ip

    def write_inspection(self, head: dict, points: list[dict]) -> bool:
        with self._lock:
            self._check()
            if head["serial"] in self.inspections:
                return False
            self.inspections[head["serial"]] = (dict(head, written_at=datetime.now()), [dict(p) for p in points])
            return True

    def write_calibration(self, rec: dict) -> None:
        with self._lock:
            self._check()
            self.calibrations.append(dict(rec))

    def count_inspections(self, day) -> int:
        with self._lock:
            self._check()
            return sum(1 for h, _ in self.inspections.values() if h["measured_at"].date() == day)

    def read_inspections(self, day) -> list[dict]:
        with self._lock:
            self._check()
            return [{"head": dict(h), "points": [dict(p) for p in pts]}
                    for h, pts in self.inspections.values() if h["measured_at"].date() == day]

    def set_hidden(self, mac: str, hidden: bool) -> None:
        with self._lock:
            self._check()
            d = self._rows[mac]
            d.hidden, d.hidden_at = hidden, (datetime.now() if hidden else None)

    # 允收料號（PNO-01、PNO-04、PNO-06）
    def list_parts(self) -> list[str]:
        with self._lock:
            self._check()
            return sorted(self.parts, key=str)

    def load_part(self, name: str) -> list[dict] | None:
        with self._lock:
            self._check()
            p = self.parts.get(name)
            return [dict(x) for x in p] if p is not None else None

    def load_all_parts(self) -> dict[str, list[dict]]:
        with self._lock:
            self._check()
            return {n: [dict(x) for x in p] for n, p in self.parts.items()}

    def part_exists(self, name: str) -> bool:
        with self._lock:
            self._check()
            return name in self.parts

    def save_parts(self, mapping: dict) -> int:
        """upsert 料號（PNO-04 儲存／另存、PNO-06 匯入）；不刪除未列料號。回傳寫入筆數。"""
        with self._lock:
            self._check()
            for name, positions in mapping.items():
                self.parts[name] = [dict(x) for x in positions]
            return len(mapping)

    def delete_part(self, name: str) -> bool:
        """刪除料號（PNO-04）；回傳是否真的刪到。"""
        with self._lock:
            self._check()
            return self.parts.pop(name, None) is not None

    # 機台狀態（PNO-02）
    def get_state(self, key: str) -> str | None:
        with self._lock:
            self._check()
            return self.state.get(key)

    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            self._check()
            self.state[key] = value

    @contextlib.contextmanager
    def transaction(self):
        """寫入設定；區塊內拋出例外時全部還原（DSC-03、UPL-08）。"""
        with self._lock:
            self._check()
            snapshot = {m: d.copy() for m, d in self._rows.items()}
            names = self.names
            tx = _MemoryTx(self._rows, self)
            try:
                yield tx
            except BaseException:
                self._rows.clear()
                self._rows.update(snapshot)
                self.names = names
                raise


class _MemoryTx:
    def __init__(self, rows, store):
        self._rows = rows
        self._store = store

    def save_names(self, names: Names) -> None:
        self._store.names = names

    def save(self, old_devices, new_devices) -> int:
        old = {d.mac: d for d in old_devices}
        n = 0
        for d in new_devices:
            o = old.get(d.mac)
            if o is not None and o.settings() == d.settings():
                continue
            row = self._rows.get(d.mac)
            if row is None:
                row = self._rows[d.mac] = LanDevice(mac=d.mac)
            row.status, row.ipv4, row.config = d.status, d.ipv4 or None, copy.deepcopy(d.config)
            row.sort_order, row.hidden, row.hidden_at = d.sort_order, d.hidden, d.hidden_at
            row.updated_at = datetime.now()
            n += 1
        return n

    def delete(self, macs) -> int:
        """從 lan_device 刪除（DSC-18）；之後再出現時以不明設備重新建立。"""
        n = 0
        for mac in macs:
            n += self._rows.pop(mac, None) is not None
        return n


_COLUMNS = ("mac, status, first_seen, last_seen, seen_count, last_request, hostname, vendor_class, "
            "seen_ip, ipv4, dl_en1_config, sort_order, hidden, hidden_at, updated_at")


class MySQLStore:
    """MySQL 的 lan_device（3.10 資料表）。"""

    def __init__(self, *, database: str, user: str, password: str,
                 host: str = "localhost", port: int = 3306, unix_socket: str | None = None,
                 connect_timeout: int = 3):
        self._args = dict(database=database, user=user, password=password, host=host, port=port,
                          unix_socket=unix_socket, connect_timeout=connect_timeout,
                          read_timeout=10, write_timeout=10, charset="utf8mb4", autocommit=False)

    @classmethod
    def from_env(cls, path: Path) -> "MySQLStore":
        env = read_env(path)
        return cls(database=env.get("DB_NAME", "flatness"), user=env.get("DB_USER", "flatness_app"),
                   password=env.get("DB_PASS", ""), host=env.get("DB_HOST", "localhost"),
                   port=int(env.get("DB_PORT", "3306")), unix_socket=env.get("DB_SOCKET") or None)

    def _connect(self):
        import pymysql
        try:
            return pymysql.connect(**self._args)
        except pymysql.MySQLError as exc:
            raise StoreError(f"無法連線資料庫：{exc}") from exc

    @contextlib.contextmanager
    def _cursor(self):
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise StoreError(f"資料庫操作失敗：{exc}") from exc
        finally:
            conn.close()

    @staticmethod
    def _row(r) -> LanDevice:
        (mac, status, first, last, count, req, host, vendor, seen_ip, ip, cfg, order, hidden, hidden_at, upd) = r
        return LanDevice(mac=mac, status=status, first_seen=first, last_seen=last, seen_count=count,
                         last_request=req, hostname=host, vendor_class=vendor, seen_ip=seen_ip, ipv4=ip,
                         config=json.loads(cfg) if cfg else None, sort_order=order,
                         hidden=bool(hidden), hidden_at=hidden_at, updated_at=upd)

    def load(self) -> list[LanDevice]:
        with self._cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM lan_device")
            return [self._row(r) for r in cur.fetchall()]

    def load_names(self) -> Names:
        """排名稱與點名稱（POS-03）；沒有資料時為預設名稱（POS-09）。

        資料表尚未建立（升級後還沒執行 sql/in-win.sql，MySQL 1146）時記入日誌並回傳預設名稱，
        不當作資料庫無法連線（PROPOSAL §8 升級順序）。
        """
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT kind, seq, name FROM plate_position_name")
                rows = cur.fetchall()
        except pymysql.MySQLError as exc:
            if exc.args and exc.args[0] == 1146:
                log.warning("資料表 plate_position_name 不存在（請執行 sql/in-win.sql），排與點使用預設名稱")
                return Names.default()
            raise StoreError(f"資料庫操作失敗：{exc}") from exc
        finally:
            conn.close()
        d = Names.default()
        got = {"row": list(d.rows), "point": list(d.points)}
        for kind, seq, name in rows:
            if kind in got and 1 <= seq <= len(got[kind]) and name:
                got[kind][seq - 1] = name
        return Names.from_json({"rows": got["row"], "points": got["point"]}, self._load_grid())

    def _load_grid(self) -> dict | None:
        """板子版面（POS-10）；沒有資料或資料表尚未建立（MySQL 1146）時為 None，即 5 × 5。"""
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT grid_rows, grid_points FROM plate_layout WHERE id = 1")
                row = cur.fetchone()
        except pymysql.MySQLError as exc:
            if exc.args and exc.args[0] == 1146:
                log.warning("資料表 plate_layout 不存在（請執行 sql/in-win.sql），板子版面使用 5 排 × 5 點")
                return None
            raise StoreError(f"資料庫操作失敗：{exc}") from exc
        finally:
            conn.close()
        return {"rows": row[0], "points": row[1]} if row else None

    def record(self, events) -> None:
        """新增或更新探索紀錄（DSC-01）；不更動 updated_at（那是設定的修改時間）。"""
        events = list(events)
        if not events:
            return
        with self._cursor() as cur:
            for e in events:
                if e.count:
                    cur.execute(
                        "INSERT INTO lan_device (mac, first_seen, last_seen, seen_count, last_request,"
                        " hostname, vendor_class, seen_ip, updated_at)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(3)) AS n"
                        " ON DUPLICATE KEY UPDATE"
                        "  first_seen = COALESCE(lan_device.first_seen, n.first_seen),"
                        "  last_seen = GREATEST(COALESCE(lan_device.last_seen, n.last_seen), n.last_seen),"
                        "  seen_count = lan_device.seen_count + n.seen_count,"
                        "  last_request = n.last_request,"
                        "  hostname = COALESCE(n.hostname, lan_device.hostname),"
                        "  vendor_class = COALESCE(n.vendor_class, lan_device.vendor_class),"
                        "  seen_ip = COALESCE(n.seen_ip, lan_device.seen_ip),"
                        "  hidden = IF(lan_device.status = 'unclassified', 0, lan_device.hidden),"
                        "  hidden_at = IF(lan_device.status = 'unclassified', NULL, lan_device.hidden_at)",
                        (e.mac, e.at, e.at, e.count, e.kind, e.hostname, e.vendor_class, e.ip))
                else:
                    cur.execute(
                        "INSERT INTO lan_device (mac, hostname, vendor_class, updated_at)"
                        " VALUES (%s, %s, %s, NOW(3)) AS n"
                        " ON DUPLICATE KEY UPDATE"
                        "  hostname = COALESCE(n.hostname, lan_device.hostname),"
                        "  vendor_class = COALESCE(n.vendor_class, lan_device.vendor_class)",
                        (e.mac, e.hostname, e.vendor_class))

    def write_inspection(self, head: dict, points: list[dict]) -> bool:
        """DAT-02：主檔 1 筆與明細，同一交易寫入；寫入時間為資料庫時間。

        編號已存在時回傳 False 不寫入：補寫（DAT-04）時前一次其實已寫入成功，避免重複。
        """
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO inspection (serial, station_id, measured_at, written_at, judgment, reread_count)"
                    " VALUES (%s, %s, %s, NOW(3), %s, %s)",
                    (head["serial"], head["station_id"], head["measured_at"], head["judgment"], head["reread_count"]))
                cur.executemany(
                    "INSERT INTO inspection_point (serial, device_key, probe_id, device_name, probe_description,"
                    " measured_value, standard_value, lower_limit, upper_limit, judgment, raw_response,"
                    " error_text, device_mac, zero_offset, pos_row, pos_point, row_name)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [(head["serial"], p["device_key"], p["probe_id"], p["device_name"], p["probe_description"],
                      p["measured_value"], p["standard_value"], p["lower_limit"], p["upper_limit"], p["judgment"],
                      p["raw_response"], p["error_text"], p["device_mac"], p.get("zero_offset"),
                      p.get("pos_row"), p.get("pos_point"), p.get("row_name"))
                     for p in points])
            conn.commit()
            return True
        except pymysql.IntegrityError as exc:
            conn.rollback()
            if exc.args and exc.args[0] == 1062:  # 主鍵重複：已寫入
                return False
            raise StoreError(f"資料庫寫入失敗：{exc}") from exc
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise StoreError(f"資料庫寫入失敗：{exc}") from exc
        finally:
            conn.close()

    def write_calibration(self, rec: dict) -> None:
        """CAL-08：校準紀錄 1 筆。"""
        cols = ("calibrated_at", "station_id", "device_key", "probe_id", "device_mac", "samples", "mean", "sigma",
                "old_offset", "new_offset", "verify_mean", "verify_max_dev", "result", "reason", "adopted")
        with self._cursor() as cur:
            cur.execute(f"INSERT INTO calibration ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                        [int(rec[c]) if c == "adopted" else rec[c] for c in cols])

    def count_inspections(self, day) -> int:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM inspection WHERE measured_at >= %s AND measured_at < %s + INTERVAL 1 DAY",
                        (day, day))
            return cur.fetchone()[0]

    def read_inspections(self, day) -> list[dict]:
        """取出測試數據（EXP-03）：當日主檔與明細，格式同 results.to_record。"""
        def num(v):
            return None if v is None else float(v)
        with self._cursor() as cur:
            cur.execute("SELECT serial, station_id, measured_at, judgment, reread_count FROM inspection"
                        " WHERE measured_at >= %s AND measured_at < %s + INTERVAL 1 DAY ORDER BY measured_at",
                        (day, day))
            out = {r[0]: {"head": {"serial": r[0], "station_id": r[1], "measured_at": r[2], "judgment": r[3],
                                   "reread_count": r[4]}, "points": []} for r in cur.fetchall()}
            if out:
                cur.execute("SELECT p.serial, device_key, probe_id, device_name, probe_description, measured_value,"
                            " standard_value, lower_limit, upper_limit, p.judgment, raw_response, error_text,"
                            " device_mac, zero_offset, pos_row, pos_point, row_name"
                            " FROM inspection_point p JOIN inspection i USING (serial)"
                            " WHERE i.measured_at >= %s AND i.measured_at < %s + INTERVAL 1 DAY"
                            " ORDER BY p.serial, device_key, probe_id", (day, day))
                for r in cur.fetchall():
                    out[r[0]]["points"].append({
                        "device_key": r[1], "probe_id": r[2], "device_name": r[3], "probe_description": r[4],
                        "measured_value": num(r[5]), "standard_value": num(r[6]), "lower_limit": num(r[7]),
                        "upper_limit": num(r[8]), "judgment": r[9], "raw_response": r[10], "error_text": r[11],
                        "device_mac": r[12], "zero_offset": num(r[13]),
                        "pos_row": r[14], "pos_point": r[15], "row_name": r[16]})
            return list(out.values())

    def set_hidden(self, mac: str, hidden: bool) -> None:
        with self._cursor() as cur:
            cur.execute("UPDATE lan_device SET hidden = %s, hidden_at = IF(%s, NOW(3), NULL)"
                        " WHERE mac = %s", (int(hidden), int(hidden), mac))

    # 允收料號（PNO-01、PNO-04、PNO-06）、機台狀態（PNO-02）
    def _read_parts(self, sql, args=()):
        """查詢新表（part_tolerance／station_state）；資料表尚未建立（MySQL 1146，升級後還沒跑 sql/in-win.sql）時回傳 None。"""
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, args)
                return cur.fetchall()
        except pymysql.MySQLError as exc:
            if exc.args and exc.args[0] == 1146:
                log.warning("料號／機台狀態資料表不存在（請執行 sql/in-win.sql），暫無資料")
                return None
            raise StoreError(f"資料庫操作失敗：{exc}") from exc
        finally:
            conn.close()

    def list_parts(self) -> list[str]:
        rows = self._read_parts("SELECT part_no FROM part_tolerance ORDER BY part_no")
        return [r[0] for r in rows] if rows is not None else []

    def load_part(self, name: str) -> list[dict] | None:
        rows = self._read_parts("SELECT positions FROM part_tolerance WHERE part_no = %s", (name,))
        if not rows:
            return None
        return json.loads(rows[0][0]) if rows[0][0] else []

    def load_all_parts(self) -> dict[str, list[dict]]:
        rows = self._read_parts("SELECT part_no, positions FROM part_tolerance")
        return {r[0]: (json.loads(r[1]) if r[1] else []) for r in rows} if rows else {}

    def part_exists(self, name: str) -> bool:
        return bool(self._read_parts("SELECT 1 FROM part_tolerance WHERE part_no = %s", (name,)))

    def save_parts(self, mapping: dict) -> int:
        """upsert 料號（PNO-04 儲存／另存、PNO-06 匯入）；不刪除未列料號；資料表未建立時給升級提示。"""
        if not mapping:
            return 0
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO part_tolerance (part_no, positions, updated_at)"
                    " VALUES (%s, %s, NOW(3)) AS n"
                    " ON DUPLICATE KEY UPDATE positions = n.positions, updated_at = n.updated_at",
                    [(name, json.dumps(positions, ensure_ascii=False)) for name, positions in mapping.items()])
            conn.commit()
            return len(mapping)
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise StoreError(_write_error(exc)) from exc
        finally:
            conn.close()

    def delete_part(self, name: str) -> bool:
        """刪除料號（PNO-04）；回傳是否真的刪到。需要 part_tolerance 的 DELETE 權限（見 sql/in-win.sql）。"""
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                n = cur.execute("DELETE FROM part_tolerance WHERE part_no = %s", (name,))
            conn.commit()
            return bool(n)
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise StoreError(_write_error(exc)) from exc
        finally:
            conn.close()

    # 機台狀態（PNO-02）
    def get_state(self, key: str) -> str | None:
        rows = self._read_parts("SELECT v FROM station_state WHERE k = %s", (key,))
        return rows[0][0] if rows else None

    def set_state(self, key: str, value: str) -> None:
        import pymysql
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO station_state (k, v, updated_at) VALUES (%s, %s, NOW(3)) AS n"
                            " ON DUPLICATE KEY UPDATE v = n.v, updated_at = n.updated_at", (key, value))
            conn.commit()
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise StoreError(_write_error(exc)) from exc
        finally:
            conn.close()

    @contextlib.contextmanager
    def transaction(self):
        """寫入設定；區塊內拋出例外時 ROLLBACK（DSC-03、DSC-12、UPL-08）。"""
        import pymysql
        conn = self._connect()
        try:
            tx = _MySQLTx(conn)
            yield tx
            conn.commit()
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise StoreError(_write_error(exc)) from exc
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def _write_error(exc) -> str:
    """寫入失敗的說明：資料表不存在（MySQL 1146，升級後尚未執行 sql/in-win.sql）時說明處理方式。"""
    if exc.args and exc.args[0] == 1146:
        import re
        m = re.search(r"Table '[^.']*\.?([^']+)' doesn't exist", str(exc.args[-1]))
        table = m.group(1) if m else "新的資料表"
        return (f"資料庫還沒有升級（缺少資料表 {table}），這次的修改沒有儲存。"
                "請工程人員在終端機執行：cd ~/in-win 然後 sudo mysql < sql/in-win.sql"
                "（可重複執行，不會刪改資料），完成後再儲存一次。")
    return f"資料庫寫入失敗：{exc}"


class _MySQLTx:
    def __init__(self, conn):
        self._conn = conn

    def save_names(self, names: Names) -> None:
        """排名稱與點名稱（POS-03）全部 10 筆與板子版面（POS-10），與設備設定同一交易。"""
        rows = [("row", i + 1, n) for i, n in enumerate(names.rows)]
        rows += [("point", i + 1, n) for i, n in enumerate(names.points)]
        with self._conn.cursor() as cur:
            cur.executemany("INSERT INTO plate_position_name (kind, seq, name) VALUES (%s, %s, %s) AS n"
                            " ON DUPLICATE KEY UPDATE name = n.name", rows)
            cur.execute("INSERT INTO plate_layout (id, grid_rows, grid_points) VALUES (1, %s, %s) AS n"  # POS-10
                        " ON DUPLICATE KEY UPDATE grid_rows = n.grid_rows, grid_points = n.grid_points",
                        (names.grid_rows, names.grid_points))

    def save(self, old_devices, new_devices) -> int:
        """只寫入設定有變更的設備；整筆更新 dl_en1_config（DSC-12）。"""
        old = {d.mac: d for d in old_devices}
        n = 0
        with self._conn.cursor() as cur:
            for d in new_devices:
                o = old.get(d.mac)
                if o is not None and o.settings() == d.settings():
                    continue
                cfg = json.dumps(d.config, ensure_ascii=False) if d.config is not None else None
                cur.execute(
                    "INSERT INTO lan_device (mac, status, ipv4, dl_en1_config, sort_order, hidden,"
                    " hidden_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(3)) AS n"
                    " ON DUPLICATE KEY UPDATE status = n.status, ipv4 = n.ipv4,"
                    "  dl_en1_config = n.dl_en1_config, sort_order = n.sort_order, hidden = n.hidden,"
                    "  hidden_at = n.hidden_at, updated_at = n.updated_at",
                    (d.mac, d.status, d.ipv4 or None, cfg, d.sort_order, int(d.hidden), d.hidden_at))
                n += 1
        return n

    def delete(self, macs) -> int:
        """從 lan_device 刪除（DSC-18）；之後再出現時以不明設備重新建立。"""
        macs = list(macs)
        if not macs:
            return 0
        with self._conn.cursor() as cur:
            return cur.execute("DELETE FROM lan_device WHERE mac IN (" + ", ".join(["%s"] * len(macs)) + ")", macs)
