# M4-D 補水（uninus-water-control）搬移計劃

決策 5：把補水控制邏輯（液位帶→補水開關、共用告警群組）重建成引擎規則集，經 parity 驗證後由**使用者核準**切換。來源為唯讀；引擎永不編輯使用者現有自動化。

## 來源語義萃取（uninus-water-control，file:line）

來源整合為「多區、多桶補水控制」：每桶綁定一個液位來源（sensor）與可選的補水／告警輸出；同區各桶共用門檻。七個 checkpoint：

1. **液位帶 → 補水開關（含邊界遲滯）**：自動模式下以區共用門檻 `refill=[lower, upper]`（公尺，`lower<upper`）判斷（`auto.py:1284-1293`）：
   - `level <= lower` → 開啟補水（經 qualify 延遲）——**含邊界**。
   - `level >= upper` → 關閉——**含邊界**。
   - `lower < level < upper` → **遲滯帶**：已運轉角色繼續運轉（`return requested`），新需求不啟動（`auto.py:1288-1291` 註解明確）。
   - 等門檻歸類（RefillPreview，`sensor.py:471-480`）：`<=lower`→`refill_threshold`、`>=upper`→`stop_threshold`、其間→`between_thresholds`。
2. **告警含邊界**：`alarm_active`＝`level <= low` 或 `level >= high`（`alarm_group.py:48-52`）；None/<0 → False。停用一側（alarm off／None）不參與（`alarm_group.py:23-25`）。**與文件宣稱的 strict 矛盾，以程式碼為準**（README 關鍵結論）。
3. **共用告警群組**：`SharedAlarmDemand` 多成員（各桶告警條件）OR 聚合 → `SharedAlarmOutput` 驅動單一共用輸出：
   - `start_authorized = armed + not retiring + authorized + demanding 非空` → start；否則 stop。
   - **arm 重啟不恢復**（`test_native_shared_alarm.py`：「Persisted demand cannot arm a newly created owner」）。
   - **最後成員釋放 → OFF**（`test_last_member_alone_controls_off`）。
   - 來源失效（告警中）→ `blocked`（`rearm_required`，`alarm_group.py:160-172`）→ 需**明示 rearm**，且 rearm 需健康來源（`alarm_group.py:201-207`）。
   - policy（門檻／延遲）變更 → sig 變更 → 重設計時（`alarm_group.py:110-118`）。
4. **結構差異（engine_gaps 關鍵）**：補水／告警是**連續遲滯控制器**（非一次性 latch）——refill 在 `level<=lower` 持續期間保持 ON，遲滯帶內 hold，`level>=upper` 才 OFF。引擎的 episode-latch 模型**無法直接表達**，須以 start/stop 雙規則（hold-in-zone）表達。
5. **qualify 延遲**：違規須持續 delay 秒才驅動新啟動；sig=(門檻, delay) 變更重設計時；`delay<=0` 立即（`auto.py:1295-1307`）。關鍵：`or requested` 使已運轉角色**繞過延遲繼續**（`auto.py:1283,1293`）。來源用 `call_later` 精確到期計時器（非輪詢）。
6. **auto_master 歸零**：OFF → `_desired` 對所有 per-tank 角色回 False 並 `_unqualify`（`auto.py:1271-1276`）；ON → 恢復 hysteresis。預設 ON。**⚠ 不閘控共用告警群組需求**（grep 確認 `auto_master` 僅 `auto.py:1272`）。
7. **fail-closed**：液位 None/<0/非有限 → 永不匹配永不驅動（`sensor.py:294-318`；`auto.py:1267-1270`）；來源失效而角色 requested → trip + stop('source_invalid')（`auto.py:1353-1362`）。

其他：`MAX_RUNTIME_SECONDS={'refill':1800,'alarm':300}`（`topology_lifecycle.py:13`）；獨立補水 cutoff 為**實體層**（`AUTO_REFILL-CUTOFF`，獨立於 HA，裝置自己停止補水）；`work_current_th`／`test_leak` 為唯讀警報（`binary_sensor.py`「no notifications or commands」），無做動。

