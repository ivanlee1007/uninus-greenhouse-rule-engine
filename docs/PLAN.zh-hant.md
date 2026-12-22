# UNiNUS Greenhouse Rule Engine — 規畫建議與實做計畫

> 狀態：**規劃階段**。六項決策已於 2026-12-21 確認（見 §3），尚未實作。
> 載體：本 repo 為新 HA 整合 `uninus_greenhouse_rule_engine` 的規劃與開發主體；前端卡片另立 repo `uninus-greenhouse-rule-engine-card`（見 §6）。
> 調研基礎：完整閱讀五個相關專案的出貨程式碼（非僅 README），需求清單見 §2。
> 基礎語義：以 `uninus-greenhouse-rollup-causal` 的 M8 規則引擎為基底；其因果裁決（verdict）黃金標準**完全不動**，新引擎是疊加、不是取代。

---

## 0. 結論摘要（TL;DR）

新建**獨立** HA 整合 `uninus_greenhouse_rule_engine` ＋ **獨立**卡片 repo，把 rollup-causal 已驗證的 M8 規則鏈一般化成「**分群組、雙軌評估（控制／研判）、具遲滯帶、持續時間、邊緣觸發、順序多動作、門檻值按需匯出**」的溫室通用規則引擎。

五個現有專案的「比對＋做動」需求，全部能表達成引擎裡的普通規則集，**不需要為每個設施寫專屬邏輯**。rollup-causal 內建的 M8 規則會在安裝後以正規化形式出現在規則編輯器中，使用者可自由修改／刪除（決策 1）。四個來源專案的實際控制邏輯將搬上引擎（決策 5）。

---

## 1. 目標與定位

溫室裡充滿「比對（某些）條件並執行某（某些）動作」的需求：遮陰看光照、補水看液位、風扇看溫濕度、水質警戒看 pH／EC／DO。這五個專案各自實作了一套比對＋做動，彼此重複卻又不一致（遲滯、延遲、安全截止、auto/manual 的語義各寫各的）。

本專案的目標是**一個通用規則引擎**，吸收所有這些需求，讓新設施只需要「定義規則」而不需要「寫控制邏輯」。引擎必須：

1. 整合五個來源專案中有關比對與做動的所有需求，且在所有狀況下通用 — 沒有per-設施特例。
2. 條件可為複數個、彼此有邏輯關係（AND／OR，可巢狀）。
3. 動作可為複數個、彼此有執行順序關係。
4. 規則可分群組（風扇、遮陰、捲揚、補水…）；某感測器變動時只重算有該感測器參與的群組。
5. 驅動實體設備的規則採防火牆式 first-match；不驅動設備的規則做完整評估。
6. 前端卡片專業、具高級設計美感，但親和一般使用者、易用。
7. 每個使用者自訂門檻值，由使用者決定是否匯出；若匯出，引擎必須為它產生對應的 HA number entity。

**定位界線**：rollup-causal 的因果裁決（風／雨／溫閘門的 verdict 邏輯）是另一回事，本引擎不碰它。本引擎是「使用者定義的比對→動作規則」，裁決是「捲揚因果研判」。兩者並存、互不取代。

---

## 2. 現況調研：五個專案的比對／做動需求（經程式碼查證）

> 以下語義均自出貨程式碼查證，非僅轉述 README。這是引擎必須吸收或一般化的需求清單。

### 2.1 `uninus-greenhouse-rollup-causal`（基礎 — M8 規則引擎）

後端 `uninus_greenhouse_rollup_causal` v0.11.x。防火牆式有序規則鏈，per entry。

