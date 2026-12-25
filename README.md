# UNiNUS Greenhouse Rule Engine

UNiNUS 溫室通用規則引擎 — Home Assistant 整合 `uninus_greenhouse_rule_engine` ＋ Lovelace 規則編輯卡片 `uninus-greenhouse-rule-engine-card`。

> 狀態：**M0–M5＋Entity 群組完成**（整合 v0.4.0／卡片 v0.5.1；M4-C 遮陰暫緩、各專案切換候使用者核準）。使用手冊見 [docs/MANUAL.zh-hant.md](docs/MANUAL.zh-hant.md)；規畫建議與實做計畫見 [docs/PLAN.zh-hant.md](docs/PLAN.zh-hant.md)。

## 目標

一個通用規則引擎，吸收五個現有專案（捲揚因果 M8、遮陰、補水、風扇、養液水質）「比對條件→執行動作」的需求，讓新設施只需要「定義規則」、不必「寫控制邏輯」：

- 條件可為複數個、彼此有 AND／OR 邏輯關係（可巢狀）
- 動作可為複數個、彼此有執行順序關係
- 規則可分群組（風扇、遮陰、捲揚、補水…）；感測器變動時只重算有該感測器參與的群組
- 驅動實體設備的規則採防火牆式 first-match（**依驅動目標劃分**，v0.7.0：目標不相涉的規則同一輪可全部執行）；不驅動設備的規則做完整評估
- 使用者自訂門檻值可選擇是否匯出；匯出時引擎產生對應的 HA number entity

## 已確認決策（2026-12-21）

| # | 決策 |
|---|---|
| 1 | rollup-causal 內建 M8 規則**保留**；安裝整合後以正規化規則形式顯示在規則編輯器，使用者可自由修改／刪除（**2026-12-22 更新：M8 自動匯入功能已退休**——已匯入群組保留為一般群組、provenance 資料隨檔留存；不再自動匯入新 entry） |
| 2 | 門檻值匯出預設**不匯出**（per-門檻 opt-in；匯出時產生 number entity） |
| 3 | 命名：整合 `uninus_greenhouse_rule_engine`、卡片 repo `uninus-greenhouse-rule-engine-card` |
| 4 | 邊緣觸發、共用需求聚合、最大運轉、輸出回授驗證 — **全部留 v1** |
| 5 | 四個來源專案的實際控制邏輯**要搬上引擎**（parity 驗證＋使用者核准後切換） |
| 6 | auto/manual 層級：**群組級總開關＋entry 級 D5**（不含 per-裝置 hold） |
| 7 | 控制軌防火牆依**驅動目標**劃分（2026-12-23）：目標不相涉的規則同一輪全部執行；同一目標維持 first-match（v0.7.0 起） |

## 里程碑

| M | 內容 | 驗收 | 狀態 |
|---|---|---|---|
| M0 | 腳手＋純引擎核心（條件樹／band／edge／duration／動作／群組／驗證／序列化）＋單元測試 | 測試全綠、純模組無 HA 依賴 | ✓ |
| M1 | runtime＋讀路徑＋**M8 規則正規化匯入** | 測試機 dry-run＋live 命中驗證、零殘留；M8 規則出現在編輯器 | ✓（M8 匯入功能其後已退休——見決策 1） |
| M2 | 驅動＋安全（D5、cover/switch/fan/service/event 動作、有序序列、最大運轉、回授驗證、共用需求輸出） | 測試機 fixture 驅動驗證 | ✓ |
| M3 | 規則編輯卡片（新 repo `uninus-greenhouse-rule-engine-card`） | harness＋測試機 live check | ✓（卡片 v0.3.0） |
| M4 | 四專案搬移（遮陰／補水／風扇／水質 parity） | 每個模式重現來源專案語義 | A✓ B✓ D✓（15/15）；C 暫緩 |
| M5 | 文件＋promotion 路徑（匯出→匯入） | 文件掃描 CLEAN | ✓（[手冊](docs/MANUAL.zh-hant.md)＋截圖；匯出→匯入 cross-entry 驗證通過；正式站匯入候合法窗口） |
| Entity 群組 | action 端具名成員群組：v0.4.0 後端（儲存 section／plan 展開／逐成員互斥、追蹤、回授、cutoff）＋v0.5.x 卡片（實體群組分頁／實體群組切換／multi-picker） | `.223` battery 11 項綠＋雙主題視覺驗證 | ✓（整合 v0.4.0／卡片 v0.5.1） |

細節見 [docs/PLAN.zh-hant.md](docs/PLAN.zh-hant.md)。

## 與現有專案的關係

- **基礎**：`uninus-greenhouse-rollup-causal` 的 M8 規則引擎語義；其因果裁決（verdict）邏輯**完全不動** — 本專案是疊加、不是取代。
- **卡片來源**：自 `uninus-greenhouse-rollup-causal-card` 的 `uninus-greenhouse-rollup-causal-rules-card` 分離。
- **需求來源**：`uninus-greenhouse-causal-card`（遮陰：遲滯帶／控制群組）、`uninus-water-control`（補水／告警：遲滯帶／共用告警／最大運轉）、`uninus-greenhouse-fan`（風扇：非對稱邏輯／持續時間閘／輸出回授）、`uninus-nutrient-tank`（水質：邊緣觸發／service 佔位符）。

## Repo 慣例

- Commit 英文；文件與 release notes 繁中。
- 公開 repo：不含正式環境 IP、token、特定實體名稱。

## 升級安全鏈（v0.4.3）

儲存檔是規則／門檻值／紀錄的唯一來源。為杜絕「一次升級或一筆壞資料→全損」
（2026-12-22 農場機事件），載入／儲存路徑現在有五層防護：