## 引擎映射（refill.parity.json）

規則集含**三群組**（`refill.parity.json`，`groups` 陣列）：

| 群組 | 規則 | 條件 | 動作 | 對應來源 |
|---|---|---|---|---|
| M4D-alarm-a | tank-a-alarm | `level_a le 27` OR `level_a ge 29`（含邊界，duration 5） | `shared_demand_on` → test_toggle | 共用告警成員 a |
| M4D-alarm-b | tank-b-alarm | `level_b le 27` OR `level_b ge 29`（含邊界，duration 5） | `shared_demand_on` → test_toggle | 共用告警成員 b |
| M4D-refill | refill-start | `level_a le 27`（duration 5） | `device_turn_on` → test_toggle | 補水啟動（含邊界＋qualify） |
| M4D-refill | refill-stop | `level_a ge 29`（duration 0） | `device_turn_off` → test_toggle | 補水關閉（含邊界，立即） |

- **含邊界用 `compare le`/`ge`，不用 band**：band 的 below/above 為嚴格 `<`/`>`（`test_boundary_strictness` 釘死），無法表達 `<=`/`>=`。
- **共用告警跨群組**：alarm-a 與 alarm-b 各為一群組、同一 `shared_demand_on` 目標（test_toggle）——這正是 M4-D 引擎改動（`SHARED_DEMAND_KINDS` 跨群組豁免）的驗證場景；本地驗證已確認三群組 `validate_engine` 通過、`find_claim_conflicts` 為空、`demand_members` 在 test_toggle 上有 2 個跨群組成員。
- **OR 聚合＋自動 OFF**：引擎 `shared_demand_tick`（`executor.py:153-210`）＝成員 OR 聚合、最後成員釋放 → OFF、重啟解除武裝（armed=False → TRACKED＋suppressed，需明示 re-arm）——與來源 `SharedAlarmOutput` 一致。
- **補水遲滯以 start/stop 雙規則表達**：遲滯帶內兩條件皆 false → 設備 hold（已運轉繼續、新需求不啟動）＝來源 `return requested` 的 hold-in-zone 語義。
- **門檻用 literal**（27/29，對應 `low_water_th`/`high_water_th`），與 M4-A/B 一致；切換時綁定實際門檻 number entities。
- **duration 5s 代來源 qualify／alarm 延遲**（測試速度）；refill-stop duration 0（來源關閉立即）。

## Parity 矩陣（.223，拋棄式 entry）

前置：D5 ON、test_toggle off、水位還原帶內（28）。**Phase 1 啟用 alarm-a＋alarm-b（跨群組），Phase 2 停用告警、啟用 refill。** 觀測＝test_toggle 狀態＋`demands_list` 成員 holds。

### Phase 1 — 共用告警（含邊界＋OR 聚合＋跨群組）

| # | 操作 | 預期 | 驗證點 |
|---|---|---|---|
| S1 | baseline a=28, b=28（帶內） | test_toggle **OFF** | 帶內無需求 |
| S2 | a→26（≤27） | （duration 5s 後）**ON** | 含邊界啟動＋聚合 |
| S3 | a→27（＝27 含邊界下限） | 仍 **ON** | `le` 含等於 |
| S4 | a→28（恢復帶內） | **OFF** | 成員釋放→自動 OFF |
| S5 | a→29（＝29 含邊界上限） | **ON** | `ge` 含等於 |
| S6 | a→28、b→26 | **ON**（b 接手） | 最後成員釋放才 OFF |
| S7 | b→28 | **OFF** | 全恢復 |
| S8 | 兩告警群組同時啟用於同一目標 | group_save 通過＋`demands_list` 顯示 2 成員 | **M4-D 跨群組豁免** |