- `rules.py`：`Condition`（sensor op value｜threshold_id；運算子 gt/lt/ge/le/eq/ne；字串值僅支援相等）、`Rule`（條件＋logic all/any＋動作＋cooldown）、`ThresholdItem`（id/name/value/unit/min/max/step）；`builtin:<key>` 參照存在 options 的六個裁決門檻；無讀值狀態（None/空/unknown/unavailable/none）永不命中；空條件清單永不命中。
- `rules_runtime.py` `RuleExecutor`：訂閱每個被參照的 sensor；門檻**值**寫入會觸發「含動作」的評估；規則集／門檻清單的儲存只刷新**不執行**（設定變更不得突發觸發）；per-rule cooldown（預設 180 秒）閘控所有副作用（bus 事件 `_rule_fired`、計數器、驅動），result sensor 則保持即時。
- `rules_ws.py`：11 支管理員 WS 指令（rules_list/save/reorder/delete/test、thresholds_list/save/set_value、rules_records_list、rules_export、rules_import）。匯出信封 `{format, version, exported_at, source_entry, thresholds, rules}`＋選用 builtins/actuation；匯入為僅替換、原子性，且跳過未設定（None）的 builtins。
- 實體：per-rule result sensor＋一個 summary sensor；per-自訂門檻 number entity（uuid5 身分）；紀錄環形緩衝（上限 200、持久化、供給卡片「紀錄」分頁）。
- D5：entry 選項 `actuation_enabled` 預設 off；on→first-match，off→evaluate-all。

**新引擎必須補的缺口**：目前動作種類只有 cover_open/cover_close/cover_stop（無 switch/fan/service/event）；且自訂門檻值**一律**配 number entity（使用者現在要 per-門檻 opt-in 匯出）。

### 2.2 `uninus-greenhouse-causal-card`（遮陰 — 比對／做動需求）

純卡片、**無後端**。光照 sensor 對比 `threshold_open`／`threshold_close` 兩個 input_number entity。

- **遲滯**：與順序無關的邊界（取配對的 min/max）；低於低界＝綠（可開遮陰）、高於高界＝紅、其間＝琥珀維持。→ 引擎的 band 條件。
- `groups`：每組＝一條獨立控制迴路（自帶 light_sensor／門檻／automation／covers）；空白欄位繼承全域。→ 引擎的規則群組（儲存物件，見 §4.1）。
- 可拖曳的門檻握把寫回該組自己的 input_number（僅管理員、僅在連線時）。
- 唯讀：絕不驅動 covers；標題列的「自動」pill 切換 automation entity。因果鏈由 automation 的 `last_triggered` 推導。
- `src/model.js` 的 device_type resolver 模式＝擴展點（現在遮陰；未來捲揚／風扇／天窗）。

### 2.3 `uninus-water-control`（補水／告警 — 比對／做動需求）

區（zone）entries＋桶（tank）subentries；每桶綁定液位 sensor＋選配補水／告警開關。家族中**安全語義最豐富**的一套。

- **補水遲滯**（`auto.py` `_desired`）：液位 ≥ 上限→需求 OFF；下界 < 液位 < 上限→遲滯帶（已運轉的角色繼續運轉、新需求不啟動）；液位 ≤ 下界→經補水延遲後需求 ON（qualify 計時器以門檻簽名為鍵；延遲 0＝立即）。
- **告警**：嚴格越過已啟用的上／下界；per-側啟用旗標（停用時保留門檻值）；per-側延遲。
- 區級 `auto_master` 開關在關閉時把所有需求歸零（master-gate 模式）；重新開啟後恢復一般遲滯語義。
- **共用告警群組**（`alarm_group.py`）：一個受守護的實體擁有者服務多桶；任一成員有需求→開關 ON；最後成員解除→OFF；需獨立於 HA 的硬體截止；最大運轉時間；故障→trip＋需 rearm；重啟或成員lost後**不自動重新啟用**。→ 引擎的「共用需求輸出（shared demand output）」動作概念。
- **fail-closed**：unavailable／負值／無效液位會 trip 正在運轉的角色（`source_invalid`）。
- 液位單位 m/cm/mm 正規化為公尺；補水上限不得超過該區最小量程。
- per-區門檻 number entity 依需求建立；操作履歷 sensor＋`uninus_water_control_operation` bus 事件。

