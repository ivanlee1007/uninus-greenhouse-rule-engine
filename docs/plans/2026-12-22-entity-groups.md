# Entity 群組（action 端具名成員群組）實作計畫

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** 讓使用者把多個 entity 定義成一個具名「群組」，規則 action 選一個群組別名即可驅動全部成員（例：「下雨關閉全部上捲揚」從 7 筆 action 變成 1 筆），减少設定筆數並提升便利性。

**Architecture:** 群組是引擎端一等公民的具名物件（與 thresholds／demands 同層儲存），action 新增可選 `group` 欄位（與 `target` 互斥）；`build_dispatch_plan` 在純核心把群組 action 展開成成員清單（隨 step 携帶），HA shell 逐成員執行＋群組層級 on_failure＋全部成員達標的反饋判定；互斥閘門與最長運轉追蹤逐成員化。卡片新增「Entity 群組」分頁＋multi-select picker＋action 目標 entity／群組切換。

**Tech Stack:** 後端 Python（HA custom integration，純核心 unittest＋薄 shell 實機驗證）；卡片 JS（esbuild＋node --test）；雙 repo：`uninus-greenhouse-rule-engine`（整合）＋`uninus-greenhouse-rule-engine-card`（卡片）。

**基線（2026-12-22，計畫提交前已跑）：** 後端 `python -m unittest discover -s tests` → 259 passed；卡片 `npm test` → 32 passed。兩 repo 工作區干淨。

---

## 已核定決策（使用者 2026-12-22 拍板）

1. **失敗政策**：群組層級統一 `on_failure`（stop＝第一個成員失敗即停發剩餘成員；continue＝全部發完）。已發出的服務無法收回。
2. **反饋確認**：全部成員達標才算 confirmed（任一成員 unconfirmed → 整組 unconfirmed；紀錄逐成員顯示）。
3. **管理面**：新分頁「實體群組」（user 2026-12-22  重新命名；原名「Entity 群組」）。
4. **範圍**：v1 只做 action 端群組（條件端不動）。
5. **UI 用詞**：「群組」。

## Frozen decisions（★ 需使用者核可後才動工）

- ★1 **命名共存**：新分頁標題「實體群組」（user 2026-12-22 自「Entity 群組」重新命名）；內文短稱「群組」（規則鏈的「規則群組」不動）。action 目標切換 labelled「實體／群組」，在 action 上下文無歧義。後端 API／儲存鍵（`entity_groups`、`group_id`）維持英文不變。
- ★2 **刪除保衛**：群組被任何規則 action 引用時，`entity_group_delete` 拒絶（錯誤碼 `group_in_use`＋引用清單）；不做「刪除並清引用」。
- ★3 **紀錄 schema 附加式**：群組 step 的 step_result 新增 `members: [{target, status, detail, feedback}]` 鍵；舊版卡片忽略不影響。step status 列舉不變（executed／failed／skipped）：全成員 ok→executed；有失敗→failed（detail 帶 n/N 與逐成員結果）。
- ★4 **反饋時序**：逐成員順序 await（沿用現有 `_await_feedback` 機制）——舆今天 7 筆 action 的實際時序等價（每步等反饋再下一步），對馬達電力分支較友善；總時限最壞 N×15s（與今日多 action 規則相同）。
- ★5 **delay_after 語意**：整組完成後只套一次（不逐成員乘倍）。
- ★6 **空群組**：引擎允許（執行時記 no-members、不驅動）；卡片顯示警告徽章。
- ★7 **匯出／匯入**：`entity_groups` 一率完整匯出；匯入依 id merge 並驗證 action 引用。
- ★8 **發布順序**：後端 rc（.223 實機 battery）→ 卡片 v0.5.0（.223 雙主題驗證）→ 農場機由使用者自行更新（hard constraint：agent 只部署／驗證 .223）。
- ★9 **v1 範圍護欄**：不做條件端群組、不做網域自動成員、不做逐成員 on_failure 覆寫、不做群組巢狀。
- ★10 **最長運轉**：逐成員 marker＋逐成員 cutoff（安全必要：否則未追蹤成員會失控運轉）。

---

## 現況錨點（實作前必讀的座標）

後端 `custom_components/uninus_greenhouse_rule_engine/`：