### Phase 2 — 補水遲滯（含邊界＋hold-in-band）

| # | 操作 | 預期 | 驗證點 |
|---|---|---|---|
| R1 | baseline a=28（帶內） | test_toggle **OFF** | 新需求不啟動 |
| R2 | a→26（≤27） | （5s 後）**ON** | 含邊界啟動 |
| R3 | a→27（＝27） | 仍 **ON** | `le` 含等於 |
| R4 | a→28（帶內） | **hold ON** | 遲滯核心（已運轉繼續） |
| R5 | a→29（＝29） | **OFF**（立即） | 含邊界關閉 |
| R6 | a→28（帶內） | **OFF**（hold） | 新需求不啟動 |
| R7 | a→27（＝27） | （5s 後）**ON** | 第二 episode |

## 差異登記

1. **含邊界 vs band**：來源 `<=`/`>=`；引擎用 `compare le`/`ge`（band 不可用）。✓ 已映射。
2. **遲滯 hold vs episode-latch**：來源連續遲滯控制器；引擎以 start/stop 雙規則（帶內 both false → hold）表達。✓ 已映射（結構差異之解）。
3. **qualify 精度**：來源 `call_later` 精確到期；引擎 duration 閘只在評估時檢查（事件＋15s 收斂 tick）→ 觸發視窗 `delay..delay+15s`。粒度差異（同 M4-A 風扇粒度發現）。
4. **sig 重置**：來源門檻／延遲變更→重設計時；引擎 condition false→重置（門檻變更若使 condition false→重置；若仍 true→since 保留）。細微差異。
5. **fail-closed（液位丟失）**：來源液位 None/<0 → **停止**（fail-closed）；引擎 unavailable → compare False → **hold**（不停）。fixture 的 input_number 恆為數值、parity 無法測此差異；正式切換需加 fail-closed 規則（`state eq unavailable` → off）或接受差異。
6. **auto_master 範圍**：來源 auto_master **不閘控共用告警**（僅 per-tank 角色）；引擎群組停用／auto_master 凍結聚合（含共用）。差異——引擎群組門較嚴（切換時注意）。
7. **disarm/rearm**：來源來源丟失→blocked（rearm_required）、rearm 需健康來源；引擎 M2-E 解除武裝（重啟／來源丟失）＋明示 rearm。引擎 `demand_rearm` 是否檢查來源健康待確認。
8. **cutoff**：來源獨立補水 cutoff 為實體層（獨立於 HA）——**無法搬移**，留在裝置側。
9. **max_runtime**：來源 refill=1800／alarm=300；引擎 `max_runtime_seconds` per rule。切換時綁定 1800／300。
10. **洩漏／電流監控**：`work_current_th`／`test_leak` 為唯讀警報（無做動）——不納入引擎規則集（引擎為控制 lanes）。
11. **entity ID／domain 待確認**：`water_sim_level_a/b` 的 domain（input_number vs sensor）需 parity 時對照 .223 實態確認；規則集以 `input_number.` 為 best guess，不符則修正（compare 語義不受影響）。

## 切換步驟（使用者核準）

1. 前置：rc5（含 M4-D 引擎改動）部署至正式主機。
2. 在正式主機建立 M4D-* 群組：綁定實際液位 sensors＋門檻 number entities（取代 literal）、`max_runtime_seconds` 1800（refill）／300（alarm）。
3. **使用者核準** → 停用 water-control 整合的自動控制（auto_master off 或 unload entry）——**新舊兩套不得同時驅動同一設備**（紀律 §7.4）。
4. 啟用引擎群組＋D5。
5. 觀測（`records_list`＋`demands_list`）確認驅動正常。
6. cutoff 留裝置側（實體層，不受搬移影響）。

## Parity 執行結果

（待 .223 執行後回填——需先確認 `water_sim_level_a/b` 實際 entity ID＋部署 rc5。）