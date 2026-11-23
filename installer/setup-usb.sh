#!/usr/bin/env bash
# 單獨架設「隨身碟自動掛載於檢測數據」的系統部分（EXP-06）。
# 完整安裝包 install.sh 完成前先用這支；之後 install.sh 會呼叫同樣的步驟。
#
# 使用：
#   1. 編輯 installer/site.conf（至少 APP_USER，或由 sudo 取得）
#   2. sudo ./installer/setup-usb.sh
#   3. 插入 USB 隨身碟即自動掛載於 <家目錄>/檢測數據；App「取出測試數據」預設存這裡
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib/common.sh"
source "$INSTALLER_DIR/steps/04-usb-mount.sh"

require_root
load_site_conf
step_usb_mount

log "完成。插入 USB 隨身碟→掛載於檢測數據；拔除→卸載；未插入時 App 預設存家目錄。"
