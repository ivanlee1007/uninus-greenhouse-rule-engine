# UNiNUS 溫室規則引擎 使用手冊

> 版本：整合 v0.4.0／卡片 v0.5.1｜2026-12-22｜繁體中文
> 里程碑 M0–M5＋Entity 群組完成（M4-C 遮陰暫緩；各來源專案切換候使用者核準）。

---

## 1. 簡介

UNiNUS 溫室規則引擎由兩部分組成：

- **Home Assistant 整合** `uninus_greenhouse_rule_engine`：規則評估、驅動執行、安全層、WS 管理表面。
- **Lovelace 管理卡片** `uninus-greenhouse-rule-engine-card`：群組／規則／門檻值／紀錄／共用需求的圖形化編輯與稽核。

一個 **config entry＝一個規則引擎實例**（通常一座溫室或一個控制域）；entry 內含數個**規則群組**（風扇、遮陰、捲揚、補水、告警…），每個群組含數條**規則**。感測器變動時只重算有該感測器參與的群組。

**與 rollup-causal 的關係**：本引擎以 `uninus-greenhouse-rollup-causal` 的 M8 規則語義為基底（雙軌評估、cooldown、儲存檔規則、WS 管理、匯出／匯入信封、紀錄環形緩衝）；其因果裁決（verdict）邏輯**完全不動**——本專案是疊加、不是取代。

> **M8 自動匯入已退休（2026-12-22）**：舊版會自動把 rollup-causal 的 M8 規則匯入為群組；此功能已移除。先前已匯入的群組（例如「M8：溫室捲揚因果」**保留為一般群組**，可自由修改／刪除；儲存檔中的 provenance 資料隨檔留存但不再被程式讀寫。

**目標**：讓新設施只需要「定義規則」、不必「寫控制邏輯」——條件可巢狀 AND／OR、動作可多步有序、規則分群組、門檻值按需匯出。

---

## 2. 安裝與設定

### 2.1 安裝

1. 透過 HACS（或 Marketplace）安裝整合 `uninus_greenhouse_rule_engine` 與卡片 `uninus-greenhouse-rule-engine-card`。
2. 重啟 Home Assistant。
3. 新增 config entry「溫室規則引擎」（名稱即實例名）。
4. 在 Lovelace 加入卡片資源並新增卡片元素 `custom:uninus-greenhouse-rule-engine-card`（卡片為管理式：設定在卡片上，無視覺編輯器）。

### 2.2 D5 驅動開關（重要）

- 每個 entry 有一個 **D5 驅動開關**（`actuation_enabled`，**預設關**）。
- **關**＝引擎只研判＋記錄＋發事件，驅動類動作顯示「僅記錄」，**永不會驅動設備**。
- **開**＝控制軌規則可實際驅動設備。
- 研判類動作（服務／事件）不受 D5 閘控。
- 切換在卡片標題列（「關閉驅動」／「開啟驅動」按鈕）或 entry Options。

### 2.3 群組自動控制（auto_master）

每個群組有獨立的 **auto／manual** 總開關：manual＝該群組控制軌暫停（研判軌仍記錄）。模式切換永不立即驅動——下次評估才接手。整合同時投射每個群組一個 switch entity（同一條語義、兩個表面）。

### 2.4 狀態感知補觸發（v0.13.0）

控制軌規則的條件**仍然成立**、但目標 entity 處於**相反的既定狀態**時（例如捲揚被人手動或舊自動化關掉），引擎會**再次觸發該規則**以還原規則意圖——受該規則自己的 `duration`／`cooldown` 約束，不會每秒觸發；補觸發照樣記入紀錄。

