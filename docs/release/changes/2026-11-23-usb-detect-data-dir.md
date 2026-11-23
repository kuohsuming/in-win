# 2026-11-23 匯出／匯入預設資料夾跟隨已插入的隨身碟（EXP-06）

PO 要求：插入 USB 隨身碟時，「取出測試數據」預設就存進隨身碟；未插入時存家目錄。

## 行為（定版）
- 插入隨身碟 → 由系統（udisks）原生掛到 `/media/<操作帳號>/<標籤>`，**桌面檔案總管的「退出／安全移除」鍵可正常使用**。
- 「取出測試數據」的預設資料夾、及設備設定「匯入定義檔／下載設定」的檔案視窗起始目錄：`/media/<操作帳號>` 下有已掛載的隨身碟 → 用它（多顆取第一個），否則 → 用家目錄。不沿用上次位置。
- **不需任何系統設定**，新機開箱即用。

## 決策過程（為何不是自訂掛載）
1. 初版（AskUserQuestion 選「系統自動掛載」）以 udev + systemd 把隨身碟掛到家目錄下固定資料夾「檢測數據」、並叫 udisks 忽略裝置。
2. 實機驗證發現：
   - udev 規則只比對 `DEVTYPE=="partition"`，漏掉「整顆磁碟就是檔案系統」的隨身碟（superfloppy，FAT 直接做在 `/dev/sdb`）→ 自訂掛載沒生效、udisks 照掛 /media。
   - 多分割區隨身碟並發觸發造成「疊掛」（已以 flock 修正）。
   - 最關鍵：App 接管掛載 + `UDISKS_IGNORE` → **桌面「退出」鍵無法卸載（unable to unmount）**。
3. PO 改選「讓桌面退出鍵也能用」＋「存放資料夾直接用 /media 路徑」→ 改為**交給系統原生掛載、App 認 /media 下的掛載**，移除所有自訂機制。

## 變更
- `app/flatness/ui/main_window.py`：`detect_data_dir()` 改為回傳 `/media/<使用者>` 下第一個掛載點（`MEDIA_ROOT` 可覆寫以利測試），否則家目錄；`ExportDialog` 用它、不再記 `export_dir`。
- `app/flatness/ui/settings_dialog.py`：`_import`（UPL-03）、`_download`（UPL-11）檔案視窗起始目錄用 `detect_data_dir()`。
- `installer/revert-usb-mount.sh`（新增）：清除初版安裝的 udev 規則／systemd 服務／掛載工具、卸載舊掛載，恢復系統原生掛載（給曾裝過初版的機器用）。
- 移除初版的 `installer/setup-usb.sh`、`installer/steps/04-usb-mount.sh`（定版不需安裝機制）。
- 需求規格書：EXP-02／EXP-G1 修訂、EXP-06（含 G1／A1／A2，A1 改為「接管掛載致退出鍵失效」的錯誤行為）、UPL-03 修訂。畫面設計規格 5.8；操作說明書第 6 章、11.7、追溯表；PDF 重建。
- `tests/test_ui.py`：`test_detect_data_dir_follows_usb` 改以 `/media` 掛載驗證；`test_export_custom_name_and_folder` 以 `detect_data_dir` 決定預設。

## 驗證
- App：相關測試通過；實機確認插入 FAT 隨身碟 → 系統掛於 `/media/in-win/<標籤>` → `detect_data_dir()` 回傳該路徑 → 取出測試數據預設指向隨身碟；桌面退出鍵可用。
- 全套 UI 測試 90 passed。

## 待跟進
- `install.sh`（INS）尚未建立；由於本功能改為零系統設定，新安裝包不需再納入 USB 掛載步驟，只需確保**沒有**殘留初版機制。