### 2.4 `uninus-greenhouse-fan`（溫濕度 — 比對／做動需求）

群組 entries；`Policy(temperature_on/off, humidity_on/off, duration_seconds)`；5 秒掃描 tick。

- **非對稱邏輯**：從 off→on 當 `t > temp_on` **OR** `h > humd_on`；從 on→off 當 `t <= temp_off` **AND** `h <= humd_off`。在引擎中可表達為**兩條有序規則**（OR-群組／AND-群組）於 first-match 之下，或一個巢狀條件群組；其間帶內維持狀態。
- **持續時間閘**：一個期望的狀態變更必須持續 `duration_seconds` 才驅動（pending/since 狀態；門檻／policy 變更時重設；儲存處理永不驅動）。
- 全域 auto/manual 閘＋per-裝置 manual hold；manual 模式＝不驅動、維持 holds；模式切換永不立即驅動。
- **fail-closed**：缺少／unavailable／非有限／標籤錯誤的讀值會暫停自動；輸出必須回報 on/off/unknown（感測器絕不能代替輸出回授）；unknown 輸出→自動暫停、允許明確手動。
- 跨群組的輸出獨佔擁有權；擁有權無法證明（另一群組未載入）→保守地封鎖控制。
- 原生門檻 entities：每組恰好 4 個 input_number，整合擁有（`editable: false`），範圍對歷史超界值延伸，寫入在鎖下併入 policy，發布前持久化 journals。

### 2.5 `uninus-nutrient-tank`（水質 — 類推需求）

每桶一個 entry；指標 ph/ec/do/temp＋液位；門檻以感測器自身單位輸入。

- **告警**：值 < low 或 > high（**嚴格**），per-指標啟用旗標；unavailable／無法解析→誠實的 None（永不告警、也永不視為正常）；未知液位單位→無讀值。
- **邊緣觸發（EDGE）動作**：rising edge→告警事件（＋設定時呼叫 `action_service`）；falling edge→僅恢復事件。事件資料：tank_id/tank_name/metric/direction/state/value/threshold。service 資料佔位符：`{tank}` `{tank_id}` `{name}` `{tank_name}` `{metric}` `{direction}` `{value}` `{threshold}`。→ 引擎的 event＋service 動作種類（含佔位符模板）。
- 六個 binary_sensor 投射（device class problem），未綁定／無法解析時 unavailable。
- 液位單位 m/cm/mm→公尺。
- 具 CAS revision 的 WS 設定 API（entries_get/config_get/config_save）；null＝清除欄位；任一圈欄位無效時整批原子性拒絕。

### 2.6 跨專案共性與差異（引擎必須統一的語義）

| 面向 | 各專案的差異 | 引擎的統一處理 |
|---|---|---|
| 門檻來源 | 內部值／input_number entity／literal | 三種來源一等公民 |
| 比較語義 | 遲滯帶 vs 單門檻；嚴格 vs 含等（fan OFF 用 `<=`、water 告警用嚴格 `>`） | band 條件＋逐運算子（gt/ge/…）明示 |
| 時間閘 | water qualify 延遲、fan duration、M8 cooldown | **三種機制並存**：duration（持續成立才驅動）、cooldown（兩次動作的間隔）、edge（邊緣一次） |
| 觸發 | 準位（多數）vs 邊緣（nutrient-tank） | level／edge 兩種觸發模式 |
| auto/manual | 區級 master（water）、全域＋per-裝置（fan） | 決策 6：群組級總開關＋entry 級 D5 |
| 無讀值 | 全部 fail-closed、誠實 unknown | 統一：無讀值永不命中、永不驅動 |
| 單位 | 液位 m/cm/mm 正規化 | 門檻比對以感測器自身單位；液位類可選單位換算 |

---

## 3. 已確認決策（2026-12-21，使用者核定）