1. **版本化遷移**（雙層）：① **HA Store envelope**——Store 第二參數是
   envelope 主版本；舊版檔案（envelope 1/2）與新程式碼不符時 HA 預設直接
   raise（2026-12-22 農場機事件確證根因，.223 E2E 重現）。`_EngineFileStore`
   覆寫 `_async_migrate_func` 直接回傳 payload，由 HA 一次性正規化為當前
   envelope——**未來任何版號更迭必須保留此覆寫**。② **payload 內部 schema**
   ——`migrate_file` 逐版爬升（v1→v2→v3 明確步驟）；比程式碼新的版本
   （降級情境）或無遷移路徑者直接拒絕——永不解析成半態。
2. **寬容解析**：單筆壞規則／壞門檻值／壞群組狀態跳過並記入 `parse_issues`
   （警告日誌＋`storage_health` WS），不再拖死整檔；僅結構性坍塌致命。
3. **隔離副本**：任何載入失敗或丟棄列，先將原始檔複製到
   `.storage/…quarantine-<時間戳>.json`（best-effort）——搶救材料恆存在。
4. **寫入凍結**：降級狀態下 `EngineStore.async_save` 一律拒寫（單一 chokepoint，
   涵蓋節流儲存與卸載時無條件回寫）——空／半記憶體狀態永不覆蓋磁碟舊檔。
5. **明確解凍**：`storage_reset` WS 指令（需 `confirm: "RESET-STORAGE"`）——
   解凍後下次儲存即覆蓋舊檔；卡片端只顯示紅色橫幅警示，不放破壞性捷徑。

診斷：`storage_health` WS 回傳 degraded／parse_issues／quarantine_path／各節
計數；啟動時以 INFO 記錄儲存版本與計數。

## 自動備份（v0.5.0）

整合「設定」（options flow）啟用後，引擎會週期性把**整份儲存檔**備份到指定目錄：

- **內容**：`serialize_file` 完整 payload（groups／thresholds／runtime／records／
  m8／demands／entity_groups）——可直接 `parse_file`，即還原即用
- **檔名**：`engine-<entry_id>-<YYYYMMDD-HHMMSS>.json`（逐 entry 前綴——輪換
  只刪本 entry 的舊檔，不碰其他 entry）
- **輪換**：保留最新 `keep` 組（預設 5，可設 1–50）
- **週期**：預設每 360 分鐘（可設 1–10080）；純間隔——啟動時不備份（防止
  頻繁 重啟耗掉輪換名額）
- **安全守衛**：degraded／部分載入狀態**永不備份**（避免把損失備份進去、
  排擠掉好備份）
- **原子寫入**：tmp＋os.replace
- **還原**：把備份檔內容作為 engine 檔案資料還原（或請管理員處理）；
  目錄預設 `<config>/backups/uninus_greenhouse_rule_engine`

選項：`backup_enabled`／`backup_interval_minutes`／`backup_keep`／`backup_dir`。

**還原功能（v0.6.2）**：`engine_restore` WS——接受整機備份檔（serialize_file
payload），parse_file 驗證後還原；破壞性操作（覆蓋所有設定），卡片側（v0.9.2）
打字 RESTORE 確認；還原前解凍（還原即恢復路徑）；`storage_health` 新增
`engine_version`（manifest 版本，供卡片說明頁顯示）。

**v0.6.1 — 重新發布（功能代碼同 v0.6.0）**：v0.6.0 首次發布時 tag 誤指舊 commit，
Marketplace 快取了錯誤內容且「已安裝同版本」會跳過下載——v0.6.1 強制重新下載正確代碼。

**備份檔管理（v0.6.0）**：`backup_list` WS（本 entry 備份檔列表——最新優先、
只列 `engine-<entry_id>-<stamp>.json`）、`backup_download` WS（下載單檔——檔名
必須精確符合 pattern，拒絕任何遍歷；>10 MB 拒絕）、`backup_now` WS
（立即備份一次——降級狀態跳過並回報原因）。卡片 v0.9.0「資料」分頁
提供下載列表＋立即備份按鈕。
狀態經 `storage_health` WS 可見（backup_enabled／last_backup／backup_files）。

**替換匯入自動快照（v0.10.0）**：`engine_import` 採「替換整份」模式時，引擎
先寫入一份目前狀態的備份快照（降級守衛跳過或寫入失敗都不阻擋匯入，僅記錄
日誌），再執行覆蓋；「合併」模式不快照（例行 upsert，不消耗備份輪換名額）。
動機：2026-12-25 正式站一次一鍵「替換整份」誤操作清空全部群組，且無任何確認
或快照，只能靠既有備份檔手動還原。卡片 v0.24.0 同時為替換匯入加上打字確認
（REPLACE）與覆蓋數量預覽。

**操作稽核（v0.11.0）**：13 個會改變狀態的 WS 操作（群組／實體群組的儲存與
刪除、群組開關、門檻儲存與值變更、匯入、還原、降級重置、共用需求武裝、實測、
立即備份）各在 `ops` 環（storage v4、容量 500、**不聚合**——失敗嘗試與重複
操作照實保留）留一筆：時間戳、操作名、結果（ok／error＋錯誤代碼）、操作者
（WS 連線的登入使用者）、小而有限的摘要欄位。條目只讀（不提供單筆編輯或
刪除）、備份／還原自動帶上、**替換匯入不會清除**——稽核紀錄活過「被稽核的
那次操作」。每筆另寫一行 system_log。新增 `ops_list` WS（最新優先，limit
≤500）供卡片「資料」分頁的操作稽核區段。界線：未載入 entry 的操作無法稽核
（HA 核心仍留有 WS 層日誌）；D5／options 變更走 HA 核心，不在此環（二期候選）。