| 位置 | 內容 |
|---|---|
| `const.py` L26-49 | `ACTION_KINDS`／`ACTUATION_KINDS`／`ON_KINDS`／`OFF_KINDS`／`ON_FAILURE_MODES`／`SHARED_DEMAND_KINDS`；L59 `ENTITY_RE` |
| `rules.py` L82-91 | `Action` dataclass（kind／target／service／event_type／data／delay_after／on_failure） |
| `rules.py` L268-306 | `validate_action`：ACTUATION_KINDS require `_entity_ok(target)`（L277）；on_failure L301 |
| `rules.py` L507 | `serialize_action` |
| `executor.py` L110-140 | `build_dispatch_plan`：step dict＝index／kind／target／service／event_type／data／delay_after／on_failure |
| `executor.py` L143-146 | `step_result(index, kind, status, detail)` |
| `executor.py` L390-417 | `target_claims(groups)`：entity_id → [(group_id, rule_id, kind)]；L420 `_exclusive_claims`；L435 `find_claim_conflicts`；L530 `find_save_conflicts`；L559 `format_claim_conflicts` |
| `executor.py` | `service_call_for(action)`：讀 `action.kind／.target／.data`（屬性存取）→ (domain, service, data) |
| `ha_executor.py` L100-118 | dispatch 迴圈：`zip(plan, rule.actions)`、`_run_step`、executed→`_track_run`、failed＋stop→aborted、delay_after |
| `ha_executor.py` L120-168 | `_run_step`：fire_event／shared_demand_on 特案；否則 `service_call_for(action)`→`async_call`；反饋 L158-167（`expected_feedback_state(kind)`＋`_await_feedback(step["target"], expected)`） |
| `ha_executor.py` L170+ | `_await_feedback(target, expected, timeout=FEEDBACK_TIMEOUT_SECONDS)` |
| `ha_executor.py` L221-264 | `_track_run`／`_clear_run`：row 單一 marker（`on_since`／`on_target`／`on_kind`）；cutoff sweep L254-264 |
| `engine_store.py` L71 | `ENGINE_STORAGE_VERSION = 2` |
| `engine_store.py` L97-113 | `EngineFile`（groups／thresholds／runtime／records／demands／m8） |
| `engine_store.py` L245-288 | `parse_file`（lenient）／`serialize_file`；demands 先例＝v2 lenient 加 section |
| `engine_ws.py` L112-141 | `ws_group_set` 範式：`@websocket_api.websocket_command({vol schema})`＋`require_admin`＋`async_response`；`_runtime(hass, entry_id)`；`_send_error(connection, id, code, msg)` |
| `runtime.py` | `save_group` 原子變異＋debounced save、`ClaimConflictError`、structural faults、dry_run、export／import envelope（實作前讀 save_group 區段） |

卡片 `uninus-greenhouse-rule-engine-card/src/`：`engine-model.js`（純層：normalizeCardConfig／entityCandidates／fmtHit／fmtActionStatus／groupsReferencingSensor／validateStaged／parseClaimConflict…）、`engine-card.js`（分頁、`_bind` 事件委派、儲存批次 thresholds_save＋group_delete＋group_save、picker `ep-*`、`_entLabel` resolver）。

**家族長期教訓（實作時逐條對照）**：WS schema 嚴禁用 `vol.Boolean`（false→true 翻轉 bug）用 plain `bool`；WS schema 欄位名嚴禁用 `id`／`type`（與 HA WS envelope 鍵碰撞——前端以數字計數器覆寫 envelope id，`vol.Optional("id"): str` 必定驗證失敗；用 `group_id`，rc3 實機證明）；純模塊被 HA shell 可達時必須用 family try／except 雙 import 型態；`_bind` 內嚴禁同步呼叫 `_render()`／`_markDirty()`（遞歸凍結）；picker 彈層 CSS 嚴禁用 `.rc` 前綴（彈層掛在 shadowRoot）；互動態顏色嚴禁硬編碼深色系（v0.4.2 淺色主題教訓）；UI 變更必須雙主題截圖＋vision 驗證；`.222` production 嚴禁觸碰；`.223` 不可驅動真實 cover（用 input_boolean fixture）；episode latch（field 測試要 cycle 過門檻才會重新 fire）；`.223` 核心時鐘約落後 10 分（信 `get_states` 不信 wall-clock）；public repo 不得出現 production IP／token／農場 entity 名（本計畫與文件皆不引用農場機截圖內容）。

---

## Wire contract（凍結）

**儲存（EngineFile v3）**：

```json
{
  "version": 3,
  "entity_groups": {
    "<group_id>": { "id": "<group_id>", "name": "全部上捲揚", "members": ["cover.a", "cover.b"] }
  }
}
```

**Action 新欄位**：`group: str`（可選）。ACTUATION_KINDS：`target` 與 `group` 互斥、其一必填；非 actuation kind 出現 group → 驗證錯誤。group id 格式 `^[a-z0-9_]{1,64}$`。存在性檢查在存檔時（runtime 有 EngineFile），純驗證只查格式。

**Dispatch plan step（群組時附加）**：

```json
{
  "index": 0, "kind": "cover_close", "target": "",
  "group": { "id": "ab12cd34ef56", "name": "全部上捲揚", "members": ["cover.a", "..."], "member_count": 7 },
  "data": {}, "delay_after": 0, "on_failure": "stop"
}
```

**step_result（群組時附加）**：`"members": [{"target": "cover.a", "status": "executed", "detail": "", "feedback": "confirmed"}, ...]`＋status 聚合（全 ok→executed；任一失敗→failed）＋detail 前綴「群組『name』n/N」。

**WS（3 條新命令，沿用 `ws_group_set` 範式）**：

| type | 請求 | 結果／錯誤碼 |
|---|---|---|
| `{DOMAIN}/entity_groups_list` | entry_id | `{entity_groups: [serialize_entity_group...]}` |
| `{DOMAIN}/entity_group_save` | entry_id, group_id?, name, members | 成功回存檔後群組；`invalid_group`（ValueError） |
| `{DOMAIN}/entity_group_delete` | entry_id, group_id | 成功回 `{group_id}`；`group_in_use`（含引用清單）、`not_found` |