| # | 問題 | 決定 | 對設計的影響 |
|---|---|---|---|
| 1 | 與 rollup-causal 內建 M8 規則的關係 | **保留**，且必須以**正規化規則**的形式顯示在 rule editor 裡；使用者可自由修改／刪除（**2026-12-22 更新：自動匯入功能已退休**——已匯入群組保留為一般群組；不再自動匯入） | 引擎安裝後自動匯入並正規化 M8 規則（見 §5）；需處理雙重驅動防範（自動匯入已退休，雙重驅動風險隨之消除） |
| 2 | 門檻值匯出預設 | **不匯出** | 新建立門檻預設 internal、只產生內部值；「匯出」是 per-門檻 opt-in，勾選後才產生 number entity |
| 3 | 命名 | **OK** | domain `uninus_greenhouse_rule_engine`；卡片 repo `uninus-greenhouse-rule-engine-card` |
| 4 | v1 範圍（邊緣觸發／共用需求聚合／最大運轉／回授驗證） | **全部留 v1** | 這四項都是 v1 交付內容，不降 v2 |
| 5 | 四個來源專案的 live 自動化要不要搬上引擎 | **要搬上引擎** | 新增「搬移」里程碑（§7）：把遮陰／補水／風扇／水質的實際控制邏輯重建成引擎規則集，經parity 驗證後由使用者核准切換 |
| 6 | auto/manual 層級 | **群組級總開關＋entry 級 D5** | v1 的 gating 為 entry D5（驅動總開關）＋群組級 auto/manual；**不含** fan 式 per-裝置 hold（見 §11） |

---

## 4. 引擎設計

### 4.1 核心物件

- **Entry** ＝ 一座溫室（或一個控制域）。
- **群組＝儲存物件**（風扇群組／遮陰／捲揚／補水／告警…），**非 config subentry**（實作決策：M8 預設匯入需要純 storage 寫入、避開 registry 競態；卡片即編輯器；entity 清理沿用 persistent-map＋顯式 async_remove 模式）。每群組有獨立規則、auto\/manual 總開關、獨立評估；id 為自有 uuid，不依名稱／索引。
- 群組含**有序 Rules**。Rule ＝ 條件＋邏輯＋觸發＋時間閘＋動作序列＋cooldown 等。
- **sensor→群組索引**：某感測器變動時，只重算有該感測器參與的群組（需求 4）；另加低頻 polling 收斂漏掉的事件／entity 異動（與 rollup-causal 反應式刷新相同模式）。

### 4.2 條件模型（M8 `Condition` 的一般化）

- **compare**：`sensor op {gt,lt,ge,le,eq,ne}` 對比 內部門檻｜外部 number/input_number entity｜literal（數字或字串相等）。無讀值狀態永不命中（沿用 M8 安全規則）。
- **band（遲滯帶）**：`sensor vs (low, high)` → below／in／above；對 below/above 反應、帶內＝維持。一個概念同時覆蓋 water 補水配對、fan on/off 配對、shade 開關配對 — 三個專案的語義收斂成一個概念。邊界與順序無關（shade `thresholdBounds` 模式）。
- **state**：`entity state == literal`（binary on/off、文字感測器如「下雨中」）。
- **logic**：AND／OR 群組、**可巢狀** — 覆蓋 fan 的非對稱 OR-on／AND-off（兩條有序規則於 first-match 下，或一個巢狀群組）；其間帶內維持狀態。
- v2 候選：時段／日出日落 ±offset；推導值（由 temp+humid 算 VPD）。

### 4.3 觸發與時間

- **level**（預設）：條件現為真→命中。**edge**：布林結果的 rising/falling 邊緣→命中一次（nutrient-tank 告警／恢復模式）。
- **duration_seconds** 閘：命中須持續 N 秒才執行動作（一般化 water qualify-delay＋fan duration — 兩者都是「違規持續了 delay」；以簽名為鍵的計時器，0＝立即）。
- **cooldown**：per-rule 兩次動作執行的最小間隔（M8：預設 180 秒，閘控副作用；result entities 保持即時）。**duration 閘與 cooldown 是不同機制 — 兩者都保留。**
- 觸發源：條件感測器＋被參照的門檻 entities＋群組總開關。

