# 2026-11-23 隨身碟自動掛載於「檢測數據」，匯出與匯入預設指向它（EXP-06）

PO 要求：在家目錄下建立「檢測數據」資料夾，插入 USB 隨身碟時與其綁定；「取出測試數據」預設存「檢測數據」，未插入隨身碟時才存家目錄。

## 決策（AskUserQuestion）
- **綁定機制**：系統自動掛載（udev + systemd），路徑固定為 `/home/<操作帳號>/檢測數據`、不經 `/media`。需在安裝包設定一次（`setup-usb.sh`／步驟 4），需 root。
- **與「上次儲存位置」記憶的關係**：新規則優先——每次開啟都依隨身碟狀態決定，不再沿用上次資料夾（移除 `export_dir` 記憶）。
- **Coverage Expansion**：舉一反三，設備設定的「匯入定義檔（UPL-03）／下載設定（UPL-11）」檔案視窗起始目錄一併改為依隨身碟狀態（PO 選「一起納入」）。

## 行為
- 插入 USB 隨身碟 → 系統掛載於 `/home/<操作帳號>/檢測數據`（FAT32／exFAT／NTFS，以操作帳號可寫）；拔除 → 卸載。整機所有 USB 儲存裝置適用，第一顆先佔用、其餘不掛。
- 「取出測試數據」預設資料夾、及設備設定匯入／下載的檔案視窗起始目錄：偵測到「檢測數據」為掛載點 → 用它，否則 → 家目錄。
- 判斷方式：`os.path.ismount(~/檢測數據)`。未設定掛載、未插入或格式不支援時安全退回家目錄。

## 變更
- `app/flatness/ui/main_window.py`：新增 `detect_data_dir()`（EXP-06）；`ExportDialog` 預設資料夾改用它，移除 `QSettings`／`export_dir` 記憶（EXP-02 的「上次位置」預設由 USB 規則取代）。
- `app/flatness/ui/settings_dialog.py`：`_import`（UPL-03）、`_download`（UPL-11）的檔案視窗起始目錄改用 `detect_data_dir()`。
- `installer/steps/04-usb-mount.sh`、`installer/setup-usb.sh`（新增）：安裝 udev 規則 `99-flatness-usb.rules`、systemd 範本服務 `flatness-usb-mount@.service`、掛載／卸載工具 `flatness-usb-mount`／`flatness-usb-umount`（皆 root 擁有、App 不可改）；建立掛載點 `檢測數據`；讓 udisks 不自動掛到 `/media`。
- 需求規格書：EXP-02 修訂、EXP-G1 更新、新增 EXP-06（含 EXP-06-G1、EXP-06-A1、EXP-06-A2）、UPL-03 修訂。畫面設計規格 5.8 存放資料夾預設。操作說明書第 6 章、新增 11.7、追溯表。
- `tests/test_ui.py`：新增 `test_detect_data_dir_follows_usb`（EXP-06）；更新 `test_export_custom_name_and_folder`（改以 `detect_data_dir` 決定預設、移除 `export_dir` 斷言）。

## 驗證
- App：`tests/test_ui.py` 全套 90 passed（含新測試）。
- 安裝包：`bash -n` 通過；乾跑產生的掛載／卸載工具 `sh -n` 通過、udev 規則與 systemd 服務內容正確（變數已正確烘入）。
- **待實機驗證**（需 root + 實體隨身碟，開發環境無法完整測）：插入／拔除 USB 的實際掛載、卸載與權限；coldplug（開機前已插入）；多顆隨身碟。

## 待跟進（Coverage Expansion）
- 多顆隨身碟或不支援格式時，是否在畫面提示「隨身碟未掛載」（目前：安全退回家目錄，不提示）。
- `install.sh`（INS）尚未建立；建立時應納入步驟 4（目前以 `setup-usb.sh` 單獨架設）。
