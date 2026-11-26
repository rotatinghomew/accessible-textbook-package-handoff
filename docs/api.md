# 本地交接接口契约

服务只依赖 Python 3.11 标准库。所有请求和响应均为 `application/json; charset=utf-8`；
时间日期使用 UTF-8 字符串，示例资料中的日期为 `YYYY-MM-DD`，接口时间戳为 ISO-8601。

## 启动

```bash
python3 -m handoff.server --db handoff.sqlite3 --seed-data data --port 8000
```

也可以在测试或其他 Python 代码中直接调用领域服务：

```python
from handoff import HandoffService, dispatch

svc = HandoffService(":memory:", data_dir="data")
status, payload = dispatch(svc, "GET", "/api/schools/s01/board")
```

错误响应形如：

```json
{ "error": "所需章节尚未齐备，不能领取成组交付", "code": "conflict", "plan": {} }
```

状态码：`400` 资料不合法，`404` 记录不存在，`409` 当前状态/容量/唯一性冲突。

## 角色看板

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/catalog` | 书版、章节素材、读法表、制作方容量等公开/基础资料 |
| `GET /api/editor/graph` | 书版 → 章节 → 素材，以及素材被哪些章节共用 |
| `GET /api/schools/{school}/board` | 学校排课/领取视图：缺项、临时态、替代、纠正、补齐进度、历史交付套 |
| `GET /api/vendors/{vendor}/board` | 制作方排工视图：可领委托、容量、必要素材、本人真实回执 |
| `GET /api/verifiers/queue` | 待核验成果、素材摘要匹配、接管例外提示 |

制作方视图不包含学校、申请单或学生信息；当前数据模型也不保存学生身份。

## 学校申请与读法组合

### `POST /api/applications`

```json
{
  "id": "r100",
  "school": "s01",
  "version": "r2",
  "chapters": ["u1", "u2"],
  "modes": ["epub"],
  "mix_ok": true,
  "need_by": "2026-12-08"
}
```

创建响应等同 `GET /api/applications/{id}`，其中 `requirements[*].alternatives`
会逐项给出公开临时读法、制作方容量、是否已实际确认和是否已有合格成果。

读法组合规则：

1. 候选读法的 `modes[*].mix_cover` 必须相同，例如 `epub` 与 `mp3` 都是 `speech`；
2. 临时读法必须在公开读法表中声明可替代目标，例如 `mp3.temporary_for=["epub"]`；
3. 学校申请的 `mix_ok` 必须为 `true`；
4. 每次具体替代仍须调用下面的确认接口，允许组合不等于已经同意领取；
5. 盲文 `brf` 的 `mix_cover=touch`，不能与 `speech` 读法混入同一组。

### `POST /api/applications/{id}/confirm-temporary`

```json
{
  "chapter": "u1",
  "requested_mode": "epub",
  "temporary_mode": "mp3",
  "confirmed_by": "teacher-or-coordinator"
}
```

### `GET /api/applications/{id}/plan?requested_mode=epub`

返回每个章节是否有当期合格正式成果、会自动选到哪个替代成果、阻断原因和候选列表。

## 委托、容量和素材

### `POST /api/commissions`

```json
{
  "id": "ord-1",
  "application_id": "r03",
  "chapter": "u2",
  "requested_mode": "brf",
  "mode": "brf",
  "expires_at": "2026-12-04"
}
```

若不传 `vendor_id`，委托为 `open`，支持该读法的制作方可领取。传 `vendor_id`
会在创建时执行同样的读法与容量检查并直接置为 `active`。

也可以调用 `POST /api/applications/{application_id}/commissions` 并传
`{"all": true}`，批量生成该申请所有“章节 × 正式读法”的未结委托；已有未结委托
会在 `skipped` 中返回。

- `POST /api/commissions/{id}/claim`，body：`{"vendor_id":"vendor-a"}`
- `POST /api/commissions/{id}/cancel`
- `POST /api/commissions/{id}/expire`
- `POST /api/commissions/expire-due`，body：`{"at":"2026-12-05"}`
- `POST /api/commissions/{id}/reassign`，body：`{"new_vendor_id":"vendor-b","reason":"..."}`

领取响应只包含生产必要信息：章节、读法、书版、素材 ID/名称/摘要和期限。

`max_active` 限制 `active` 与核验退回后的 `rework` 委托。回执到达后委托进入
`submitted`，单独计入 `awaiting_verification`，不再占用可接新单的生产容量；
若核验退回，则重新占用容量。

## 成果、外部回执与核验

### `POST /api/outputs`（别名 `/api/receipts`、`/api/deliverables`）

可直接提交制作成果，也可录入晚到的外部交付回执：

```json
{
  "id": "pack-100",
  "commission_id": "ord-1",
  "vendor": "vendor-a",
  "chapter": "u2",
  "mode": "brf",
  "material_digests": ["diagram-b", "text-u2"],
  "arrived": "2026-12-02",
  "manifest": "brf-v1",
  "locator": "artifact://vendor-a/a-100"
}
```

即使 `commission_id` 指向已到期、取消或换派的委托，成果仍会持久化，并给出
`link_status="late_rejected_for_delivery"` 或 `vendor_mismatch_retained"`；
它不会自动完结旧委托或占用学校验收位。

