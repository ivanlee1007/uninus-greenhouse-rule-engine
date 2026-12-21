# M4-A 風扇搬移（uninus-greenhouse-fan）

## 來源語義（已驗證，controller.py:101＋const.py:6-13＋測試）

一個 config entry ＝一個 control group；群組共用 policy：`temperature_on/off`、`humidity_on/off`、`duration_seconds`（預設 120，整數 0..86400）。每臺裝置綁定一個輸出（fan.*/switch.*）＋一對溫濕度 sensor。評估週期 5 秒（SCAN_SECONDS=5）。

**核心決策（狀態相依兩分支，controller.py:101）**：
- `fan_state == 'off'` 時只算 ON 規則：`desired='on'` 當且僅當 `T > temperature_on OR H > humidity_on`（**嚴格 >、OR**）
- `fan_state == 'on'` 時只算 OFF 規則：`desired='off'` 當且僅當 `T <= temperature_off AND H <= humidity_off`（**<=、AND**）
- policy 強制 `off <= on` → 兩規則在閾值層面互斥 → first-match firewall 平凡成立（順序無關）

**duration 閘**：每裝置獨立 pending/since；條件須「連續」成立 `duration_seconds` 才驅動（elapsed >= duration）；任何中斷**完全重置**計時器（條件不成立、desired 翻轉、sensor/輸出不可用、manual、policy 變更、服務失敗）。duration=0 → 下一次評估立即動作。

**unknown 暫停自動**：輸出狀態非 on/off → 該裝置自動暫停（fan_unavailable）、計時器重置、不動作；手動指令仍允許。sensor unknown/unavailable/非有限/錯誤單位/device_class → sensor_unavailable 暫停。暫停為每裝置粒度。

**回授**：無 confirmation 機制——每 tick 重讀實際輸出狀態再計算；服務失敗 → action_failed + reset；**未確認的動作在完整 duration 後重新觸發**（duration 兼作重試間隔）。

**per-device hold（manual_modes）**：持久化 `{輸出: 'on'|'off'}`、survives restart；只暫停該裝置自動；resume 只清 hold 不自動驅動；全域 manual 時拒絕 resume；全域 auto 一個交易清除所有 hold。

**全域 control_mode**：manual＝維持目前輸出、不呼叫任何服務；auto＝清除所有 hold＋重置計時器、無立即驅動。

**無 cooldown、無 edge、無 max_runtime**。跨群組獨佔：each output 只屬一個 group。

## 引擎映射

**每臺風扇一個引擎群組**（計劃 open item #2 的「每風扇一個群組」映射）：
- 群組 `auto_master` ＝ per-device hold（manual 暂停該裝置自動）
- entry 級 D5 ＝ 全域 control_mode
- 每裝置兩條規則（ON 前 OFF 後；狀態門控互斥）：

**ON 規則**（巢狀樹：state eq off AND (T gt T_on OR H gt H_on)）：
```json
{"name": "fan-ON", "trigger": "level", "cooldown": 0, "duration_seconds": <policy duration>,
 "conditions": {"logic": "all", "children": [
   {"kind": "state", "sensor": "<輸出entity>", "op": "eq", "value": "off"},
   {"logic": "any", "children": [
     {"kind": "compare", "sensor": "<T sensor>", "op": "gt", "target": {"entity": "<T_on entity>"}},
     {"kind": "compare", "sensor": "<H sensor>", "op": "gt", "target": {"entity": "<H_on entity>"}}]}]},
 "actions": [{"kind": "device_turn_on", "target": "<輸出entity>"}]}
```

**OFF 規則**（state eq on AND (T le T_off AND H le H_off)）：
```json
{"name": "fan-OFF", "trigger": "level", "cooldown": 0, "duration_seconds": <policy duration>,
 "conditions": {"logic": "all", "children": [
   {"kind": "state", "sensor": "<輸出entity>", "op": "eq", "value": "on"},
   {"logic": "all", "children": [
     {"kind": "compare", "sensor": "<T sensor>", "op": "le", "target": {"entity": "<T_off entity>"}},
     {"kind": "compare", "sensor": "<H sensor>", "op": "le", "target": {"entity": "<H_off entity>"}}]}]},
 "actions": [{"kind": "device_turn_off", "target": "<輸出entity>"}]}
```

門檻來源：切換時直接參照 fan 現有的 number entities（單一真相來源，不搬門檻）。引擎的 state 條件對任何 entity 有效（`str(current) == value`）；輸出自身狀態變更會觸發重評估（referenced_entities 含條件感測器＋目標）。

## Parity 矩陣（.223 fixtures，duration 5s 替代 120s）

fixtures：T＝`input_number.uninus_weather_card_test_temperature`（-20..60）、H＝`input_number.uninus_weather_card_test_humidity`、輸出 proxy＝`input_boolean.test_toggle`。門檻用 literal（29/25/93.4/81＝fan 預設）。規則集：`fan.parity.json`。

