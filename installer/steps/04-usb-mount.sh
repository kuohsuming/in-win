# 步驟 4：隨身碟自動掛載於「檢測數據」（EXP-06、3.0.x）
# 插入 USB 隨身碟時，由系統把它掛載於操作帳號家目錄下的固定資料夾「檢測數據」，拔除時卸載。
# App 以該資料夾是否為掛載點，決定「取出測試數據」的預設資料夾（有隨身碟→檢測數據，否則→家目錄）。
# 掛載工具與 udev 規則皆 root 擁有、App 不可改；只處理 USB 區塊裝置。
# 由 install.sh / setup-usb.sh 在載入 common.sh 與 site.conf 後 source。

USB_MOUNT_HELPER=/usr/local/sbin/flatness-usb-mount
USB_UMOUNT_HELPER=/usr/local/sbin/flatness-usb-umount
USB_MOUNT_UNIT=/etc/systemd/system/flatness-usb-mount@.service
USB_UDEV_RULE=/etc/udev/rules.d/99-flatness-usb.rules

step_usb_mount() {
  log "步驟 4：隨身碟自動掛載於「檢測數據」（EXP-06）"
  local home uid gid mount_dir changed=0

  home=$(getent passwd "$APP_USER" | cut -d: -f6)
  [[ -n $home && -d $home ]] || fail "找不到帳號 $APP_USER 的家目錄"
  uid=$(id -u "$APP_USER")
  gid=$(id -g "$APP_USER")
  mount_dir="$home/檢測數據"

  # 1. 掛載點：操作帳號擁有的空資料夾；沒有隨身碟時就是空目錄（App 以非掛載點判定「未插入」）
  install -d -m 755 -o "$APP_USER" -g "$APP_USER" "$mount_dir"
  ok "掛載點：$mount_dir"

  # 2. 掛載工具（root 擁有、App 不可改）：把指定的 USB 分割區掛到檢測數據。
  #    參數為核心裝置名稱（例 sdb1），由 systemd 服務傳入；只掛 FAT/exFAT/NTFS（以 uid/gid 讓操作帳號可寫）。
  if write_if_changed "$USB_MOUNT_HELPER" 755 <<EOF
#!/bin/sh
# 由表面平整檢查系統安裝包產生（EXP-06）：掛載 USB 隨身碟於檢測數據；參數為核心裝置名稱（例 sdb1）
set -eu
DEV="/dev/\$1"
MOUNT_DIR="$mount_dir"
[ -b "\$DEV" ] || exit 0
# 第一顆隨身碟先佔用；已有東西掛在這裡就不動（避免第二顆覆蓋）
mountpoint -q "\$MOUNT_DIR" && exit 0
FSTYPE=\$(lsblk -no FSTYPE "\$DEV" 2>/dev/null || true)
case "\$FSTYPE" in
  vfat|exfat) exec mount -o "uid=$uid,gid=$gid,umask=0007,flush" "\$DEV" "\$MOUNT_DIR" ;;
  ntfs|ntfs3) exec mount -o "uid=$uid,gid=$gid,umask=0007" "\$DEV" "\$MOUNT_DIR" ;;
  ext2|ext3|ext4) exec mount "\$DEV" "\$MOUNT_DIR" ;;   # Linux 檔案系統保留原擁有者
  *) exit 0 ;;                                           # 無檔案系統或不支援 → 不掛載
esac
EOF
  then changed=1; ok "已寫入 $USB_MOUNT_HELPER"; fi

  # 3. 卸載工具（root 擁有、App 不可改）：拔除時卸載檢測數據（忙碌時延遲卸載）
  if write_if_changed "$USB_UMOUNT_HELPER" 755 <<EOF
#!/bin/sh
# 由表面平整檢查系統安裝包產生（EXP-06）：拔除隨身碟時卸載檢測數據
set -eu
MOUNT_DIR="$mount_dir"
mountpoint -q "\$MOUNT_DIR" || exit 0
umount "\$MOUNT_DIR" 2>/dev/null || umount -l "\$MOUNT_DIR"
EOF
  then changed=1; ok "已寫入 $USB_UMOUNT_HELPER"; fi

  # 4. systemd 服務：由 udev 觸發（udev 規則不宜執行長時間工作，掛載交給 systemd 一次性服務）
  if write_if_changed "$USB_MOUNT_UNIT" 644 <<EOF
# 由表面平整檢查系統安裝包產生（EXP-06）
[Unit]
Description=表面平整檢查：掛載 USB 隨身碟 %I 於檢測數據
[Service]
Type=oneshot
ExecStart=$USB_MOUNT_HELPER %I
EOF
  then changed=1; ok "已寫入 $USB_MOUNT_UNIT"; fi

  # 5. udev 規則：USB 隨身碟插入→觸發掛載服務、拔除→卸載；並讓 udisks 不要自動掛到 /media
  if write_if_changed "$USB_UDEV_RULE" 644 <<EOF
# 由表面平整檢查系統安裝包產生（EXP-06）：USB 隨身碟自動掛載於操作帳號家目錄的「檢測數據」。
# 固定掛載到單一路徑，App 以此判斷「取出測試數據」的預設資料夾。
# 不讓 udisks 自動掛到 /media，改由本系統掛到固定路徑（整機所有 USB 儲存裝置皆適用）。
SUBSYSTEM=="block", ENV{ID_BUS}=="usb", ENV{DEVTYPE}=="partition", ENV{UDISKS_IGNORE}="1"
ACTION=="add", SUBSYSTEM=="block", ENV{ID_BUS}=="usb", ENV{DEVTYPE}=="partition", ENV{ID_FS_USAGE}=="filesystem", TAG+="systemd", ENV{SYSTEMD_WANTS}+="flatness-usb-mount@\$kernel.service"
ACTION=="remove", SUBSYSTEM=="block", ENV{ID_BUS}=="usb", ENV{DEVTYPE}=="partition", RUN+="$USB_UMOUNT_HELPER"
EOF
  then changed=1; ok "已寫入 $USB_UDEV_RULE"; fi

  # 6. 內容有變更時重新載入 udev 與 systemd；coldplug 讓開機前已插入的隨身碟也套用
  if (( changed )); then
    systemctl daemon-reload >>"$LOG_FILE" 2>&1 || true
    udevadm control --reload >>"$LOG_FILE" 2>&1 || true
    udevadm trigger --subsystem-match=block --action=add >>"$LOG_FILE" 2>&1 || true
    ok "已重新載入 udev 與 systemd 設定"
  else
    ok "隨身碟掛載設定未變更"
  fi
}