`group_save`／`engine_import` 路徑：action.group 引用不存在 → 新錯誤碼 `unknown_entity_group`。

**匯出 envelope**：新增 `entity_groups` section（完整）；匯入 merge by id＋引用驗證。

---

## Phase A — 後端純核心（TDD；`python -m unittest discover -s tests`，cwd＝整合 repo）

### Task A1：儲存層 entity_groups section

**Objective:** EngineFile 新增 `entity_groups` dict，v3 lenient 解析（v1/v2 檔缺 section → {}）。

**Files:** Modify `custom_components/uninus_greenhouse_rule_engine/engine_store.py`（L71 版本、L97-113 EngineFile、L245-288 parse／serialize）；Test `tests/test_engine_store.py`

**Step 1: 寫失敗測試**（tests/test_engine_store.py）：

```python
def test_entity_groups_roundtrip_v3():
    f = EngineFile(entity_groups={"g1": {"id": "g1", "name": "上捲揚", "members": ["cover.a"]}})
    data = serialize_file(f)
    assert data["version"] == 3
    back = parse_file(data)
    assert back.entity_groups["g1"]["members"] == ["cover.a"]

def test_entity_groups_lenient_v2_file():
    back = parse_file({"version": 2, "groups": {}})   # no entity_groups key
    assert back.entity_groups == {}

def test_entity_groups_garbage_rows_dropped():
    back = parse_file({"entity_groups": {"g1": "junk", "g2": {"name": "x", "members": ["sensor.a", 7]}}})
    assert set(back.entity_groups) == {"g2"}
    assert back.entity_groups["g2"]["members"] == ["sensor.a"]
```

**Step 2:** 跑測試確認 RED（ImportError／AttributeError 屬 scaffolding failure，非業務 RED——先確認斷言失敗原因正確）。

**Step 3: 最小實作**：

```python
ENGINE_STORAGE_VERSION = 3   # 原 2；entity_groups section 加入

# EngineFile dataclass 新增欄位：
    entity_groups: dict = field(default_factory=dict)

def _parse_entity_groups(raw) -> dict:
    """Lenient: missing/invalid section -> {} (v1/v2 files carry none)."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for gid, row in raw.items():
        if not isinstance(row, dict):
            continue
        members = [str(m) for m in (row.get("members") or []) if isinstance(m, str)]
        out[str(gid)] = {"id": str(gid), "name": str(row.get("name") or ""),
                         "members": members}
    return out

# parse_file(...) 帶入：entity_groups=_parse_entity_groups(data.get("entity_groups")),
# serialize_file(...) 帶入：
    "entity_groups": {
        gid: {"id": gid, "name": str(g.get("name") or ""),
              "members": [str(m) for m in (g.get("members") or [])]}
        for gid, g in engine_file.entity_groups.items()
    },
```

**Step 4:** `python -m unittest tests.test_engine_store -v` → PASS；全套 `python -m unittest discover -s tests` → 全綠（舊測試不得破）。

**Step 5: Commit**（繁中 message，過 zh-Hant scan）：`git add custom_components/uninus_greenhouse_rule_engine/engine_store.py tests/test_engine_store.py && git commit -m "feat(store): EngineFile 新增 entity_groups section（version 3，lenient 向後相容）"`

### Task A2：EntityGroup 模型＋驗證

**Objective:** `rules.py` 新增 EntityGroup dataclass、`validate_entity_group`、`serialize_entity_group`。

**Files:** Modify `rules.py`（Action 區附近）；Test `tests/test_rules.py`

**Step 1: 失敗測試**：

```python
def test_validate_entity_group_ok():
    g = validate_entity_group({"id": "g1", "name": "全部上捲揚",
                               "members": ["cover.a", "cover.b", "cover.a"]})
    assert g.id == "g1" and g.name == "全部上捲揚"
    assert g.members == ("cover.a", "cover.b")   # dedupe, order kept

def test_validate_entity_group_rejects():
    for bad in ({"id": "", "name": "x", "members": []},
                {"id": "g1", "name": "", "members": []},
                {"id": "g1", "name": "x", "members": "cover.a"},
                {"id": "g1", "name": "x", "members": ["not an entity"]}):
        with.assertRaises(ValueError):
            validate_entity_group(bad)

def test_validate_entity_group_allows_empty_members():   # ★6
    g = validate_entity_group({"id": "g1", "name": "x", "members": []})
    assert g.members == ()

def test_serialize_entity_group_roundtrip():
    g = validate_entity_group({"id": "g1", "name": "x", "members": ["switch.a"]})
    assert serialize_entity_group(g) == {"id": "g1", "name": "x", "members": ["switch.a"]}
```

**Step 2:** RED 確認。

**Step 3: 實作**：