### 4.4 動作模型（有序序列）

- **種類**：`cover` open/close/stop/set_position；`switch`/`fan`/`outlet` turn_on/off/toggle；`service`（**任何** HA service，data 含 `{value}` `{threshold}` `{sensor}`… 佔位符模板 — nutrient-tank `action_data` 模式）；`event`（自訂 bus event，payload 模板）。
- **序列**：動作依序執行；每步可選 `delay_after`＋`on_failure` stop/continue；每步結果（executed/failed）都記錄 — 是 dispatch 結果、不是意圖（M8 wrapper 模式）。
- **最大運轉截止（max-runtime cutoff）**（可選 per 控制規則）：目標持續 on 超過 N 秒且條件仍成立→強制停止／reverse＋故障記錄＋告警（一般化 water-control cutoff）。
- **輸出回授驗證（feedback verification）**：驅動後等待目標狀態回報；未確認→記錄 `on_unconfirmed`/`off_unconfirmed`，**絕不聲稱已停止**（water-control／fan 語義）。
- **共用需求輸出（shared demand output）**（一般化 water 共用告警群組）：任一命中規則→共用開關 ON；最後成員解除→OFF；受守護的單一擁有者；需獨立非 HA 截止；重啟或成員lost後不自動重新啟用。

### 4.5 門檻值（使用者需求 3 — 與 M8 不同）

- 三種來源：內部門檻（引擎管理）、外部 entity 參照（任何 number.*/input_number.*）、literal。
- **per-門檻匯出開關**（決策 2：預設**不**匯出）：
  - 匯出 → 引擎產生對應 HA number entity（uuid5 穩定身分；寫入＝clamp＋持久化＋**含動作**重評估，M8 模式）。
  - 不匯出（預設）→ 內部值，只能在卡片編輯。
  - M8 一律產生 entities — 新引擎改成 opt-in。
  - **匯入的 M8 門檻**（見 §5）保留其既有 number entity（等同匯出），以維持既有自動化參照；「預設不匯出」套用在引擎內**新建立**的門檻。

### 4.6 評估語義（需求 5 — 群組內雙軌）

- **控制軌**（含驅動實體設備動作的規則）：**first-match 有序鏈** — 第一條命中即執行其動作序列、鏈停止，避免衝突驅動指令。
- **研判軌**（無設備驅動、只有 event/notify/record 的規則）：**evaluate-all** — 每個命中都回報、發事件，完整可見度。
- 同時含驅動動作＋事件的規則歸**控制軌**（事件作為其動作一環一併執行）。
- **跨群組**：一個驅動目標 entity 只能被**一個**群組聲明（驗證擋衝突，fan 式獨佔擁有權），所以 first-match 在群組內即足。

### 4.7 安全層（驅動類在 v1 全部到位 — 決策 4）

- **fail-closed**：unavailable/unknown/非有限讀值永不命中、永不驅動。
- **entry 級 D5 驅動開關**（決策 6），預設 off；off 時引擎只研判＋記錄；永不編輯使用者自動化。
- **群組級 auto/manual 總開關**（決策 6）：manual 暫停控制軌（研判軌仍回報）；模式切換永不立即驅動。
- **來源失效策略** per 規則：hold last／停止驅動／觸發告警 — 誠實、永不推導。
- **稽核**：每次命中（含 cooldown 抑制）存入持久化環形緩衝，附條件快照＋動作狀態；summary/feed sensors；bus 事件。
- **dry-run**（`rules_test`）：對當前或合成值模擬，永不驅動。
- **原子儲存**＋客戶端預驗證；匯入預覽計數＋警告（缺少 entities、懸空門檻參照、擁有權衝突）後再確認替換。

---

## 5. M8 規則正規化匯入（決策 1）

決策 1：rollup-causal 內建 M8 規則**保留**，但必須以**正規化規則**形式顯示在 rule editor 裡，**預設安裝 integration 後就會出現**，使用者可自由修改／刪除。

