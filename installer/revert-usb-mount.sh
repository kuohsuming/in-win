#!/usr/bin/env bash
# 移除「自訂 USB 自動掛載」機制，改回系統原生處理（EXP-06，2026-11-23 改版）。
#
# 背景：最初版本以 udev + systemd 把隨身碟掛到家目錄下的「檢測數據」，並叫 udisks 忽略該裝置。
# 這會讓桌面檔案總管的「退出／安全移除」鍵無法卸載（unable to unmount）。改版後改由系統（udisks）
# 照原生方式把隨身碟掛到 /media/<使用者>/<標籤>（退出鍵可正常使用），App 以 /media 下的掛載
# 作為「取出測試數據」的預設資料夾。新機不需要任何系統設定；本腳本只用來清掉最初版本裝過的東西。
#
# 使用：sudo ./installer/revert-usb-mount.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "請以 sudo 執行：sudo $0" >&2; exit 1; }

APP_USER="${SUDO_USER:-$(id -un)}"
home=$(getent passwd "$APP_USER" | cut -d: -f6)
mount_dir="$home/檢測數據"

# 1. 卸載舊版掛在「檢測數據」上的掛載（可能因舊 bug 疊了多層）
if mountpoint -q "$mount_dir" 2>/dev/null; then
  i=0
  while mountpoint -q "$mount_dir" && [ "$i" -lt 10 ]; do
    umount "$mount_dir" 2>/dev/null || umount -l "$mount_dir" || break
    i=$((i + 1))
  done
  echo "已卸載 $mount_dir"
fi

# 2. 移除最初版本安裝的 udev 規則、systemd 服務與掛載工具
for f in /etc/udev/rules.d/99-flatness-usb.rules \
         /etc/systemd/system/flatness-usb-mount@.service \
         /usr/local/sbin/flatness-usb-mount \
         /usr/local/sbin/flatness-usb-umount; do
  if [[ -e $f ]]; then rm -f "$f"; echo "已移除 $f"; fi
done

# 3. 移除空的掛載點資料夾（有資料就保留，不動使用者檔案）
if [[ -d $mount_dir ]]; then
  rmdir "$mount_dir" 2>/dev/null && echo "已移除空資料夾 $mount_dir" \
    || echo "保留 $mount_dir（內有檔案，未刪除）"
fi

# 4. 重新載入 udev 與 systemd，讓 udisks 恢復自動掛載到 /media
systemctl daemon-reload 2>/dev/null || true
udevadm control --reload 2>/dev/null || true

echo "完成：USB 改回系統原生掛載。請拔掉再重插隨身碟 → 系統會掛到 /media/$APP_USER/<標籤>，"
echo "      App「取出測試數據」會以該掛載為預設資料夾；桌面「退出」鍵可正常使用。"