```python
GROUP_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")

@dataclass(frozen=True)
class EntityGroup:
    """A named, reusable member list for actuation actions (v1)."""
    id: str
    name: str
    members: tuple = ()

def validate_entity_group(raw) -> EntityGroup:
    if isinstance(raw, EntityGroup):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("entity group must be an object")
    gid = str(raw.get("id") or "").strip()
    if not GROUP_ID_RE.fullmatch(gid):
        raise ValueError("entity group id must match [a-z0-9_]{1,64}")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("entity group needs a name (alias)")
    members_raw = raw.get("members")
    if not isinstance(members_raw, (list, tuple)):
        raise ValueError("entity group members must be a list")
    seen, members = set(), []
    for m in members_raw:
        m = str(m).strip()
        if not _entity_ok(m):
            raise ValueError(f"entity group member is not a valid entity_id: {m!r}")
        if m not in seen:
            seen.add(m)
            members.append(m)
    return EntityGroup(id=gid, name=name, members=tuple(members))

def serialize_entity_group(eg) -> dict:
    if isinstance(eg, dict):
        eg = validate_entity_group(eg)
    return {"id": eg.id, "name": eg.name, "members": list(eg.members)}
```

注意：空 members 合法（★6）；成員網域不檢查（v1 寬容——action kind 與網域不符在執行時逐成員 failed，卡片給軟警告）。

**Step 4:** PASS＋全套綠。 **Step 5: Commit**：`feat(rules): EntityGroup 模型與驗證（id/name/members，dedupe、lenient 網域）`

### Task A3：Action.group 欄位（互斥驗證＋序列化）

**Objective:** Action 新增 `group`；actuation kind 的 target／group 互斥；非 actuation 拒絕 group。

**Files:** Modify `rules.py`（Action L82-91、validate_action L268-306、serialize_action L507）；Test `tests/test_rules.py`

**Step 1: 失敗測試**：

```python
def test_action_group_xor_target():
    a = validate_action({"kind": "cover_close", "group": "g1"})
    assert a.group == "g1" and a.target == ""
    with.assertRaises(ValueError):   # 兩者並存
        validate_action({"kind": "cover_close", "target": "cover.a", "group": "g1"})
    with.assertRaises(ValueError):   # 兩者皆無
        validate_action({"kind": "cover_close"})

def test_action_group_rejected_for_non_actuation():
    with.assertRaises(ValueError):
        validate_action({"kind": "fire_event", "event_type": "x", "group": "g1"})

def test_action_group_bad_id():
    with.assertRaises(ValueError):
        validate_action({"kind": "cover_close", "group": "Bad ID!"})

def test_action_group_serialize_roundtrip():
    a = validate_action({"kind": "device_turn_on", "group": "g1"})
    assert serialize_action(a)["group"] == "g1"
    b = validate_action({"kind": "cover_close", "target": "cover.a"})
    assert "group" not in serialize_action(b)   # 空欄位不寫出（舊格式相容）
```

**Step 2:** RED（注意：既有測試若有斷言「actuation 無 target 必失敗」的訊息內容，會因互斥邏輯改寫而受影響——逐條更新斷言，語义不變）。

**Step 3: 實作**（validate_action 內，取代 L276-278 的單 target 檢查）：

```python
    group = str(raw.get("group") or "").strip()
    if kind in ACTUATION_KINDS:
        if group:
            if target:
                raise ValueError(
                    f"action {kind}: target and group are mutually exclusive")
            if not GROUP_ID_RE.fullmatch(group):
                raise ValueError(f"action {kind}: invalid group id {group!r}")
        elif not _entity_ok(target):
            raise ValueError(
                f"action {kind} requires a valid target entity or group")
    elif group:
        raise ValueError(f"action {kind}: group is only valid for actuation kinds")
```

Action dataclass 加 `group: str = ""`；`validate_action` 回傳帶入 `group=group`；`serialize_action` 僅在非空時寫 `"group"`。

**Step 4:** PASS＋全套綠。 **Step 5: Commit**：`feat(rules): Action 新增 group 欄位（actuation target／group 互斥）`

### Task A4：build_dispatch_plan 群組展開

**Objective:** 有 group 的 action → step 附 `group:{id,name,members,member_count}`、`target=""`；未知群組 fail-fast ValueError。

**Files:** Modify `executor.py`（build_dispatch_plan L110-140）；Test `tests/test_executor.py`

**Step 1: 失敗測試**：

```python
def test_plan_expands_group_action():
    rule = validate_rule({"id": "r1", "name": "x", "actions": [
        {"kind": "cover_close", "group": "g1"}]})
    hit = {"rule_id": "r1"}
    plan = build_dispatch_plan(rule, hit, "G", now_iso="2026-12-22T00:00:00+08:00",
                                entity_groups={"g1": {"id": "g1", "name": "全部上捲揚",
                                                      "members": ["cover.a", "cover.b"]}})
    assert len(plan) == 1                      # 一個 action = 一個 step（index 不變）
    step = plan[0]
    assert step["target"] == ""
    assert step["group"]["members"] == ["cover.a", "cover.b"]
    assert step["group"]["member_count"] == 2
    assert step["group"]["name"] == "全部上捲揚"

def test_plan_unknown_group_raises():
    rule = validate_rule({"id": "r1", "name": "x", "actions": [
        {"kind": "cover_close", "group": "nope"}]})
    with.assertRaises(ValueError):
        build_dispatch_plan(rule, {"rule_id": "r1"}, "G",
                            now_iso="2026-12-22T00:00:00+08:00",
                            entity_groups={"g1": {"id": "g1", "name": "x", "members": []}})

def test_plan_single_target_unchanged():
    rule = validate_rule({"id": "r1", "name": "x", "actions": [
        {"kind": "cover_close", "target": "cover.a"}]})
    plan = build_dispatch_plan(rule, {"rule_id": "r1"}, "G",
                                now_iso="2026-12-22T00:00:00+08:00", entity_groups={})
    assert plan[0]["target"] == "cover.a" and "group" not in plan[0]
```