### 5.1 機制

1. 引擎 entry 建立後，偵測同機上的 rollup-causal config entries 是否有 M8 規則（經其 WS `rules_list` 或其 storage）。
2. 每條 M8 規則**正規化**成引擎規則模型：
   - M8 `Condition`（sensor op value｜threshold_id）→ 引擎 compare 條件。`builtin:<key>` 參照→映射到對應的外部 number entity 參照（rollup-causal 的門檻 number entities）或內部門檻；自訂 threshold_id→內部門檻。
   - M8 `logic`（all/any）→ 引擎條件邏輯。
   - M8 動作（cover_open/close/stop）→ 引擎 cover 動作。
   - M8 `cooldown` → 引擎 cooldown。
3. 匯入的規則種入一個群組（每個 rollup-causal entry 一個群組，以其為名、型別「捲揚」）。
4. 匯入的規則**預設出現在規則編輯器**（無需手動匯入步驟），並標記來源為 M8。
5. 使用者可自由修改／刪除這些規則。

### 5.2 擁有權與雙重驅動防範（設計要點）

「保留」＋「可修改／刪除」的合理解讀：引擎持有**正規化副本**並成為管理／驅動表面；rollup-causal 的 M8 originals 留存（保留）作為回溯。為避免兩個引擎驅動同一組 covers：

- **建議**：匯入後，rollup-causal 的 M8 `actuation_enabled` 維持 off（其 D5 預設即 off，本就只有研判），由**引擎的 D5** 閘控這些規則的驅動。形成乾淨分工：rollup-causal＝裁決／研判，引擎＝驅動權威。
- 若使用者在匯入前已把 rollup-causal M8 驅動開為 on，匯入流程應**警告**並選項關閉它（或由操作者確認單一驅動權威）。
- 漂移考量：匯入後引擎是這些規則的 source of truth；rollup-causal 的 M8 storage 成為 legacy。兩處同時存在同一邏輯有漂移風險 — 文件須明示「規則管理以引擎為準」。

> 精確的切換機制（副本 vs 搬移、是否寫回 rollup-causal）列為 §11 實作時決定；本 planning 採「正規化副本＋引擎為驅動權威」為建議方向。

---

## 6. 卡片設計（新 repo `uninus-greenhouse-rule-engine-card`）

- 自 `uninus-greenhouse-rollup-causal-card` 的 rules-card **分離**、一般化。
- **設計語言延續已驗證的 design-A 密集表格**（使用者明確選過 pfSense/OPNsense 風格；**不可退化**回卡片／列堆疊或 ghost-gray 按鈕）：過濾列、黏性表頭、priority #、拖曳握把、啟用開關、可展開行內編輯器、條件 tokens（op 琥珀／門檻藍）、動作徽章、稽核欄（最近命中＋計數）、dry-run 命中列綠軌。
- **分頁**：總覽｜規則鏈｜門檻值｜紀錄｜說明（＋匯出／匯入面板）。
  - **總覽**：每群組一張卡 — auto/manual 開關、active／命中數、最近命中、故障；「這個 sensor 影響哪些群組」查詢。
  - **規則鏈**：每群組密集表＋行內可展開編輯器（條件建構器：entity picker／op／來源／band 配對模式；動作序列編輯器；dry-run）。
  - **門檻值**：表格含 per-門檻**匯出開關**＋匯出後的 entity 欄；被參照的外部 entity 門檻唯讀清單。
  - **紀錄**：時間／規則／研判徽章／條件快照 ✓✗／動作徽章＋狀態／語義；filter chips；手動更新。
  - **匯出／匯入**：版本化信封下載；匯入預覽（計數＋警告：缺少 entities、懸空門檻參照、擁有權衝突）→確認→原子替換。