- **參與種類**：`cover_open`（目標須為 open）、`cover_close`（目標須為 closed）、`device_turn_on`／`device_turn_off`（目標須為 on／off）。實體群組動作會展開為成員——**任一成員**不一致即補觸發。中立種類（`cover_stop`、`cover_set_position`、`device_toggle`）與共用需求種類不參與；研判軌規則豁免。
- **fail-safe**：unavailable／unknown／遺失讀值永不視為不一致；簾幕移動中（opening／closing）視為「在路上」，不算不一致。
- **開關**：HA 設定 → 裝置與服務 → 溫室規則引擎 → 選項 → `reassert_enabled`（與 D5 驅動開關同處，預設**開啟**）。關閉後行為精確回到 v0.12.0（週期只由條件中斷或相反規則觸發解除）。
- **雙重控制注意**：補觸發意味著「規則條件成立期間，引擎會還原目標狀態」——進行維修或刻意人工介入時，先關這個開關，或關掉該群組的 auto_master（或 D5）。風雨保護規則仍透過遮蔽機制優先（它們成立期間，會遮蔽同目標的補觸發）。

---

## 3. 快速上手

1. 新增 entry → 卡片標題列選擇 entry。
2. 到「規則鏈」頁新增群組（或用「說明」頁的**範本**一鍵產生規則骨架：遲滯帶控制／持續時間控制／邊緣告警通知／共用需求）。
3. 在群組內新增規則：條件（感測器＋運算子＋門檻）→ 動作（驅動／服務／事件）。
4. 確認 D5 狀態與群組 auto_master。
5. 「紀錄」頁觀察命中與動作結果；「總覽」頁看即時命中統計。

![總覽頁：群組卡片＋查詢列＋共用需求](manual-assets/m5-01-overview.png)

---

## 4. 核心概念

### 4.1 條件模型

| 種類 | 語義 | 對應來源 |
|---|---|---|
| `compare` | 感測器 op {gt, lt, ge, le, eq, ne} 對比 內部門檻｜外部 number/input_number entity｜literal | 通用 |
| `band` | 感測器 vs (low, high) → below／in／above；**below/above 為嚴格 `<`/`>`**，帶內＝hold | 補水／風扇／遮陰的遲滯帶 |
| `state` | entity 狀態 == literal（on/off、文字） | 水質邊緣告警 |

- 條件可巢狀（AND／OR 邏輯樹）。
- **無讀值狀態（unavailable/unknown/非有限數）永不命中**（fail-closed，沿用 M8 安全規則）。
- 含邊界（`<=`/`>=`）用 `compare le`/`ge`——`band` 的邊界是嚴格的，不能用來表達含邊界。

### 4.2 雙軌評估

- **控制軌**（含驅動類動作）：first-match 有序鏈，依**驅動目標**劃分（v0.7.0）——只有當規則的驅動目標（實體群組動作會展開為成員）與先手勝出規則的目標重疊時才標記為遮蔽（shadowed）；目標不相涉的規則同一輪可全部勝出並執行，同一目標仍由鏈上第一條勝出的規則驅動，不會出現衝突指令。
- **研判軌**（無驅動類動作——事件／通知／記錄）：evaluate-all，全部命中都記錄＋發事件。
- 同時含驅動與事件的規則屬控制軌。

### 4.3 時間機制（三種並存）

| 機制 | 語義 |
|---|---|
| `duration_seconds` | 條件**持續成立 N 秒**才驅動（0＝立即）；評估時檢查（狀態變更事件＋15 秒收斂 tick）——觸發視窗 `delay..delay+15s` |
| `cooldown` | 兩次動作執行的最小間隔（預設 180 秒）；只閘控副作用，結果 entity 保持即時 |
| `edge` | 邊緣觸發：穿越瞬間（上升／下降）只 fire 一次，重新穿越才 re-arm |
| 級規則觸發週期（episode） | 級規則每個觸發週期**最多觸發一次**：觸發後條件即使持續成立也不再觸發，直到條件至少一次變為不成立、再重新成立（re-arm）。**v0.12.0 相反觸發重置**：當同群組、驅動目標重疊（實體群組展開為成員）的**相反方向**控制軌規則（cover_open↔cover_close、device_turn_on↔device_turn_off）**實際觸發**時，其觸發週期被完整重置——像「下雨時關閉全部」這類物理中斷不再永久壓住後續重新驅動；中斷結束後條件若仍成立，被中斷的規則會依自己的 duration 重新觸發。共用需求種類（shared_demand_*）與中立種類（cover_stop、cover_set_position、device_toggle）不參與重置。 |