**Step 2:** RED。

**Step 3: 實作**（build_dispatch_plan 帶入 `entity_groups=None` keyword；迴圈內 step 組裝後）：

```python
        if action.group:
            eg = (entity_groups or {}).get(action.group)
            if eg is None:
                raise ValueError(f"unknown entity group {action.group!r}")
            members = [str(m) for m in (eg.get("members") or [])]
            step["group"] = {"id": action.group,
                             "name": str(eg.get("name") or ""),
                             "members": members,
                             "member_count": len(members)}
            step["target"] = ""
```

向後相容：不帶 entity_groups 且 action 無 group → 行為全同舊版。

**Step 4:** PASS＋全套綠。 **Step 5: Commit**：`feat(executor): dispatch plan 展開群組 action（members 隨 step、未知群組 fail-fast）`

### Task A5：target_claims 逐成員展開（互斥閘門）

**Objective:** 群組 action 的每個成員都產生 claim（one-target-one-group 逐成員成立）；簽名向後相容。

**Files:** Modify `executor.py`（target_claims L390-417）；Test `tests/test_executor.py`

**Step 1: 失敗測試**：

```python
def test_claims_expand_group_members():
    g = {"group_id": "rg1", "rules": [{"id": "r1", "name": "x", "actions": [
        {"kind": "cover_close", "group": "g1"}]}]}
    claims = target_claims([g], entity_groups={"g1": {"id": "g1", "name": "x",
                                                       "members": ["cover.a", "cover.b"]}})
    assert set(claims) == {"cover.a", "cover.b"}

def test_claims_conflict_via_group_member():
    g1 = {"group_id": "rg1", "rules": [{"id": "r1", "name": "x", "actions": [
        {"kind": "cover_close", "group": "g1"}]}]}
    g2 = {"group_id": "rg2", "rules": [{"id": "r2", "name": "y", "actions": [
        {"kind": "cover_open", "target": "cover.a"}]}]}
    conflicts = find_save_conflicts([g2], [g1],
                                     entity_groups={"g1": {"id": "g1", "name": "x",
                                                           "members": ["cover.a"]}})
    assert conflicts   # 成員層級撞牆必須被挡
```

**Step 2:** RED。 **Step 3: 實作**：`target_claims(groups, entity_groups=None)`——action 有 group 時由 `entity_groups` 取 members 逐一 `claims.setdefault(member, ...)`；無 entity_groups（None）且 action 有 group → 跳過該 action（存檔路徑一定先通過存在性驗證，這裡只是防御）。`find_save_conflicts` 帶入 `entity_groups=None` 並轉呼。既有呼叫端（runtime）在 Phase B 更新帶入 entity_groups。

**Step 4:** PASS＋全套綠。 **Step 5: Commit**：`feat(executor): target_claims 逐成員展開（群組 action 的成員各別被規則組占）`

### Task A6：反饋聚合＋marker 純函式

**Objective:** 「全部成員達標」判定＋逐成員 run marker 的純核心helper（shell 薄接）。

**Files:** Modify `executor.py`；Test `tests/test_executor.py`

**Step 1: 失敗測試**：

```python
def test_feedback_aggregate_all_members():
    assert feedback_aggregate(["confirmed", "confirmed"]) == "confirmed"
    assert feedback_aggregate(["confirmed", "unconfirmed"]) == "unconfirmed"
    assert feedback_aggregate(["confirmed", "pending"]) == "pending"
    assert feedback_aggregate([]) == ""

def test_run_markers_per_target():
    row = {}
    apply_run_markers(row, {"cover.a": ("cover_open", 100.0),
                            "cover.b": ("cover_open", 101.0)})
    assert row["on_members"]["cover.a"]["on_since"] == 100.0
    assert row["on_members"]["cover.b"]["on_kind"] == "cover_open"
    due = cutoff_due(row, now=200.0, max_runtime_seconds=50.0)
    assert {d["target"] for d in due} == {"cover.a"}     # 100s 前開始、超 50s
    assert due[0]["exceeded_by"] == pytest.approx(50.0) if hasattr(pytest, "approx") else due[0]["exceeded_by"] == 50.0
    clear_run_markers(row)
    assert "on_members" not in row
```

（實作時以倉库內既有 cutoff 純函式為准：先讀 `ha_executor.py` L254-264 舆 executor.py 內 max-runtime eligibility helper，**擴展現有函式**成逐 target，不另發明一套；上述測試語意不變。）

**Step 2:** RED。 **Step 3: 實作**：`feedback_aggregate(verdicts)`（全 confirmed→confirmed；任一 unconfirmed→unconfirmed；否則 pending；空→""）；`apply_run_markers(row, {target: (kind, since)})`／`cutoff_due(row, now, max_runtime_seconds)`／`clear_run_markers(row)`——legacy 單 marker 鍵（on_since／on_target／on_kind）在讀取時遷移進 `on_members`、寫時只寫新鍵（向後相容舊 persisted 檔）。