- **親和一般使用者**（需求 2）：白話欄位說明＋tooltip；「**從範本新增**」— 四個已驗證範本（遲滯帶控制／持續時間控制／邊緣告警通知／共用需求），一鍵產生規則骨架，改 entity 與門檻即可用。
- **建製／發布 gates 與 picker 陷阱**：跟隨 `greenhouse-rollup-card` 技能（先 bump 版本再 build、`node --check`、`npm test`、zh-Hant 掃描、`window.customCards` 的 `custom:` 前綴、不傳未登記的 `getConfigElement()`、原生表單控制項、避免 per-keystroke 重渲染）。

---

## 7. 四專案搬移計畫（決策 5）

決策 5：四個來源專案的實際控制邏輯**要搬上引擎**。搬移＝把每個專案的比對／做動行為重建成引擎規則集，經 parity 驗證後由**使用者核准**切換。引擎永不編輯使用者現有自動化；停用舊自動化／舊整合是使用者（或明確核准後）的步驟。

| 來源專案 | 搬移對應 | parity 驗證點 |
|---|---|---|
| 遮陰 `uninus-greenhouse-causal-card` | 光照 band 條件（open/close 遲滯帶）→ 遮陰 cover 動作；每 control group 一個引擎群組 | 綠／琥珀／紅帶界與維持語義；多 covers 共用決策 |
| 補水 `uninus-water-control` | 液位 band（補水下／上限）→ 補水開關；告警 strict 越界→告警開關；共用告警群組→共用需求輸出 | 遲滯帶「已運轉繼續、新需求不啟動」；qualify 延遲；auto_master 歸零；fail-closed |
| 風扇 `uninus-greenhouse-fan` | 兩條有序規則（OR-on／AND-off）＋duration 閘→風扇開關 | 非對稱邏輯；持續 duration 才驅動；unknown 輸出暫停自動 |
| 水質 `uninus-nutrient-tank` | 邊緣觸發規則（rising→告警事件＋service、falling→恢復事件）；per-指標 strict 越界 | 邊緣一次觸發；service 佔位符替換；unavailable 誠實 None |

**搬移紀律**：

1. 先在測試機以 fixture／模擬感測器重建並驗證 parity（對照來源專案語義）。
2. parity 通過後，切換（停用舊邏輯、啟用引擎規則）是**使用者核准**的步驟，逐專案進行。
3. 舊整合的去留（除役 vs 僅供顯示）為 per-專案決定，不在本規劃一次性承諾。
4. 搬移期間新舊兩套**不得同時驅動**同一設備（與 §5.2 同一防範原則）。

---

## 8. HA 實體表面（引擎投射什麼）

- 每群組：規則摘要 sensor、auto/manual switch、故障 binary_sensor。
- 每規則：result sensor（matched＋原因快照）。
- 每研判規則（可選）：binary_sensor 投射（problem class，nutrient-tank 式）。
- 每**匯出**門檻：number entity。
- 每 entry：規則 feed sensor（動態）。

---

## 9. 實做里程碑

| M | 內容 | 驗收 |
|---|---|---|
| **M0** 腳手＋純核心 | 新 repo 腳手架；純引擎模組（condition tree／band／edge／duration／動作／群組／驗證／序列化）＋單元測試；M8 語義當子集合移植 | pytest／node 全綠、純模組無 HA imports（flat-import 慣例） |
| **M1** runtime＋讀路徑＋M8 匯入 | entry flow（群組為儲存物件、無 subentry flow）、options flow（D5）、儲存、sensor→群組索引、雙軌評估、result/summary/feed/故障 entities、門檻匯出→number entity、WS 指令；**M8 規則正規化匯入**（決策 1，安裝後預設出現） | 測試機拋棄式 entry：dry-run＋live 命中驗證、零殘留；M8 規則出現在編輯器 |
| **M2** 驅動＋安全 | D5、動作種類（cover/switch/fan/service/event）、有序序列、cooldown/duration/max-runtime/回授驗證、獨佔、群組 auto/manual、共用需求輸出、動作狀態記錄 | 測試機 fixture 驅動 cover/switch；回授＋截止驗證；manual 暫停控制 |
| **M3** 卡片 | 新卡片 repo、五分頁、建構器、範本、匯出面板、M8 匯入規則的顯示 | file:// harness＋測試機 iframe live check；使用者 UI 走查 |
| **M4** 四專案搬移 | 把遮陰／補水／風扇／水質邏輯編成引擎規則集，在測試機 fixture 上跑 parity（見 §7） | 每個模式重現來源專案語義（parity 表）；使用者核准切換 |
| **M5** 文件＋promotion | 繁中使用者手冊（含截圖）、README 里程碑表、測試機匯出→正式站匯入路徑 | 文件掃描 CLEAN；正式站匯入驗證 |