### 4.4 門檻值（Threshold）

- 三種來源：**內部門檻**（引擎管理）、**外部 entity 引用**（任何 number.*/input_number.*）、**literal**。
- **匯出為 opt-in**（per-門檻，預設不匯出）：匯出時引擎產生對應的 HA number entity（uuid5 穩定身分）；寫入＝clamp＋持久化＋帶動作重評估。
- **收編門檻**（rollup-causal 擁有的 entity）：唯讀——寫入必須透過其自有 entity（引擎拒絕直接寫，保持 rc 為真相來源）。

### 4.5 獨佔（exclusivity）

- 一個驅動目標 entity 只能被**一個群組**聲明（驗證擋下衝突，claim_conflict）。
- **Entity 群組的成員逐個被聲明**（v0.4.0）：action 聲明群組時，每個成員各別被該群組佔用——任一成員被其他群組佔用即擋下儲存（見 §7.4）。
- **例外**：`shared_demand_on`（共用需求）可跨群組聲明同一目標（M4-D 豁免）——聚合語義下多群組共同驅動一個輸出。
- 注意：獨佔閘**不豁免停用群組**——停用群組的聲明仍有效（可隨時重新啟用）。

### 4.6 動作模型

- 種類：cover（open/close/stop/set_position）、switch/fan/outlet（turn_on/off/toggle）、service（任何 HA 服務＋資料佔位符）、event（自訂 bus 事件）、`device_turn_on/off`（測試代理）、`shared_demand_on`（共用需求成員）。
- 序列：動作依序執行；每步可選 `delay_after`＋`on_failure` stop/continue；每步結果（executed/failed/skipped）都記錄——是 dispatch 結果、不是意圖。
- 動作目標可為單一 entity 或**實體群組**（具名成員群組，v0.4.0）：選群組時引擎展開逐成員驅動——見 §7。
- 資料佔位符：`{sensor}` `{value}` `{current}` `{threshold}` `{unit}` `{direction}` `{state}` `{rule}` `{group}` `{time}`。

---

## 5. 卡片畫面

卡片為管理式（entry 選擇在卡片上），六個頁籤：總覽｜規則鏈｜門檻值｜實體群組｜紀錄｜說明。

### 5.1 總覽

群組卡片（即時命中統計、最近命中、累計、auto/正常徽章、D5 狀態）＋entity 查詢列（「這個 entity 影響哪些群組」）＋**共用需求**表格。

![總覽頁](manual-assets/m5-01-overview.png)

### 5.2 規則鏈

群組與規則的完整編輯器：條件樹、動作序列、duration/cooldown、拖拽排序、範本，以及每條規則編輯器上的兩顆測試按鈕——**測試**（dry-run 預測，永不驅動）與**實測**（兩段式確認後，對該條**已儲存**規則做一次性真實派發：走與真實觸發完全相同的派發鏈，含真實服務呼叫與回授驗證；但不寫稽核環形緩衝、不動 episode／cooldown、不寫共用需求聚合、不啟動最大運轉追蹤，結果只顯示在卡片的瞬時面板）。

![規則鏈頁](manual-assets/m5-03-rules.png)

### 5.3 門檻值

門檻列表：三種來源、匯出切換、收編狀態、數值編輯。

![門檻值頁](manual-assets/m5-04-thresholds.png)

### 5.4 實體群組

具名成員群組管理：別名｜成員數｜成員 pills｜引用規則｜操作；內聯編輯（multi-picker 選成員）、空群組 ⚠ 徽章、刪除保衛（被引用時顯示引用清單）。語義見 §7。

![實體群組頁（深色）](manual-assets/eg-01-egroups-dark.png)

### 5.5 紀錄

稽核環形緩衝：每次 fire 的規則、條件快照、動作結果（executed/failed）、cutoff、抑制記錄。

![紀錄頁](manual-assets/m5-05-records.png)

### 5.6 說明

語義摘要（雙軌、D5、auto_master、episode 鎖存、duration/cooldown、最大運轉、回授驗證、獨佔、實體群組、門檻、佔位符、稽核、儲存）＋**範本**（一鍵產生規則骨架）＋**匯出／匯入**面板。