**Step 4:** PASS＋全套綠。 **Step 5: Commit**：`feat(executor): 全部成員達標判定＋逐成員 run marker 純函式`

### Task A7：Phase A 收口

`python -m unittest discover -s tests` 全綠＋`python -m compileall custom_components` 0 錯誤＋purity test（test_purity.py）綠。Commit 已隨各 task 完成。

---

## Phase B — 後端 HA shell（薄層；family 型態＝實機驗證不 unit test，但純邏輯已留在 Phase A）

### Task B1：runtime 接線（儲存＋存檔驗證＋刪除保衛）

**Objective:** EngineFile.entity_groups 的 CRUD、group_save 的未知群組引用拒絶、export／import section。

**Files:** Modify `runtime.py`（讀 save_group 原子變異區段后對照實作）；Test `tests/test_engine_runtime.py`

**內容：**
1. `save_entity_group(raw)`：`validate_entity_group` → upsert `runtime._file.entity_groups[id]`（id 空時產生 12-hex，舆規則群組 id 同格式）→ `_schedule_save()`；回傳 serialize 後群組。
2. `delete_entity_group(gid)`：掃描所有 groups 的 rules actions：有 `action.group == gid` → raise `EntityGroupInUseError(gid, referencing=[(group_name, rule_name), ...])`（新 exception class，ValueError 子類別）；否則刪除＋排存。
3. `group_save`／`import_payload` 路徑：validate 後檢查每個 action.group 存在於 entity_groups → 否則 ValueError（WS 層轉 `unknown_entity_group`）。
4. `structural_faults`：load 時 action.group 引用不存在 → fault 條目（lenient，卡片顯示 ⚠）。
5. export envelope 加 `entity_groups`（完整）；import 接受＋merge by id＋引用驗證（缺群組時報錯誤，不靜默）。
6. `dry_run` 舆 dispatch 路徑：`build_dispatch_plan(..., entity_groups=self._file.entity_groups)`。
7. `find_save_conflicts` 呼叫端帶入 `entity_groups`。

**測試（test_engine_runtime.py）**：save→list roundtrip；delete in-use 拒絶＋引用清單；delete unused ok；group_save 未知引用拒絶；export/import roundtrip（含 entity_groups）；lenient load fault。

**Commit**：`feat(runtime): entity_groups CRUD＋存檔引用驗證＋刪除保衛＋匯出匯入 section`

### Task B2：WS 三命令

**Files:** Modify `engine_ws.py`（沿用 L112-141 `ws_group_set` 範式）

**內容：** `entity_groups_list`／`entity_group_save`／`entity_group_delete`（schema 見 Wire contract）。**Pitfall：members 用 `vol.Required("members"): [str]`；嚴禁 vol.Boolean（本批無 bool 欄位，但 group_set 範式帶的是 plain bool——照抄）。** 錯誤碼：`invalid_group`／`group_in_use`（message 帶引用清單）／`not_found`／`entry_not_found`。group_save 路徑的 `unknown_entity_group` 也在此層映射（ValueError 分支）。

**Commit**：`feat(ws): entity_groups_list／entity_group_save／entity_group_delete`

### Task B3：ha_executor 群組分支＋逐成員 tracking

**Objective:** `_run_step` 群組分支：逐成員服務呼叫、群組層級 on_failure、逐成員反饋聚合、逐成員 marker、step_result.members 附加。

**Files:** Modify `ha_executor.py`（L100-168 dispatch／_run_step、L221-264 track／cutoff）

**內容：**
1. `_run_step(step, action)`：`if step.get("group"):` 新分支——逐成員：`member_action = Action(kind=step["kind"], target=m, data=step["data"], service=step["service"], on_failure=step["on_failure"])` → `service_call_for(member_action)` → `async_call` → 逐成員 step 結果＋`_await_feedback(member, expected)`（順序，★4）；`on_failure == "stop"` 且某成員 failed → break（剩餘成員記 skipped "sequence aborted"）；聚合：全 executed→executed、任一 failed→failed；detail 前綴「群組『name』n/N」；outcome["members"]＝逐成員清單（★3）。空成員群組 → status "skipped"、detail "group has no members"（★6，不驅動）。
2. `_track_run(rule, step)`：群組 step → `apply_run_markers` 逐成員（ON_KINDS）；對應 OFF_KINDS 成員 → 清除該成員 marker。legacy 單 marker 路徑保留给非群組 step（或統一遷移——以 A6 純函式為準）。
3. cutoff sweep：改用 `cutoff_due` 逐成員；reverse dispatch 逐成員（沿用現有 reverse 邏輯，帶入單一 member target）。
4. dispatch 前 `build_dispatch_plan(..., entity_groups=runtime._file.entity_groups)`；ValueError（未知群組）→ 該規則記 failed dispatch（detail 帶錯誤），不崩整個 hit。
5. dry-run（rules_test）路徑同帶 entity_groups → would_execute 誠實反映展開。

**驗證（Phase C 實機 battery 覆蓋）**：shell 本體不 unit test（family 型態），但每一分支在 C2 有對應 probe。