### `POST /api/outputs/{output_id}/verifications`

```json
{
  "verifier": "iv-1",
  "format_passed": true,
  "content_passed": true,
  "reason": "导航清单和素材摘要均符合"
}
```

服务会客观计算 `material_digests` 与各书版章节素材摘要是否一致。只有格式、
内容和摘要依据均通过，决定才是 `accepted`。

若成果来自已换派委托，核验员可提交：

```json
{
  "verifier": "iv-1",
  "format_passed": true,
  "content_passed": true,
  "adopt_after_takeover": true,
  "reason": "当期内容未变，原产出仍适用"
}
```

无明确理由时，该成果不能在接管冲突中自动占用验收位。

## 改稿与当期内容

### `POST /api/editor/revisions`

```json
{
  "version": "r2",
  "actor": "editor-li",
  "application_ids": ["r01", "r02"],
  "rebase_open": true,
  "rebase_commissions": true
}
```

响应逐项列出资材摘要变化和受影响章节。领取新组时，成果摘要必须等于申请单
`effective_version` 下该章的素材摘要：

- `u3` 的素材未变，旧合格成果仍可用于 `r2`；
- `u1/u2` 的共享图由 `diagram-a` 改为 `diagram-b`，旧成果即使格式通过且对 `r1`
  合格，也不能补入 `r2` 新组；
- 旧成果和旧交付快照不会被删除。

## 学校领取、临时读法和补齐

### `POST /api/applications/{id}/claim`

```json
{
  "requested_mode": "epub",
  "selections": [
    {"chapter": "u2", "output_id": "pack-02"}
  ]
}
```

`selections` 可省略，由服务选择当期合格成果。必须该读法下全部章节齐备且读法
兼容；否则返回 `409` 和完整 `plan`，不会创建残缺成组交付。

若组内包含已实际确认的临时读法，交付单为 `temporary_group` 且
`formal_complete=false`，学校看板会继续显示正式版缺口和补齐进度。

### `POST /api/deliveries/{delivery_id}/supplement`

当临时章节的正式读法出现合格成果后调用。它创建 `kind="supplement"` 的新交付单，
链接回原交付；正式验收位建立后，对应临时验收位置为 `superseded`，但原交付快照
保留。

数据库的部分唯一索引保证：同一申请、同一章、同一实际交付读法，最多只有一个
`status="occupied"` 的验收位。同一个 `output_id` 可以被不同学校的验收位引用，
因此一章合格成果可以服务多校。

## 领取后的纠正

### `POST /api/deliveries/{delivery_id}/corrections`

纠正必须指向该次实际交付中的项目，不能按全局猜测范围：

```json
{
  "editor": "editor-li",
  "defect_code": "screen-reader-navigation",
  "reason": "读屏目录漏项",
  "targets": [{"chapter": "u2", "mode": "epub"}],
  "create_commissions": true
}
```

也可传 `item_ids: ["ditem-..."]` 或 `all_items: true`。纠正只作用于该交付所属
学校的验收位；原交付中未被指向的章节仍在看板的 `usable_items` 中。

### `POST /api/corrections/{id}/resolve`

```json
{
  "replacements": [
    {"correction_item_id": "citem-...", "output_id": "u2-nav-v3"}
  ]
}
```

解决时会释放本校同章同读法的旧验收位、建立新的 `correction_replacement` 交付，
并保留原交付套。其他学校对同一旧成果的已确认验收位不会被修改或撤销。

## 持久化与测试

为兼容资料命名，`/api/intake/...` 是 `/api/applications/...` 的别名，
`/api/deliverables` 是成果/回执接口；顶级 `POST /api/verifications` 可在 body 中
带 `output_id`，`POST /api/claims` 可在 body 中带 `application_id`。

- SQLite 表保存申请、委托、成果、核验、验收位、交付快照和纠正记录；
- `GET /api/audit?limit=100` 可查看状态变迁审计；
- 样例 `data/*.json` 仅在数据库为空/使用 `:memory:` 时按 ID 幂等载入；
- 运行全部检查：

```bash
python3 -m unittest discover -s tests -v
```