![說明頁](manual-assets/m5-06-about.png)

---

## 6. 共用需求（Shared Demand）

多個規則／群組共用一個輸出開關（例如多槽位告警共用一個警示燈）：

- **OR 聚合**：任一成員規則命中 → 共用輸出 ON；**最後成員釋放 → OFF**。
- **武裝／解除武裝**：**新需求預設解除武裝**（聚合永不自動重新啟用）——必須明示武裝（卡片「武裝」按鈕或 `demand_rearm` WS）。解除武裝使執行恰好結束一次、不會自動重新啟用。
- **重啟不自動恢復**：核心重啟後所有需求解除武裝（一次性事件、防幽靈驅動）。
- **level 驅動聚合**：ON/OFF 轉換在狀態變更評估時即聚合（成員 holds＝最新條件位準）；成員規則的 duration 只影響觸發記錄時機。
- **閘門（gated）**：D5 關、群組停用或手動時聚合凍結（不驅動）。

![共用需求區](manual-assets/m5-02-demands.png)

---

## 7. Entity 群組（v0.4.0+）

**實體群組**是具名的成員清單（例如「全部上捲揚」＝七片捲揚 entity）。action 選群組而非單一目標時，引擎**展開後逐成員驅動**——需要 7 筆 action 的規則剩 1 筆，增減成員只改群組定義。

### 7.1 群組定義

- 管理面：卡片「實體群組」分頁——別名｜成員數｜成員 pills｜引用規則｜操作。
- 內聯編輯：名稱＋multi-picker 選成員（✓ toggle、「新增所選（N）」、手動輸入加入所選）＋✕ 移除。
- 群組 id 由卡片自動產生（小寫英數字／底線、≤64 字元）；名稱可重複（id 唯一）。
- **空群組合法**：執行時記「has no members」跳過、不驅動任何 entity——卡片顯示 ⚠ 空徽章警告（不阻擋儲存）。

### 7.2 action 選群組

- 驅動類動作的目標欄有「實體｜群組」切換（**互斥**：切換時清除另一端欄位）。
- 群組模式顯示群組 pill（▦＋別名＋成員數徽章＋前 3 成員預覽）；點擊開啟群組 picker（可依別名／id 搜尋）。
- 非驅動類動作（服務／事件）不支援群組；`shared_demand_on`（共用需求）**明確拒絕群組**——其 OR 聚合語義的目標是聚合體、不是成員。

### 7.3 執行語意

- **一個 action 一個 step**：群組不拆成多步；紀錄 detail 顯示「entity group『別名』n/N」，`members[]` 陣列附逐成員結果（附加式——舊紀錄 schema 相容）。
- **逐成員順序回授**：每個成員依序驅動並等待回授（等價於 N 個獨立動作，對馬達電力分支友善）；**全部成員回授達標才算確認**——任一未確認，群組判定即 unconfirmed（「絕不聲稱未觀察到的停止」）。
- **on_failure 為群組層級**：stop＝首個成員失敗後其餘成員跳過；continue＝全部嘗試（v1 無逐成員覆寫）。
- **delay_after 整組完成後只套一次**（不是逐成員）。
- **最大運轉逐成員截止**：每個成員各有獨立 run marker 與 cutoff 記錄——互斥、追蹤、安全語義與單一目標一致。

### 7.4 互斥（逐成員）

One-target-one-group 在**成員層級**成立：群組 action 的每個成員各別被該群組聲明——任一成員已被其他群組佔用即擋下儲存（claim_conflict，點名兩組）。總覽查詢亦顯示「經群組」參照（感測器為某群組成員且規則以該群組驅動時）。

### 7.5 刪除保衛

被規則 action 引用的群組**無法刪除**——引擎回傳 group_in_use＋引用清單（群組名／規則名）；卡片管理面亦先行擋下（顯示引用清單）。要刪除：先移除引用、再刪群組。**刪除不會清除引用**（防誤傷）。

### 7.6 匯出／匯入

