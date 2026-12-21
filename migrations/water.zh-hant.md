# M4-B 水質搬移（uninus-nutrient-tank）

## 來源語義（已驗證，alarm.py＋engine.py＋schema.py）

每個 config entry ＝一個養液桶；綁定 metric sensors（`ph`/`ec`/`do`/`temp`，METRICS）＋level sensor。每個 metric 有 `{metric}_low`／`{metric}_high`／`{metric}_enabled` 門檻；level 有 `level_alarm_low`／`level_alarm_high`。

**告警條件（alarm.py:63-75，strict）**：某 metric 告警當且僅當 `value < low` 或 `value > high`（**嚴格不等於；等於門檻不告警**）。unavailable／非數值／非有限 → `None` → **不告警也不視為正常**（誠實 False，alarm.py:5-7）。level 告警同理（`level < level_alarm_low` → level_low、`level > level_alarm_high` → level_high，嚴格）。

**邊緣觸發（engine.py `compute_actions`，核心）**：每個告警鍵（metric 或 level_low／level_high）比較 prev／cur 布林——**僅在轉換（was ≠ now）時動作**：
- **rising（False→True，告警開始）**：fire `event_type`（預設 `uninus_nutrient_alarm`）；若設 `action_service` 再 call service（佔位符代入）。
- **falling（True→False，恢復）**：fire `recovery_event_type`（預設 `uninus_nutrient_recovery`）；**只 fire event、不 call service**（service 僅告警邊緣，engine.py:16-17、127）。

**payload 契約（engine.py:8-17）**：event data ＝ `{tank_id, tank_name, metric, direction("low"|"high"), state("alarm"|"recovery"), value, threshold}`。direction／threshold 由「被違反的門檻」決定；falling edge 用 prev_values（當前讀值已回到帶內，engine.py:46-48）。

**per-metric enabled**：`{metric}_enabled`（預設 True）可關閉單一 metric 告警。跨欄位驗證：`low < high`（schema.py:215-218）。

## 引擎映射

**每個養液桶一個引擎群組**；每個 metric 一條「告警條件」＋兩條規則（同條件、相反 edge）：

**告警條件 C（合併 OR，巢狀樹）**——對應來源單一告警鍵（ph 鍵＝ph<low OR ph>high）：
```json
{"logic": "any", "children": [
  {"kind": "compare", "sensor": "<metric sensor>", "op": "lt", "target": {"value": <low>}},
  {"kind": "compare", "sensor": "<metric sensor>", "op": "gt", "target": {"value": <high>}}]}
```

**告警規則**（rising edge）：
```json
{"name": "<metric>-alarm", "trigger": "edge", "edge_direction": "rising", "cooldown": 0,
 "conditions": <C>,
 "actions": [{"kind": "fire_event", "event_type": "uninus_nutrient_alarm",
              "data": {"metric": "<metric>", "state": "alarm"}}]}
```

**恢復規則**（falling edge，同條件 C）：
```json
{"name": "<metric>-recovery", "trigger": "edge", "edge_direction": "falling", "cooldown": 0,
 "conditions": <C>,
 "actions": [{"kind": "fire_event", "event_type": "uninus_nutrient_recovery",
              "data": {"metric": "<metric>", "state": "recovery"}}]}
```

**語義對應**：
- 邊緣觸發 ↔ 引擎 `edge` trigger（rising＝告警、falling＝恢復）；edge 規則**不可有 duration>0**（rules.py:341-348），重複限制靠 cooldown。
- `fire_event` 非 ACTUATION_KIND → **judgment lane**（rules.py:141-145）→ 不受 D5 開門（D5 只閘裝置動作；audit trail 不受閘，const.py:78-80）。故水質告警 parity 與 D5 狀態無關。
- 感測器中途 unavailable → level False → falling edge → 恢復觸發 ✓（README 關鍵結論）。
- 門檻來源：parity 用 literal（ph 5.5/6.0、ec 0.8/0.9＝core11 現值）；切換時直接參照現有 threshold entities（`number.core11_*_{ph,ec}_{low,high}`，單一真相來源、不搬門檻）。

## Parity 矩陣（.223 fixtures）

fixtures：ph＝`input_number.sim_n11_fd477d68cb_ph_source`（0..14，現 5.7）、ec＝`input_number.sim_n11_fd477d68cb_ec_source`（0..2，現 0.86）。門檻 literal：ph 5.5/6.0、ec 0.8/0.9。觀測：引擎 records（fire_event executed）＋規則 fired 事件。規則集：`water.parity.json`。

