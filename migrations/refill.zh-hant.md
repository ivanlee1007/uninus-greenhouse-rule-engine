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
| M4D-alarm-a | tank-a-alarm | `level_a le 1.0` OR `level_a ge 2.0`（含邊界，duration 5） | `shared_demand_on` → test_toggle | 共用告警成員 a |
| M4D-alarm-b | tank-b-alarm | `level_b le 1.0` OR `level_b ge 2.0`（含邊界，duration 5） | `shared_demand_on` → test_toggle | 共用告警成員 b |
| M4D-refill | refill-start | `level_a le 1.0`（duration 5） | `device_turn_on` → test_toggle | 補水啟動（含邊界＋qualify） |
| M4D-refill | refill-stop | `level_a ge 2.0`（duration 0） | `device_turn_off` → test_toggle | 補水關閉（含邊界，立即） |

- **含邊界用 `compare le`/`ge`，不用 band**：band 的 below/above 為嚴格 `<`/`>`（`test_boundary_strictness` 釘死），無法表達 `<=`/`>=`。
- **共用告警跨群組**：alarm-a 與 alarm-b 各為一群組、同一 `shared_demand_on` 目標（test_toggle）——這正是 M4-D 引擎改動（`SHARED_DEMAND_KINDS` 跨群組豁免）的驗證場景；本地驗證已確認三群組 `validate_engine` 通過、`find_claim_conflicts` 為空、`demand_members` 在 test_toggle 上有 2 個跨群組成員。
- **OR 聚合＋自動 OFF**：引擎 `shared_demand_tick`（`executor.py:153-210`）＝成員 OR 聚合、最後成員釋放 → OFF、重啟解除武裝（armed=False → TRACKED＋suppressed，需明示 re-arm）——與來源 `SharedAlarmOutput` 一致。
- **補水遲滯以 start/stop 雙規則表達**：遲滯帶內兩條件皆 false → 設備 hold（已運轉繼續、新需求不啟動）＝來源 `return requested` 的 hold-in-zone 語義。
- **門檻用 literal（1.0/2.0 公尺）**，與 M4-A/B 一致；切換時綁定實際門檻 number entities。⚠ 原規劃的 27/29 來自 `low_water_th`/`high_water_th` 的 0–100 尺度，但 fixture `water_sim_level_a/b` 為 0–3 m（step 0.05）——27/29 超出量程會被 `set_value` 靜默拒絕，且 `le 27` 對 0–3 值恆真；執行前已修正為公尺尺度（`refill.parity.json` 同步修正）。
- **duration 5s 代來源 qualify／alarm 延遲**（測試速度）；refill-stop duration 0（來源關閉立即）。

## Parity 矩陣（.223，拋棄式 entry）

前置：D5 ON、test_toggle off、水位還原帶內（1.5；fixture 原值 1.4/1.8 亦在帶內，等價）。**新 demand 預設解除武裝（M2-E 設計）——group_save 後須先以 `demand_rearm` 明示武裝**。**Phase 1 啟用 alarm-a＋alarm-b（跨群組），Phase 2 停用告警、啟用 refill**；Phase 1 期間 refill 群組先以停用狀態保存（避免 refill-start 同時驅動 test_toggle），Phase 2 以 `group_set` 互換。觀測＝test_toggle 狀態＋`demands_list` 成員 holds。

### Phase 1 — 共用告警（含邊界＋OR 聚合＋跨群組）

| # | 操作 | 預期 | 驗證點 |
|---|---|---|---|
| S1 | baseline a=1.5, b=1.5（帶內） | test_toggle **OFF** | 帶內無需求 |
| S2 | a→0.8（≤1.0） | **ON** | 含邊界啟動＋聚合 |
| S3 | a→1.0（＝1.0 含邊界下限） | 仍 **ON** | `le` 含等於 |
| S4 | a→1.5（恢復帶內） | **OFF** | 成員釋放→自動 OFF |
| S5 | a→2.0（＝2.0 含邊界上限） | **ON** | `ge` 含等於 |
| S6 | b→0.8、再 a→1.5（反向順序，避免中間 OFF） | **ON**（b 接手） | 最後成員釋放才 OFF |
| S7 | b→1.5 | **OFF** | 全恢復 |
| S8 | 兩告警群組同時啟用於同一目標 | group_save 通過＋`demands_list` 顯示 2 成員 | **M4-D 跨群組豁免** |

### Phase 2 — 補水遲滯（含邊界＋hold-in-band）

| # | 操作 | 預期 | 驗證點 |
|---|---|---|---|
| R1 | baseline a=1.5（帶內） | test_toggle **OFF** | 新需求不啟動 |
| R2 | a→0.8（≤1.0），6s 後 nudge→0.85 | **ON** | 含邊界啟動 |
| R3 | a→1.0（＝1.0） | 仍 **ON** | `le` 含等於 |
| R4 | a→1.5（帶內） | **hold ON** | 遲滯核心（已運轉繼續） |
| R5 | a→2.0（＝2.0） | **OFF**（立即） | 含邊界關閉 |
| R6 | a→1.5（帶內） | **OFF**（hold） | 新需求不啟動 |
| R7 | a→1.0（＝1.0），6s 後 nudge→0.95 | **ON** | 第二 episode |