**全程紀律**：正式站讀唯；測試機測試（拋棄式 entry、測完即清）；絕不觸碰使用者現有自動化；引擎永不編輯它們；所有驅動都記錄。

---

## 10. 風險與 inherited pitfalls（來自家族技能 — 依賴前需重新驗證）

- **HA 2026.12**：`ConfigEntry.data/options` 是 MappingProxyType（用 `collections.abc.Mapping`）；`hass.async_call_later` 已移→`homeassistant.helpers.event.async_call_later(hass, …)`；同一 unique_id 在一個 tick 內 remove＋re-add 的 entity-registry race（保留 per-id ENTITY 對映）；`config_entries/get` 可能省略 options（以行為驗證）；number domain 無 increment/decrement services。
- **純模組**：flat-import 測試慣例（try/except ImportError＋佔位 fallback），讓單元測試無 HA 也能 import。
- 規則存於專用 .storage 檔案、永不存 options — OptionsFlow merge 語義會與全清單替換相互衝突。
- 正式站讀唯；測試機為測試執行個體（OAuth-only、經 browser_vault 登入）；絕不觸碰使用者真正自動化；拋棄式 entry 測完必須刪除（殘留會使多 entry 卡片進入死狀態）。
- **雙重驅動**：M8 匯入（§5）與四專案搬移（§7）都涉及新舊兩套邏輯並存的過渡期 — 統一原則「同一設備不得被兩套同時驅動」，切換需使用者核准。

---

## 11. 實作時決定的細節（open items）

1. **M8 匯入的擁有權機制**（§5.2）：正規化副本＋引擎為驅動權威（建議）vs 寫回 rollup-causal storage；精確切換機制於 M1 定案。
2. **fan 式 per-裝置 hold**（決策 6 排除）：v1 的 gating 為群組級＋entry 級；fan 搬移時 per-裝置 manual 映射到「每風扇一個群組」或 HA 原生 entity 操作，於 M4 視情況處理。
3. **band 條件的邊界內含性**：`below/in/above` 的邊界用嚴格還含等（對照 fan OFF 用 `<=`、water 告警用嚴格 `>`），於 M0 以測試固定。
4. **共用需求輸出的硬體截止建模**：water-control 要求獨立非 HA 截止；引擎如何聲明／驗證此前提，於 M2 定案。

---

## 附錄：repo 對照

| repo | 角色 |
|---|---|
| `uninus-greenhouse-rule-engine`（本 repo） | 新整合 `uninus_greenhouse_rule_engine` 的載體＋規劃文件 |
| `uninus-greenhouse-rule-engine-card` | 前端規則編輯卡片（自 rollup-causal-card 分離） |
| `uninus-greenhouse-rollup-causal` | 基礎：M8 規則引擎語義＋裁決邏輯（不動） |
| `uninus-greenhouse-rollup-causal-card` | rules-card 來源（分離對象） |
| `uninus-greenhouse-causal-card` | 遮陰需求來源（band／groups） |
| `uninus-water-control` | 補水／告警需求來源（遲滯／共用告警／cutoff） |
| `uninus-greenhouse-fan` | 風扇需求來源（非對稱邏輯／duration／回授） |
| `uninus-nutrient-tank` | 水質需求來源（邊緣觸發／service 佔位符） |