| # | 設定 | 預期 | 語義 |
|---|---|---|---|
| 1 | ph=5.8（帶內）、ec=0.86 | 無告警 | baseline：帶內不告警 |
| 2 | ph→5.0（<5.5） | **ph-alarm** fires | rising edge：低側告警 |
| 3 | ph→5.8（回帶內） | **ph-recovery** fires | falling edge：恢復（只 event） |
| 4 | ph→5.5（等於 low） | 無告警 | strict 邊界：等於門檻不告警 |
| 5 | ph→6.5（>6.0） | **ph-alarm** fires | rising edge：高側告警（同條件） |
| 6 | ph→5.8（回帶內） | **ph-recovery** fires | falling edge：恢復 |
| 7 | ec→0.5（<0.8） | **ec-alarm** fires | rising edge |
| 8 | ec→0.86（回帶內） | **ec-recovery** fires | falling edge |
| 9 | ph=5.0 後 → unavailable | recovery fires（level False→falling） | fail-closed；input_number 無 unavailable 態 → live 略，語義由 NO_READING＋edge 分析保證 |

## Parity 執行結果（.223 實機，2026-12-22）

拋棄式 entry `01MACSX13X4Q1DTR9P27J7KED2`、群組 `M4B-water-parity`（`6ffa87e6a023`）、D5 on、風扇群組已停用。**規則集通過引擎驗證**（edge 規則＋fire_event 動作合法）。**7/7 通過**（觀測：edge 觸發立即、records ts 偵測）：

| 矩陣# | 結果 | 實測 |
|---|---|---|
| 1 baseline 帶內 | ✓ | ph=5.8、ec=0.86 → 無告警（waterRecords=0） |
| 2 ph 低側告警 | ✓ | ph→5.0（<5.5）→ ph-alarm（rising） |
| 3 ph 恢復 | ✓ | ph→5.8 → ph-recovery（falling） |
| 4 ph 等於門檻 | ✓ | ph→5.5 → 無告警（strict 邊界） |
| 5 ph 高側告警 | ✓ | ph→6.5（>6.0）→ ph-alarm |
| 6 ph 恢復2 | ✓ | ph→5.8 → ph-recovery |
| 7 ec 低側告警 | ✓ | ec→0.5（<0.8）→ ec-alarm（無 ph 交叉觸發） |
| 8 ec 恢復 | ✓ | ec→0.86 → ec-recovery |
| 9 unavailable | 略 | input_number 無 unavailable 態；fail-closed 保證 |

**清理狀態**：水質群組已停用、fixtures 還原（ph=5.8、ec=0.86 帶內）；使用者 entry `01MACPYDC9909TE5ZJZ9JDF8S2` 完整。測試 entry 無法經 API 刪除 → 需經 Integrations UI。

## 差異登記（切換時使用者裁定）

1. **佔位符／payload 差異**：合併 OR 條件下，引擎無法從單一條件判斷 direction（low/high）與被違反的 threshold → parity 的 fire_event data 用 literal（metric/state）。切換時若要完整 payload（direction/threshold/value），需**每 direction 一條規則**（ph-low、ph-high 分開），代價＝規則數倍增＋跨帶跳躍語義差異（見 #2）。引擎可填的佔位符：{value}/{sensor}/{current}；{direction}/{threshold}/{state}/{metric} 在合併條件下不確定。
2. **跨帶跳躍 quirk**：來源單一 ph 鍵，若 ph 從 <5.5 直接跳到 >6.0（was=True、now=True）→ **無動作**（無邊緣）。合併 OR edge 條件**重現此 quirk**（OR 由 True→True 無邊緣）✓。若改用 per-direction 規則，會變成 low-recovery＋high-alarm（差異）。→ **選合併 OR 以保 timing 忠實**。
3. **action_service 映射**：來源告警邊緣可 call `action_service`（佔位符代入 action_data）；引擎對應 `service_call` action（同佔位符）。恢復邊緣**只 event、無 service**——引擎恢復規則只放 fire_event ✓。parity 未設 service_call（純告警事件）；切換時照來源 action_service 配置。
4. **unavailable／do／temp／level**：input_number fixtures 無 unavailable 態 → #9 live 略（fail-closed 由引擎 NO_READING const.py:62＋README edge 分析保證）。do／temp 無 fixtures（pattern 同 ph/ec）。level 告警屬 M4-D 補水範疇（refill band），不在 M4-B。
5. **event_enabled／per-metric enabled**：來源可關閉單一 metric 告警；引擎對應＝停用該 metric 的兩條規則（group 內 per-rule enabled）。切換時映射文件化。

## 切換步驟（使用者核准）

1. 使用者審閱 parity 結果
2. 每個養液桶 entry：建立引擎群組（每 metric 告警＋恢復兩條 edge 規則），條件綁定真實 metric sensors＋門檻 entities（`number.core11_*`）
3. 使用者停用 nutrient tank 告警動作（event_enabled off 或停用 entry）——**先停舊再啟新**（不得同時 fire 同一告警）
4. （judgment lane 不受 D5 閘；仍建議 D5 on 以-consistent-）
5. 觀察引擎在門檻 crossings fire 告警／恢復事件
6. 舊整合去留＝per-專案決定（除役 or 僅供顯示）