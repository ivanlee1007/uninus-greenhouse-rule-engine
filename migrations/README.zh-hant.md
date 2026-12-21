# M4 四專案搬移計畫

決策 5：四個來源專案的實際控制邏輯搬上引擎。搬移＝把每個專案的比對／做動行為重建成引擎規則集，經 parity 驗證後由**使用者核准**切換。引擎永不編輯使用者現有自動化；停用舊邏輯是使用者（或明確核准後）的步驟。

## 紀律（計劃 §7）

1. 先在測試機（.223）以 fixture／模擬感測器重建並驗證 parity（對照來源專案語義）。
2. parity 通過後，切換（停用舊邏輯、啟用引擎規則）是**使用者核准**的步驟，逐專案進行。
3. 舊整合的去留（除役 vs 僅供顯示）為 per-專案決定。
4. 搬移期間新舊兩套**不得同時驅動同一設備**。
5. 拋棄式 entry 測完即清；絕不觸碰 .222；使用者 entry（01MACPYDC9909TE5ZJZ9JDF8S2）不可刪。

## 子里程碑狀態

| 子項 | 專案 | 狀態 | 引擎改動需求 |
|---|---|---|---|
| M4-A | 風扇 `uninus-greenhouse-fan` | 語義驗證✓、規則集✓、parity ✓（7/7） | 無 |
| M4-B | 水質 `uninus-nutrient-tank` | 語義驗證✓、edge 配對確認✓、規則集✓、parity ✓（7/7） | 無（佔位符差異需文件化） |
| M4-C | 遮陰 `uninus-greenhouse-causal-card` | **暫緩**——遮陰正式主機在另一臺獨立機器（非 .222/.223、無法存取），時間參數俟使用者提供 | 無（duration 由使用者提供） |
| M4-D | 補水 `uninus-water-control` | 語義驗證✓（含邊界關鍵發現）、**引擎改動✓**（shared_demand 跨群組豁免、266 測試綠）、**規則集✓**（`refill.parity.json`＋`refill.zh-hant.md`；三群組本地驗證通過——跨群組豁免＋含邊界 le/ge＋遲滯 start/stop；字面門檻執行前修正為公尺尺度 1.0/2.0）、**parity ✓（15/15，2026-12-22，.223 rc5）** | 已完成——獨佔閘放行 shared_demand 跨群組聲明 |

## 關鍵驗證結論（對照原始碼，2026-12-22）

- **引擎 edge 語義**（`edge_fires`，engine.py:233-241）：以 level 轉換觸發——falling-edge 規則在 level True→False 時 fires（即便當前條件為假）。水質的告警／恢復配對（同條件、相反 edge）完全可表達；感測器中途 unavailable → level False → falling edge → 恢復觸發 ✓。
- **嵌套條件樹**：`ConditionGroup.children` 可為巢狀 group（rules.py:73、evaluate_node 遞迴 all/any）——風扇的 AND(OR) 結構可表達。
- **band 邊界**（test_boundary_strictness 釘死）：below＝嚴格 `<`、above＝嚴格 `>`、in＝含端點。
- **補水告警／refill 邊界為含邊界**（`<=`/`>=`，alarm_group.py:48-52＋測試）——與文件宣稱的 strict 矛盾，**以程式碼為準**；引擎 parity 須用 compare `le`/`ge`（不可用 band）。
- **風扇狀態門控**（controller.py:101）：fan_state=='off'→OR-on（嚴格 `>`）；=='on'→AND-off（`<=`）；policy 強制 off<=on → 兩規則互斥、first-match 平凡成立。
- **水質 strict 越界**（alarm.py:63-75）：`value < low` 或 `value > high`，等於門檻不告警——引擎 compare `lt`/`gt` 直接對應 ✓。
- **M4-D 實測發現**（2026-12-22，.223 rc5）：demand 聚合為 level 驅動——ON/OFF 於狀態變更評估時即由 `demand_tick` 聚合（成員 holds＝新鮮 level match），成員規則 duration 只影響觸發記錄；新 demand 預設解除武裝，須明示 `demand_rearm`（parity 前置）；獨佔閘不豁免停用群組（遺留停用群組佔用目標會阻擋新保存）。詳見 `refill.zh-hant.md`。

## 完整語義萃取（subagent 報告）

四份完整萃取（含 file:line 引用）存於 delegation transcripts：
- 遮陰：`C:\Users\ivanl\AppData\Local\hermes\cache\delegation\live\deleg_4c3a4152\task-0.log`
- 補水：`...\task-1.log`＋`subagent-summary-1-20261222_011550_852649.txt`
- 風扇：`...\task-2.log`
- 水質：`...\task-3.log`

## .223 fixture 清單（既有，來自來源專案）

- 風扇：`greenhouse_fans_temperature_on/off` (32/22)、`humidity_on/off` (85/64)、`cfan_*`、`ji_xian_ce_shi_*`、`xun_huan_shan_*` 門檻 entities；無 fan.* 實體（用 switch/input_boolean proxy）
- 補水：`water_sim_level_a/b`、`high_water_th` (29)、`low_water_th` (27)、`work_current_th`、`test_leak`
- 水質：`sim_n11_fd477d68cb_{ec,level,ph}_source`（nutriculture Core11 純 SIM 無實體輸出 entry）
- 遮陰：`uninus_weather_card_test_illuminance` (16700)、`uninus_rollup_test_*` open/close states；`cover.relay_4fa5_cover0` unavailable
- 通用：`uninus_weather_card_test_temperature` (28.6, -20..60)、`test_humidity` (31)、`test_toggle` (off)、`test_leak` (on)

## .223 live 整合（parity 上下文）

water ×2（東區/西區）、fan ×3（Greenhouse fans/循環扇/極限測試）、nutrient_tank ×1（東1桶）、nutriculture ×4（含純 SIM）、irrigation ×1、rollup_causal ×1（M8 源）、rule_engine ×1（使用者 entry）。**遮陰為純卡片專案**（無整合 entry，邏輯在前端 JS，執行在外部 automation）。