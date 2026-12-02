# 2026-12-02 移除「自己輸入上下限」勾選框（JDG-06 UI 清理）

「自己輸入上下限」勾選框自 2026-11-18 起已固定勾選、鎖定（disabled）、不可切換，僅作說明、不存資料庫。PO 2026-12-02 要求將它從「設備設定」探頭清單畫面**完全移除**。上下限**一律為輸入框**（−50～50 mm、0.1 mm 倍數、下限 ≤ 上限），**行為不變、無資料庫或相容性影響**。

## 修改

- 需求規格書 **JDG-06**：Statement 改為「上下限一律為輸入框」並註記勾選框已移除；更新 JDG-06-A4 anti-example；背景加 2026-12-02 PO 簽核註記。
- 畫面設計規格 `docs/ui/screen-design-spec.md`（已安裝的探頭列）：上限/下限欄改述為「一律為輸入框」，移除勾選框與下拉模式描述。
- PNO 原型 `docs/pm/part-number-tolerance/prototype.html`：模式切換列不再顯示該勾選框。

## 實作

- `app/flatness/ui/settings_dialog.py`：移除「自己輸入上下限」勾選框建立與 render 時的 setEnabled；`free_limits` 固定 True → 上下限一律為輸入框。勾選框本就不入庫，無資料遷移。
- `tests/test_ui.py`：`test_free_limit_locked_on` 改為驗證勾選框已移除、上下限為 QDoubleSpinBox（offscreen 90 passed）。