## 差異登記

1. **含邊界 vs band**：來源 `<=`/`>=`；引擎用 `compare le`/`ge`（band 不可用）。✓ 已映射。
2. **遲滯 hold vs episode-latch**：來源連續遲滯控制器；引擎以 start/stop 雙規則（帶內 both false → hold）表達。✓ 已映射（結構差異之解）。
3. **qualify 精度**：來源 `call_later` 精確到期；引擎 duration 閘只在評估時檢查（事件＋15s 收斂 tick）→ 觸發視窗 `delay..delay+15s`。粒度差異（同 M4-A 風扇粒度發現）。parity 實測（R2/R7）：nudge 供給評估點，set 後約 6.1s 觸發（records ts−since）；duration 0 規則（refill-stop）於狀態變更評估立即觸發（since 與觸發 ts 同秒）。
4. **sig 重置**：來源門檻／延遲變更→重設計時；引擎 condition false→重置（門檻變更若使 condition false→重置；若仍 true→since 保留）。細微差異。
5. **fail-closed（液位丟失）**：來源液位 None/<0 → **停止**（fail-closed）；引擎 unavailable → compare False → **hold**（不停）。fixture 的 input_number 恆為數值、parity 無法測此差異；正式切換需加 fail-closed 規則（`state eq unavailable` → off）或接受差異。
6. **auto_master 範圍**：來源 auto_master **不閘控共用告警**（僅 per-tank 角色）；引擎群組停用／auto_master 凍結聚合（含共用）。差異——引擎群組門較嚴（切換時注意）。
7. **disarm/rearm**：來源來源丟失→blocked（rearm_required）、rearm 需健康來源；引擎 M2-E 解除武裝（重啟／來源丟失）＋明示 rearm。引擎 `demand_rearm` 是否檢查來源健康待確認。
8. **cutoff**：來源獨立補水 cutoff 為實體層（獨立於 HA）——**無法搬移**，留在裝置側。
9. **max_runtime**：來源 refill=1800／alarm=300；引擎 `max_runtime_seconds` per rule。切換時綁定 1800／300。
10. **洩漏／電流監控**：`work_current_th`／`test_leak` 為唯讀警報（無做動）——不納入引擎規則集（引擎為控制 lanes）。
11. **entity ID／domain**：✓ 已確認——`input_number.water_sim_level_a/b`（0–3 m，step 0.05）為液位來源，`sensor.water_sim_depth_a/b` 為鏡像感測器。**另發現量程不一致**：原字面門檻 27/29（0–100 尺度，來自 `low_water_th`/`high_water_th`）對 fixture 超出量程、會被 `set_value` 靜默拒絕；已修正為 1.0/2.0 公尺（parity 以修正值執行）。
12. **demand 聚合為 level 驅動**（新發現）：ON/OFF 轉換在狀態變更評估時即由 `demand_tick` 聚合（成員 holds＝`snapshot_for` 的新鮮 level match），成員規則的 duration 閘只影響觸發記錄與 hit-path 觸發——parity 實測 S2 的 ON 於 set 後 ≤3s 出現（早於原矩陣「duration 5s 後」註記）。與來源 `SharedAlarmOutput`「demanding 非空 → start」語義一致（來源告警延遲於合成單槽通常為立即）。
13. **新 demand 預設解除武裝**（M2-E 設計，前置條件）：第一個 episode 前須以 `demand_rearm` 明示武裝，否則成員命中只被追蹤（suppressed）。parity 前置已含此步。
14. **獨佔閘不豁免停用群組**（新發現）：M4A-fan-parity 遺留群組（停用）佔用 test_toggle（device 宣告），阻擋 M4D-refill 保存——行為正確（停用群組可隨時重新啟用，宣告仍有效），但測試 entry 於 parity 前須清理遺留群組。遺留群組定義存於 `migrations/fan.parity.json`，可隨時還原。

## 切換步驟（使用者核準）

1. 前置：rc5（含 M4-D 引擎改動）部署至正式主機。
2. 在正式主機建立 M4D-* 群組：綁定實際液位 sensors＋門檻 number entities（取代 literal）、`max_runtime_seconds` 1800（refill）／300（alarm）。
3. **使用者核準** → 停用 water-control 整合的自動控制（auto_master off 或 unload entry）——**新舊兩套不得同時驅動同一設備**（紀律 §7.4）。
4. 啟用引擎群組＋D5。
5. 觀測（`records_list`＋`demands_list`）確認驅動正常。
6. cutoff 留裝置側（實體層，不受搬移影響）。