| # | 設定 | 預期 | 語義 |
|---|---|---|---|
| 1 | toggle off、T=35、H=31、等 >5s | toggle **on** | OR-on：單一超標（T>29）即觸發 |
| 2 | toggle off、T=20、H=95、等 >5s | toggle **on** | OR-on：H>93.4 觸發 |
| 3 | toggle off、T=27、H=50、等 >5s | toggle 維持 off | deadband：兩側皆未達 → 無動作 |
| 4 | toggle on、T=20、H=50、等 >5s | toggle **off** | AND-off：兩讀值皆 <= off 門檻 |
| 5 | toggle on、T=27、H=50、等 >5s | toggle 維持 on | AND-off：T>25 → 不 off |
| 6 | toggle off、T=35 → <5s 內改 T=20 → 再改 T=35 | toggle 維持 off（重新計時） | duration 中斷完全重置 |
| 7 | toggle on、T=20、H=95、等 >5s | toggle 維持 on | AND-off：H>81 → 高濕阻止關閉 |
| 8 | unknown 輸出暫停 | （live 略——input_boolean 無 unavailable 態；語義由 fail-closed 保證：state eq 不匹配 → 暫停） | fail-closed |

## Parity 執行結果（.223 實機，2026-12-22）

拋棄式 entry `01MACSX13X4Q1DTR9P27J7KED2`、群組 `M4A-fan-parity`（`ee3b68d4bd33`）、duration 5s＋nudge（重設 T 值提供評估點）。**7/7 通過**：

| 矩陣# | 結果 | 實測 |
|---|---|---|
| 1 OR-on（T） | ✓ | T=35>29 → toggle on |
| 2 OR-on（H） | ✓ | H=95>93.4 → toggle on |
| 3 deadband | ✓ | T=27、H=50 → 維持 off |
| 4 AND-off 觸發 | ✓ | T=20≤25、H=50≤81 → toggle off |
| 5 AND-off 被 T 阻擋 | ✓ | T=27>25 → 維持 on |
| 6 duration 中斷重置 | ✓ | 見下 |
| 7 AND-off 被 H 阻擋 | ✓ | H=85>81 → 維持 on |
| 8 unknown 暫停 | 略 | input_boolean 無 unavailable 態；fail-closed 保證 |

**#6 duration 重置（實測確認）**：中斷（T 35→20）→ `since=null`（engine.py:411，level false 清除）；重入（T→35）→ 新時間戳；episode2 早期（~4.5s）未觸發、後期（~8s）觸發 → **重置模型成立、排除累計模型**。（早先一次觀測失敗為測試腳本計時假象——nudge/等待與引擎評估競合；乾淨量測後確認重置正確。）

**粒度發現（正式切換需注意）**：引擎 duration 閘只在「評估時」檢查（事件驅動＋15s convergence tick），非到期瞬間觸發。正式風扇 duration 120s → 觸發視窗 120–135s（fan 來源 5s 掃描為 120–125s），差異 ≤15s。→ 對應差異登記 #2；正式切換建議 duration ≥30s 或接受粒度。

**清理狀態**：fixtures 已還原（T=28.6、H=31、toggle off）；使用者 entry `01MACPYDC9909TE5ZJZ9JDF8S2` 完整（D5 off、M8 群組 `a28695e74f2b`）。**測試 entry 無法經 API 刪除**（HA 無公開刪除端點，DELETE／POST 均 404）→ 需經 Integrations UI 刪除，或先停用群組避免干擾共用 fixtures。

## 差異登記（切換時使用者裁定）

1. **未確認重試**：fan 在輸出未變時等完整 duration 後重新觸發；引擎 episode latch 在 episode 內不重發（須條件釋放再進入）。→ 切換後 turn_on 失敗不會重試，直到條件離開再回來。
2. **掃描粒度**：fan 5s；引擎事件驅動＋15s convergence tick。duration 精度 ±15s → parity 用 5s duration 時精確，正式切換建議 duration >= 30s 或接受粒度。
3. **全域 manual 語義**：fan manual 同時重置 per-device 計時器＋拒絕 resume；引擎 D5 off ＝控制軌不可執行（hit 仍記錄、不驅動）。淨效果相似（無驅動），resume 細節不同。
4. **sensor 單位/device_class 驗證**：fan 拒絕錯誤標籤 sensor（°F）；引擎不驗證單位。→ 切換時文件化「引擎信任 entity 設定」。
5. **per-device hold 持久化**：fan manual_modes persists；引擎 auto_master（group flag）persists ✓ 等價（每裝置一群組映射）。

## 切換步驟（使用者核准）

1. 使用者審閱 parity 結果
2. 每個 fan entry：建立引擎群組（每裝置一個），規則參照 fan 現有門檻 entities＋輸出 entities
3. 使用者停用 fan 自動（control_mode manual 或停用 entry）——**先停舊再啟新**（不得同時驅動）
4. 啟用引擎 D5＋群組 auto_master
5. 觀察引擎在閾值 crossings 驅動輸出
6. 舊整合去留＝per-專案決定（除役 or 僅供顯示）