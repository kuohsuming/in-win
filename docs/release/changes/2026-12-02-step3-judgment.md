# 2026-12-02 判定改用 Step3 補償值（max−讀值），畫面與判定統一；移除「標準值」（JDG-07）

PO 要求：量測值卡片的大字、刻度與判定統一用同一個值，並移除「標準值」。

## 計算（12 點）
- Step 1 原始讀值 → Step 2 ×(−1) → Step 3 減去全片最小值。數學上 **Step3 ＝ max(本次有效讀值) − 該點讀值**（最高點＝0.000、其餘為正），與原「首頁大字相對高度」同值。

## 行為（定版）
- **判定**：各點以 Step3 比對其允收上下限（JDG-01）；整片沿用 JDG-02/04。取代 2026-11-17～11-21 的「最佳點修正」（讀值 − best）。
- **畫面統一**：卡片大字測量值、刻度條三角指標與其上數字、「超出上限／低於下限」註記**一律顯示 Step3**（三者同值）。
- **移除卡片右上的「標準值」**（保留允收範圍）。
- **允收範圍**單邊化（下限多設 0.000；Step3≥0 故「偏低」實務上不觸發）。
- **紀錄／3D／Excel／DB 一律存原始讀值**（Step3 可由各點原始讀值推回；本機暫存 JSON 的 `best_offset` 改存整片最高讀值 `hi`）。
- Excel 第二工作表移除「標準值」欄、更名「當日允收標準」（只列各點上下限）。

## 為何是這個模型
原本「大字顯示 max−讀值(0.531)、卻以最佳點修正值(−0.319)判定」造成矛盾（大字像在範圍內、卻判偏低）。改用 Step3 讓顯示與判定一致。物理意義：各點比最高點低多少；以最高點為基準。

## 變更
- `app/flatness/ui/main_window.py`：判定改 `step3 = hi − 讀值`（取代 `best_offset`/`correct`）；大字與刻度皆傳 step3；`ProbeTile` 移除「標準值」列；`PointResult.best_offset` 改存 `hi`。
- `app/flatness/results.py`：`best_offset` 欄註解改為整片最高讀值 `hi`。
- `app/flatness/export.py`：第二工作表移「標準值」欄、更名「當日允收標準」。
- 需求規格書：JDG-01／JDG-07 改寫＋新 golden/anti；JDG-06 判定語句指向 Step3；EXP-03 與設計備註更新。畫面設計規格 5.5 卡片（移標準值）、5.6 刻度（改 Step3、中線）。
- `tests/`：`test_step3_compensation_judges_relative`（原 `test_best_point_correction_judges_relative` 改寫）；`test_export` 工作表名稱與欄位。

## 驗證
- 全套 UI 90 passed；measure/results/export 21 passed；ruff(F,E9) 本次改動零新增（後述）。

## 待跟進（Coverage Expansion）
- **JDG-06 的 golden/anti 範例**仍以「讀值」正負值示意（−0.10 等），Step3≥0 下部分值不會出現；範例尚未逐一改寫（限值設定機制不變，故本次以語句指向 Step3 為主）。
- `docs/pm/best-point-correction/PROPOSAL.md`、`measure.correct()`：最佳點修正已非判定路徑（`correct` 僅剩工具/未用，`best_offset` 仍供 DemoStation 造數）；可另行清理或標記 deprecated。
- 「偏高／偏低」在單邊模型下的語意（物理低點因 Step3 大而顯示「偏高」）可評估是否調整用語。