匯出**一律帶完整 entity_groups section**；匯入**依 id merge** 並驗證 action 引用（被引用的群組必須存在於 merge 後的集合）。跨實例搬移經簽名驗證。

![action 選群組：實體｜群組切換＋群組 pill（淺色）](manual-assets/eg-02-action-group-light.png)

> **實機 field battery**（2026-12-22，`.223`，拋棄式 entry＋捲揚模擬 fixture、零殘留拆除）：11 項綠——存檔／list roundtrip 與跨真實重啟持久、觸發→成員 3/3 executed＋逐成員回授 confirmed＋群組 confirmed、未確認路徑（executed＋unconfirmed→群組 unconfirmed）、逐成員互斥、未知引用拒絕、刪除保衛＋引用清單、dry-run 純度、逐成員 cutoff（獨立記錄＋無重複切）、跨 entry 匯出／匯入簽名一致、空群組跳過、拆除零殘留。★ 決策表與記錄格式見 repo `docs/plans/2026-12-22-entity-groups.md`。

---

## 8. 安全層

| 機制 | 語義 |
|---|---|
| fail-closed | unavailable/unknown/非有限讀值永不命中、永不驅動 |
| D5 驅動開關 | entry 級、預設關；關＝只研判＋記錄 |
| 獨佔閘 | 一個驅動目標一個群組（shared_demand 例外）；save/import 時驗證 |
| 最大運轉截止（max-runtime） | 目標持續 ON 超過 N 秒且條件仍成立 → 強制停止／反向＋fault 記錄＋告警 |
| 回授驗證 | 驅動後等待目標狀態回報；15 秒窗口內未確認 → 記錄 `on_unconfirmed`/`off_unconfirmed`，**永不聲稱已停止** |
| 動作狀態記錄 | 每步 executed/failed/skipped 都進環形緩衝（dispatch 結果、不是意圖） |
| Entity 群組 | 成員逐個被聲明（one-target-one-group 在成員層級成立）；群組層級 on_failure；逐成員 cutoff marker；空群組誠實跳過 |
| 原子寫入 | 所有變更先驗證後寫入；匯入先驗證格式／版本／獨佔，再原子替換 |

---

## 9. 匯出／匯入

- **匯出**：卡片「匯出／匯入」面板→「匯出 JSON」，或 WS `engine_export`。信封含 format/version/exported_at/source_entry/groups/thresholds。
- **匯入**：**整份替換（replace-only）**——伺服器端先驗證格式／版本／獨佔，再原子替換。
- **跨實例 entity 衛生**：匯入時，綁定只在本 instance registry 確認屬本引擎自有 entity 時保留；他 instance 的綁定會清除並重新 reconcile（目標實例的自有 entity 由引擎重建）。
- **Entity 群組**：匯出一律帶完整 entity_groups section；匯入依 id merge 並驗證 action 引用（見 §7.6）。

![匯出／匯入面板](manual-assets/m5-07-export.png)

**路徑驗證（2026-12-22，測試機）**：跨 entry 匯出→匯入驗證通過——5 個群組簽名完全一致（名稱／enabled／auto_master／規則數）、門檻 id/名稱/值/匯出旗標一致、跨實例 entity 綁定正確清除並由目標實例重建、無獨佔衝突、拋棄式 entry 刪除後零殘留。正式站匯入路徑候合法窗口（本專案目前無正式站；測試機為唯一驗證環境）。

---

## 10. 搬移 parity（M4）

四個來源專案的實際控制邏輯已搬上引擎並通過 parity 驗證（fixture 實機、含邊界逐條核對）：

| 專案 | 模式 | parity | 備註 |
|---|---|---|---|
| M4-A 風扇 | 非對稱邏輯／duration 閘／輸出回授 | ✓ 7/7 | duration>15s 避開收斂tick粒度 |
| M4-B 水質 | 邊緣觸發／service 佔位符 | ✓ 7/7 | strict 越界（等於不告警） |
| M4-D 補水 | 遲滯帶／共用告警／含邊界 | ✓ 15/15 | 共用需求跨群組聚合＋武裝 |
| M4-C 遮陰 | 遲滯帶控制 | 暫緩 | 來源為外部 automation、duration 待確認 |