## Parity 執行結果

**2026-12-22，.223（HA 2026.12.3），rc5（v0.3.0-rc5）部署並重新啟動 core；測試 entry `01MACSX13X4Q1DTR9P27J7KED2`（D5 ON）。15/15 全數通過。**

群組 ID：M4D-alarm-a `42dbed6bb874`、M4D-alarm-b `72d91c19658b`、M4D-refill `da2dc5e185a2`——測畢全部停用、entry 保留（同 M4-A/B 先例；demand 已解除武裝）。

### Phase 1 — 共用告警（S1–S8）✓ 8/8

| # | 實際操作 | 實際觀測 | 結果 |
|---|---|---|---|
| S1 | a=1.4、b=1.8（fixture 原值，帶內） | toggle off；demand_on=false、armed=true、兩成員 matched=false | ✓ |
| S2 | a→0.8 | toggle on（讀回 ≤3s）；demand_on=true；tank-a-alarm matched | ✓ |
| S3 | a→1.0（＝下緣） | toggle 仍 on；tank-a-alarm matched=true（`le` 含邊界） | ✓ |
| S4 | a→1.5（帶內） | toggle off；demand_on=false；無 matched 成員（最後成員釋放 → OFF） | ✓ |
| S5 | a→2.0（＝上緣） | toggle on；tank-a-alarm matched=true（`ge` 含邊界） | ✓ |
| S6 | 先 b→0.8、再 a→1.5 | 兩成員 matched → on；a 釋放後 matched 僅 tank-b-alarm、持續 on（b 接手，無中間 OFF） | ✓ |
| S7 | b→1.5 | toggle off；全釋放 | ✓ |
| S8 | alarm-a／alarm-b 相繼保存於同一目標 | 兩次 group_save 均成功（rc4 會以 claim_conflict 拒絕）；demands_list 顯示 2 個跨群組成員 | ✓ |

觸發記錄稽核：tank-a-alarm fired=1（`shared_demand_on:tracked`——觸發時 demand 已由 level 驅動路徑 ON，hit-path 登記為 tracked，無重複 turn_on）。

### Phase 2 — 補水遲滯（R1–R7）✓ 7/7

| # | 實際操作 | 實際觀測 | 結果 |
|---|---|---|---|
| R1 | a=1.5（帶內） | toggle off；since=null、fired=0 | ✓ |
| R2 | a→0.8，6s 後 nudge→0.85 | refill-start fired=1、`device_turn_on:executed`；toggle on（since→觸發 ts ≈ 6.1s，nudge 供給評估點） | ✓ |
| R3 | a→1.0（＝下緣） | toggle 仍 on；matched.start=true（`le` 含邊界）；since 保留（episode 延續、fired 仍 1，無重複觸發） | ✓ |
| R4 | a→1.5（帶內） | toggle **on**（遲滯核心：已運轉繼續）；兩規則 matched=false；since=null、episode=false（episode 重置） | ✓ |
| R5 | a→2.0（＝上緣） | toggle off（立即）；matched.stop=true（`ge` 含邊界）；refill-stop fired=1、`device_turn_off:executed`（duration 0，since 與觸發 ts 同秒） | ✓ |
| R6 | a→1.5（帶內） | toggle off（hold：新需求不啟動）；stop episode 重置 | ✓ |
| R7 | a→1.0，6s 後 nudge→0.95 | refill-start fired=2（第二 episode）、`device_turn_on:executed`；toggle on | ✓ |

觸發記錄稽核：refill-start ×2（ts−since 各約 6.1s，nudge 驅動）、refill-stop ×1（立即）。

### 執行備註（與原規劃差異）

1. 量程修正（差異登記項 11）：字面門檻 27/29 → 1.0/2.0 公尺；矩陣步驟隨之重標（26→0.8、27→1.0、28→1.5、29→2.0）。
2. S1 基準採 fixture 原值（1.4/1.8，帶內），與矩陣之帶內基準等價。
3. S6 採反向順序（先 b→0.8、再 a→1.5）：驗證「b 接手」而無中間 OFF；「最後成員釋放 → OFF」語義由 S4 獨立驗證。
4. demand_rearm 前置（差異登記項 13）：group_save 後武裝、測畢解除武裝。
5. M4A-fan-parity 遺留群組已刪除（差異登記項 14）。
6. Phase 區隔：refill 群組於 Phase 1 以停用狀態保存；Phase 2 以 group_set 互換（停用告警 ×2、啟用 refill）。
7. nudge＝M4 playbook 之評估點供給技術（重設為相鄰帶內值以觸發狀態變更評估）。

### 切換就绪

parity 通過。切換（停用 water-control 自動控制 → 引擎群組綁定實際液位 sensors＋門檻 entities、max_runtime 1800/300 → 啟用引擎群組＋D5）候使用者核準——見上方「切換步驟」。紀律：新舊兩套不得同時驅動同一設備。