**Commit**：`feat(executor): 群組 action 逐成員執行＋群組層級 on_failure＋全部成員達標判定＋逐成員 cutoff`

### Task B4：Phase B 收口

全套 unittest 綠＋`python -m compileall` 0 錯誤＋雙 import 檢查（`python -c "import custom_components.uninus_greenhouse_rule_engine.ha_executor"` -style 或至少 compileall＋既有 purity test）＋既有 259 測試不 regres。

---

## Phase C — 後端發布＋.223 實機 battery

### Task C1：發布 rc

1. 版本：manifest／`const.py`（ DOMAIN_VERSION 或同類位置——以 repo 現況為準）→ `0.4.0-rc1`。
2. `python -m unittest discover -s tests` 全綠 → tag `v0.4.0-rc1` → `gh release create v0.4.0-rc1 --prerelease`（manual release，family 型態）。
3. .223 Marketplace（整合 repo `1505574732`）WS install → core restart（`config_entries/reload` 不存在——用真實核心重啟，M1 probe 教訓）。
4. 繁中三閘門：所有新文字（含 release notes）過 `zh_hant_scan.py`；readback 再掃。

### Task C2：實機 battery（拋棄式 entry＋fixture，零殘留）

前置：HTTP config-flow API 建拋棄式 entry（M5 型態：`POST config/config_entries/flow` {handler} → submit）；建 3 個 fixture `input_boolean.eg_test_a/b/c`（dev tools；test 命名；结束后還原）。**不驅動 .223 的真實 cover**（M2-D hard note）——cover 展開靠純測試＋農場機使用者實機驗證。

| # | Probe | 通過 criteria |
|---|---|---|
| 1 | entity_group_save（members＝a/b/c）→ entity_groups_list | roundtrip 一致；重啟後仍在（持久化） |
| 2 | 規則：device_turn_on group（a/b/c）→ 觸發 fire | 紀錄：step executed、members 3/3、feedback 全 confirmed（★2） |
| 3 | 同規則 on_failure=stop，成員含一個不存在 entity（格式合法） | 第一失敗即停、剩餘 skipped；detail 帶 n/N |
| 4 | on_failure=continue 同情境 | 全部成員都 attempted |
| 5 | 第二個規則組對成員 a 直接 action | group_save 被 claim_conflict 拒絶（★逐成員互斥） |
| 6 | 規則 action.group 引用不存在群組 | group_save 回 unknown_entity_group |
| 7 | entity_group_delete 被引用中 | 回 group_in_use＋引用清單（★2） |
| 8 | rules_test dry-run（群組規則） | would_execute 誠實；record count 不變（purity） |
| 9 | max_runtime_seconds=10 的 ON 群組規則，等 15s tick | 逐成員 cutoff＋reverse dispatch＋marker 清除＋cutoff 紀錄（★10） |
| 10 | engine_export → 第二拋棄式 entry engine_import | entity_groups 一致、引用完整、cross-entry entity 綁定正確清除 |
| 11 | 拆除：刪除兩拋棄式 entry＋fixture 還原 | 零殘留（registry＋state＋storage）、WS 404、無 engine log 异常 |

**全部 probe 綠 → 轉 stable v0.4.0（tag＋release，去 --prerelease）。**

---

## Phase D — 卡片（repo `uninus-greenhouse-rule-engine-card`；每 task：model 先行 TDD）

### Task D1：engine-model.js 純層

**新增（全部附 node --test 測試，現有 32 不破）：**
1. `normalizeEntityGroup(raw)`／`entityGroupToSave(g)`：id／name／members（dedupe、ENTITY_RE 驗證）。
2. Action staging 的 `group` 欄位 roundtrip（actionToSave／parse 路徑）；`validateStaged`：actuation → target XOR group；group 必存在於 staged entity groups；非 actuation 有 group → 錯誤；空群組 → 警告（不阻挡）。
3. `groupsReferencingSensor` 擴展：sensor ∈ 某群組 members 且規則 action.group＝該群組 → 回傳「經群組」引用（總覽查詢用）。
4. `entityGroupUsage(entityGroups, groups)` → {gid: [{groupName, ruleName}]}（刪除保衛 UI＋引用計數欄）。
5. `fmtActionStatus` 擴展：step_result.members → 「群組『X』n/N；cover.a ✓／cover.b ✗(detail)」式摘要；feedback 聚合顯示。
6. `parseGroupInUseConflict(msg)`（parseClaimConflict 同型）。

### Task D2：「實體群組」分頁

**Files:** `src/engine-card.js`

分頁位置：總覽｜規則鏈｜門檻值｜**實體群組**｜紀錄｜說明。Design-A 密集表格：別名｜成員數｜成員 pills（friendly name＋tooltip id＋✕ 移除僅編輯態）｜引用規則（計數＋名稱，hover title 全清單）｜操作（編輯／刪除）。＋新增群組 → 內聯編輯列（name input＋「＋選取成員」multi-picker 入口＋已選 members pill 清單＋儲存／取消）。刪除被引用 → 顯示引擎 group_in_use 訊息（引用清單）。空群組 → 警告徽章（★6）。**pitfall：`_bind` 內嚴禁同步 `_render()`；彈層 CSS 不帶 `.rc` 前綴；互動態颜色 theme-adaptive。**