切換（停用來源自動化、引擎綁定實際 entities）**一律候使用者核準**；搬移期間新舊兩套不得同時驅動同一設備。細節見 [migrations/](../migrations/) 各文件。

---

## 11. 常見問題

**Q：規則命中了但設備沒動？**
檢查：D5 是否開？群組 auto_master 是否 manual？目標是否被其他群組獨佔？條件是否含 unavailable 讀值（fail-closed）？紀錄頁看動作狀態（executed/failed/skipped）。

**Q：規則一直命中卻遲遲沒有再次觸發？**
級規則每個觸發週期最多觸發一次——條件持續成立不會再觸發，必須至少一次變為不成立、再重新成立才會 re-arm。**v0.12.0 起**，當與它相反方向的控制軌規則（如下雨時關閉全部與分區開啟）在同群組、驅動目標重疊下**實際觸發**，其觸發週期也會被重置：中斷結束後條件若仍成立，會依 duration 重新觸發，不必等條件自然跌回門檻。若想立即解除歷史鎖定，把該規則儲存一次（或切換群組）即重置週期。

**Q：手動關掉捲揚，為什麼引擎又把它打開？**
這是狀態感知補觸發（v0.13.0，預設開啟）：規則條件仍成立、但目標狀態不一致時，引擎會依 cooldown 再次觸發，還原規則意圖。進行維修或刻意介入時，先在選項關閉 `reassert_enabled`（或關掉該群組 auto_master／D5）。補觸發照樣記入紀錄；詳見 §2.4。

**Q：共用需求命中了但輸出沒 ON？**
新需求**預設解除武裝**——到總覽頁「共用需求」按「武裝」（或 `demand_rearm`）。重啟後也需重新武裝。

**Q：duration 規則延遲才觸發？**
引擎 duration 閘只在評估時檢查（狀態變更＋15 秒收斂 tick）→ 觸發視窗 `delay..delay+15s`。需要更精確時用較長 duration（≥30s）或接受粒度；測試時可用「nudge」（重設為相鄰值以供給評估點）。

**Q：設定感測器值失敗（值沒變）？**
`set_value` 超出 entity 量程會被**靜默拒絕**（回傳 200、狀態不變）——檢查 min/max。

**Q：保存群組時被拒（claim_conflict）？**
驅動目標已被其他群組聲明（**停用群組也算**）。到規則鏈頁調整目標或移除舊聲明；shared_demand_on 目標可跨群組。

**Q：實體群組是空的會怎樣？**
執行時記「has no members」跳過、不驅動任何 entity（卡片顯示 ⚠ 空徽章、不阻擋儲存）。空群組合法——可先建群組、之後再補成員。

**Q：卡片沒顯示最新變更？**
卡片資源有 cache-buster；硬重載（Ctrl+Shift+R）或確認版本徽章。

---

## 12. 里程碑狀態

| M | 內容 | 狀態 |
|---|---|---|
| M0 | 腳手＋純引擎核心＋單元測試 | ✓ |
| M1 | runtime＋讀路徑＋M8 規則正規化匯入 | ✓（M8 匯入功能其後退休，見 §1） |
| M2 | 驅動＋安全（D5、動作、序列、最大運轉、回授、共用需求） | ✓ |
| M3 | 規則編輯卡片 | ✓（卡片 v0.3.0） |
| M4 | 四專案搬移 parity | A✓ B✓ D✓；C 暫緩 |
| M5 | 文件＋promotion 路徑 | ✓（本手冊；匯出→匯入已驗證；M8 取捨＝退休） |
| Entity 群組 | action 端具名成員群組：v0.4.0 後端（儲存／plan 展開／逐成員互斥、追蹤、回授、cutoff）＋v0.5.x 卡片（實體群組分頁／實體群組切換／multi-picker） | ✓（`.223` battery 11 項綠＋雙主題視覺驗證；整合 v0.4.0／卡片 v0.5.1） |

版本線：整合 v0.4.0（stable）／卡片 v0.5.1（stable）。農場機升級候使用者決定。