### Task D3：picker multi-select 模式

**Files:** `src/engine-card.js`（現有 `ep-*` picker）

`multi:true`：列 toggle（✓ 核記）、所選集合隨彈窗 session、footer 主鈕「新增所選（N）」、手動輸入 footer 保留（加入所選而非直接選定）、chips／最近使用／分組全復用。選定後回呼陣列。單選模式行為不變（向後相容）。

### Task D4：action 目標 實體／群組切換

**Files:** `src/engine-card.js`（action 編輯列）

目標控制加區段切換「實體｜群組」（★1 用詞，user 2026-12-22 重新命名）；entity 模式＝現有 pill＋picker；群組模式＝群組 pill（圖示＋別名＋成員數徽章）開群組 picker（復用 ep 彈窗：列＝別名＋成員數＋前 3 成員預覽＋狀態；單選）。on_failure／delay_after 欄位不變（on_failure 即群組層級，決策 1）。切換時清互斥欄位（target↔group）。

### Task D5：儲存流程＋錯誤通知

儲存批次順序：`entity_group_save`（新／ changed）→ `thresholds_save` → `group_delete` → `group_save`（規則引用驗證在群組存在後才跑）。錯誤映射：`group_in_use`／`unknown_entity_group`／`claim_conflict` → friendly notice（parseClaimConflict 型態＋收合式分組摘要，照 card-validation-display reference）。

### Task D6：總覽／紀錄／dry-run／說明＋驗證顯示

1. 總覽查詢：「經群組『X』被規則 Y 使用」條目（D1-3）。
2. 紀錄分頁：群組 step 渲染 members 摘要＋逐成員 feedback（D1-5）。
3. Dry-run：展開顯示（成員數＋清單；不驅動——引擎保證）。
4. 說明分頁：群組語意（展開執行、全部成員達標、群組層級 on_failure、delay_after 一次、空群組、互斥逐成員、刪除保衛）。
5. 驗證顯示：照 card-validation-display reference（結構化明細＋收合摘要＋inline markers）。

### Task D7：閘門＋發布

`npm test`（新測試全過、舊 32 不破）→ `node --check src/*.js` → `package.json` 升 **0.5.0** → `npm run build` → bundle `node --check` → zh-Hant scan（src 兩檔＋tests＋README＋commit message＋release notes，含 readback 再掃）→ commit（繁中 conventional）→ tag `v0.5.0` → push → `gh release create v0.5.0`（繁中 notes）。**確認 `git remote -v` 后再 push（家族三近似名稱 repo）。**

---

## Phase E — .223 卡片驗證（hard gate：雙主題視覺＋行為）

### Task E1：部署＋行為 battery

Marketplace（卡片 repo `1505869271`）WS install v0.5.0 → resource cache-buster 收斂 `?v=1505869271-v0.5.0` → reload。**iframe 隔離 harness**（family 型態：own realm、parent hass 跨 realm 帶入；不用 parent-realm dynamic import——stale-class 教訓）。行為 battery：群組 CRUD（UI）→ multi-picker 選成員 → action 切換群組＋選群組 → 儲存 → 重開卡片 roundtrip → 總覽「經群組」查詢 → dry-run 展開顯示 → 刪除被引用群組的 group_in_use notice → 抛棄式 entry 零殘留（**使用者 entry 01MACPYDC9909TE5ZJZ9JDF8S2 永不動**）。

### Task E2：雙主題視覺驗證（standing requirement #6）

CDP emulate `colorScheme: light` 舆 `dark` 各一輪：開群組分頁、開 multi-picker、開 action 群組 pill、開選取窗 → 截圖 → `vision_analyze` 逐項核對（深色彈層／chips 計數／分組標題／雙行列／徽章／頁腳／hover 態可辨）。**任一主題不可辨 → 修到過為止；嚴禁只靠 DOM／行為斷言回報成功（v0.4.0／v0.4.2 教訓）。**

---

## Phase F — 文件

1. 整合 repo：README 狀態行＋功能表加 entity groups；`docs/MANUAL.zh-hant.md` 新章節（群組定義、action 選群組、執行語意、互斥、刪除保衛、匯出匯入）＋截圖（manual-assets，雙主題各一）。
2. 卡片 repo：README 版本史 v0.5.0 條目＋卡片設定表更新。
3. skill `uninus-greenhouse-rule-engine`：Status 加 entity-groups 條目（含 ★ 決策舆 field battery 結果）；新 reference `references/entity-groups.md`（語意＋pitfall：互斥逐成員、全成員達標、marker 逐成員、空群組）。
4. 所有新文字過 zh-Hant scan（含 release notes readback）。

---

## 範圍外（v1，★9）

條件端群組（任一／全部成員感測器）、網域自動成員、逐成員 on_failure 覆寫、群組巢狀、群組 HA entity 化（匯出 number entity 之類）、卡片端「刪除並清引用」。全部列 backlog，不偷偷實作。

## 農場機（使用者操作，非本計畫任務）

後端 stable v0.4.0＋卡片 v0.5.0 發布後，農場機 `100.87.193.72` 由使用者自行經 Marketplace 更新兩者；真實 cover 群組的展開驗證在農場機由使用者執行（.223 不驅動真實 cover）。