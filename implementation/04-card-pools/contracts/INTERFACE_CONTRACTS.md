# 03/04 卡资源元数据接口合同 v4

## 1. 范围

本合同只覆盖 03 组 CDK 处理订单向 04 组申请卡资源，以及 04 组内部的释放、结果计数和管理操作。商城订单不得进入本合同。04 组不接收 CDK 原文、客户资料、真实卡资料、支付正文、Cookie、Token、浏览器 Profile 或任何凭据。

04 组只负责：

- 按固定类别判断卡资格；
- 原子预留、显式租约、待确认结果和释放；
- 成功/失败结果和永久成功/使用次数的幂等计数；
- 卡池移动、上限暂停和人工恢复的资源元数据状态。

浏览器执行、最终结果生产、支付处理、YIKA 凭据和真实卡数据均不属于本合同。

## 2. 固定值与数据口径

- 可申请类别：`plus`、`pro_5x`、`pro_20x`。
- `public` 仅为未分类/待分配池，不是可申请类别，永不可选，也不配置余额下限。
- 金额使用整数最小货币单位 `balance_minor` / `minimum_balance_minor`，禁止浮点数。
- `processing_order_ref`、`request_id` 均为调用方提供的非空、不透明字符串；04 组不得解析其中业务语义。
- `dispatch_seq` 是 03 组提供的当前调度顺序号。04 组原样绑定和持久化，不生成、修改或据此重排订单。
- `card_id`、SQLite 行号和领域状态均为 04 组内部实现，不得暴露给 03。
- `reservation_ref`、`resource_ref` 是薄适配器生成或映射的稳定 opaque 引用，不得嵌入数据库 ID、真实卡资料或其他可还原业务数据。
- `use_count` 是永久成功/使用次数的兼容字段，恒等于 `success_count`；成功结果令二者同时加一，失败结果不得增加二者。
- `max_success` 是成功/使用次数上限；`max_use` 是同一上限的兼容别名，两者同时提供时必须相等。

## 3. 03 -> 04 薄适配器合同

跨组权威合同是 JSON object wire，不是任一组定义的 Python 类身份：

```python
reserve(request_payload: JSONObject) -> JSONObject
release(release_payload: JSONObject) -> None
retire(retire_payload: JSONObject) -> JSONObject
```

03 只调用该薄适配器，不直接调用 SQLite 领域对象。`ResourceRequest` 的 JSON 键集合必须精确等于以下四键：

| 字段 | JSON 类型 | 约束 | 所有者 |
| --- | --- | --- | --- |
| `processing_order_ref` | string | 非空、不透明的 CDK 处理订单引用 | 03 |
| `category` | string | 仅允许 `plus`、`pro_5x`、`pro_20x`；`public` 和未知值拒绝 | 03 提供，04 校验 |
| `dispatch_seq` | integer | 非负；JSON boolean、浮点数和数字字符串均拒绝 | 03 |
| `request_id` | string | 非空、全局幂等键 | 03 |

缺键、额外键、错误 JSON 类型和非法值一律以 `INVALID_REQUEST` 拒绝；不能静默忽略、补默认值或把字符串/浮点数强制转换成整数。字符串只验证并原样绑定，不得在边界擅自改写大小写或内容。

`ReservationDecision` 响应必须是 JSON object，键集合精确等于以下四键，四键始终存在：

```text
status
reservation_ref
resource_ref
reason_code
```

JSON 类型与组合不变量：

| `status` | `reservation_ref` | `resource_ref` | `reason_code` |
| --- | --- | --- | --- |
| string `RESERVED` | 非空 string opaque 引用 | 非空 string opaque 引用 | JSON `null` |
| string `WAITING_RESOURCE` | JSON `null` | JSON `null` | string `NO_ELIGIBLE_RESOURCE` |
| string `WAITING_RESOURCE` | JSON `null` | JSON `null` | string `REQUEST_SUPERSEDED` |
| string `WAITING_RESOURCE` | JSON `null` | JSON `null` | string `REQUEST_RETIRED` |

`status` 只能是大写 `RESERVED` 或 `WAITING_RESOURCE`。成功响应除 `status` 外只暴露 `reservation_ref`、`resource_ref`，不得回传输入字段、内部 `reservation_id` / `card_id`、余额、计数、阈值或领域生命周期状态。

边界实现必须提供 `ResourceRequest.from_payload()`、`ReservationDecision.to_payload()`、`ReleaseRequest.from_payload()`、`RetireRequest.from_payload()` 或语义等价的集中编解码器：

- `from_payload` 在进入领域逻辑前验证 JSON object、精确键集合、JSON 类型和值约束；验证失败不得产生状态变化。
- `to_payload` 在返回前验证 Decision 四键和上述组合，不得省略值为 `null` 的键。
- Python dataclass 可以作为 04 内部便利表示，但不能成为跨组类型契约。03 和 04 不得通过对对方类执行 `isinstance` 或要求相同 import 身份来验证 wire 值。
- 03 收到键集合、类型或组合不合法的响应时必须按跨组合同故障失败关闭，不得把它解释成 `WAITING_RESOURCE`，也不得领取订单。

预留约束：

1. 同一 `request_id` 必须永久绑定首次提交的完整四字段；改变任一字段属于接口幂等冲突。
2. `WAITING_RESOURCE + NO_ELIGIBLE_RESOURCE` 是可重试的非终态。同一四字段和 `request_id` 可以重试；自动资源恢复必须复用原 `request_id`，资源恢复后最多转成一次 `RESERVED`。
3. 一旦返回 `RESERVED`，相同请求重放必须返回完全相同的两个 opaque 引用，不得再次选卡或产生重复计数/事件。
4. waiting 请求默认不得轮换新 `request_id`；同一订单仍有 `active_waiting` binding 时，新 ID 必须拒绝。唯一例外是先成功执行本合同的显式人工 `retire`。
5. 人工重排只允许从未返回过 `RESERVED`、当前为 `active_waiting`、最后判定为 `NO_ELIGIBLE_RESOURCE`，且该 `processing_order_ref` 没有任何历史 reservation 的请求。退役原因固定为 `MANUAL_REQUEUE`。
6. 人工退役后，03 只能以相同 `processing_order_ref`、相同 `category`、新 `request_id` 和不同于被退役请求的 `dispatch_seq` 建立一个新当前请求；04不要求序号数值递增。退役历史、后继链接和新当前 binding 必须原子持久化。
7. 只有旧请求曾返回 `RESERVED`、其 opaque 预留已通过04薄适配器显式补偿 `release` 成功，且旧卡无活动租约、占用或 `pending_result` 时，才允许同一 `processing_order_ref`、`category`、`dispatch_seq` 使用新 `request_id`。旧 binding 转 `superseded`、新 binding 建立、选卡和新预留必须在同一事务完成。
8. `superseded` 旧 ID 的 reserve 重放固定返回 `WAITING_RESOURCE/null/null/REQUEST_SUPERSEDED`；`retired` 旧 ID 固定返回 `WAITING_RESOURCE/null/null/REQUEST_RETIRED`。两者均为终态判定，不得再选卡、开无卡事件或改变计数；对应 release 重放仍以同名稳定合同码拒绝。
9. 一个 `processing_order_ref` 可保留多份历史 binding 和 reservation，但同时最多一个当前 binding（`active_waiting`、`reserved` 或 `released`）和一个活动预留。`superseded`、`retired` 及其身份、时间、原因和后继链接永久保留。
10. 选卡只查询同类别池；不得从 `public` 或其他类别借卡。
11. binding 判断/轮换/退役、选卡、写入预留和生成 opaque 引用必须在同一 SQLite 写事务中完成。
12. 无合格卡是正常业务结果：适配器返回 `WAITING_RESOURCE + NO_ELIGIBLE_RESOURCE`，不得向 03 抛出 `NoEligibleCardError` 或等价领域异常。

04 内部 binding 状态固定为 `active_waiting`、`reserved`、`released`、`superseded`、`retired`。前三者是 current，后两者是永久历史终态。`released` 只由薄适配器显式补偿释放成功后写入；`retired` 只由严格人工退役合同写入。同一订单同时最多一条 current binding。同一 `request_id` 的四字段身份在任何状态下都不得改写。

`WAITING_RESOURCE.reason_code` 只允许三个稳定值。`NO_ELIGIBLE_RESOURCE` 表示当前可重试的资源不足；无卡、余额缺失/异常/低于下限、达到上限、持久暂停、租约、占用、待确认结果、运行状态不合格或多个原因混合均使用该值。`REQUEST_SUPERSEDED` 和 `REQUEST_RETIRED` 表示旧 ID 的终态重放。具体资格失败细节只保留在 04 内部状态和事件中，不向 03 暴露，也不定义跨原因优先级。

03 只对 `WAITING_RESOURCE + NO_ELIGIBLE_RESOURCE` 按原始全局调度顺序保留并重试，不得跨池借卡或改变优先级。`REQUEST_SUPERSEDED`、`REQUEST_RETIRED` 不得重试选卡；03应切换到当前请求或完成其人工重排流程。

资格公式为：

```text
pool == requested_category
AND pool != public
AND operational_state == idle
AND limit_paused == false
AND no active lease
AND no occupancy
AND no pending result
AND balance_status == ok
AND balance_minor IS NOT NULL
AND balance_minor >= category.minimum_balance_minor
AND success_count < max_success
AND failure_count < failure_limit
```

合格卡排序固定为：`success_count ASC`、`failure_count ASC`、`balance_minor DESC`、`card_id ASC`。实现可使用恒等的 `use_count` 兼容列，但不得把失败次数计入该排序键。

## 4. 04 领域内部生命周期

本节方法和返回对象仅供 04 内部实现及未来另行授权的结果生产适配器使用，不是 03 接口。`Reservation`、`ResultRecord`、`NoEligibleCardError`、内部状态和数据库 ID 均不得直接穿透薄适配器。

内部预留状态使用 `reserved`、`pending_result`、`released`、`completed`。租约在 `reserved` 和 `pending_result` 阶段均视为占用；只有事务性转入 `released` 或 `completed` 后，卡才可能重新获得空闲资格。

### 标记待确认结果

```python
mark_pending_result(processing_order_ref: str, request_id: str) -> Reservation
```

- 只接受与原预留完全相同的 `processing_order_ref` / `request_id`。
- `reserved -> pending_result`；相同调用重放幂等返回。
- 该状态仍保留租约和占用，卡不可移动、不可再次预留。

### 03 薄适配器释放

```python
release(release_payload: JSONObject) -> None
```

release 的 JSON object 键集合必须精确等于 `processing_order_ref`、`category`、`dispatch_seq`、`request_id`、`reservation_ref` 五键。前四键使用与 reserve 完全相同的 JSON 类型和值约束；`reservation_ref` 必须是非空 string opaque 引用。缺键、额外键、错误类型或非法值以 `INVALID_REQUEST` 拒绝。成功响应为 `None`/无 JSON body，不返回领域对象。

- 适配器必须验证 `reservation_ref` 与原预留绑定的完整四字段逐项一致，不接受调用方指定 `resource_ref`、内部 `card_id` 或替换 `request_id`。
- 首次有效释放原子结束租约并进入内部 `released`。独立的 `occupied` 标志不会被推断为已结束；如它仍为真，卡继续失败关闭且不可选、不可移池，直到其元数据所有者显式清除。
- 对同一完整 `ResourceRequest` / `reservation_ref` 的重复释放，仅在内部 binding 与 reservation 均已是 `released` 时幂等成功且不再次改变状态。`pending_result`、`completed` 或不一致状态必须拒绝，完成结果不能转换为补偿释放。
- 显式释放成功时，对应 binding 从 `reserved` 进入 `released`；只有该持久状态可授权后续新 `request_id` 轮换。释放失败、回滚或提交结果不确定时，04不得自动生成或激活新请求 ID。
- 引用不存在、四字段绑定不一致或 `reservation_ref` 不匹配属于接口错误，不得释放任何资源。
- 内部处于 `pending_result` 时不得用释放丢弃未确认结果，必须通过内部 `record_result` 完成。

内部领域实现可以继续使用 `release(processing_order_ref, request_id) -> Reservation`，但只能由薄适配器在验证 opaque 引用和完整四字段绑定后调用，其返回对象不得转发给 03。

### 03 薄适配器人工退役

```python
retire(retire_payload: JSONObject) -> JSONObject
```

retire 的 JSON object 键集合必须精确等于 reserve 四键加 `reason_code`；`reason_code` 必须是 string `MANUAL_REQUEUE`，不得携带 `reservation_ref`。首次成功及同命令幂等重放都返回严格四键 `WAITING_RESOURCE/null/null/REQUEST_RETIRED`。

- 只允许 `active_waiting -> retired`；最后一次持久判定必须是 `NO_ELIGIBLE_RESOURCE`，自身不得有 reservation，且同一 `processing_order_ref` 的全部历史中不得存在任何 reservation。
- 曾预留、已释放、完成、待确认、释放结果不确定，或由补偿轮换产生的 waiting 请求，均不得走人工退役。
- 退役时间、固定原因和后继请求链接必须持久、不可清除、不可改写。事务失败、超时或回滚不得留下部分退役状态。
- 新请求必须保持订单引用和类别不变，使用新 `request_id` 与不同 `dispatch_seq`；两个并发新 ID 最多一个成为 current。
- 旧 retired ID 后续调用普通四键 reserve 仍返回相同 `REQUEST_RETIRED` Decision，且不得触发选卡或事件。

### 记录结果

```python
record_result(
    processing_order_ref: str,
    request_id: str,
    outcome: str,  # success | failure
) -> ResultRecord
```

- 只接受匹配的预留，且每个预留最多写入一个结果。
- 相同结果重放返回原结果，`idempotent_replay=true`；相同预留改报另一结果时返回冲突。
- 首次 `success` 恰好令 `success_count += 1` 且 `use_count += 1`；首次 `failure` 只令 `failure_count += 1`，不得增加成功/使用次数。
- 结果重放不得再次增加任一计数；`use_count = success_count` 必须始终成立。
- 结果、计数、可能的 `limit_paused`、租约释放和领域事件必须在同一事务中提交。
- 达到 `max_success`（与 `max_use` 兼容别名相等）或 `failure_limit` 时持久设置 `limit_paused=true`。提高上限不得自动解除；必须另行执行管理员恢复。

`ResultRecord` 至少包含：

```text
reservation_id
card_id
outcome
use_count
success_count
failure_count
limit_paused
idempotent_replay
```

最终结果生产方尚未设计；本领域入口不得被解释为浏览器或支付接口。

## 5. 04 组管理合同

以下均为领域管理入口，不是面向 03 的字段扩展：

```python
move_card(card_id, target_pool, actor, reason)
update_limits(card_id, max_use=None, max_success=None, failure_limit=None, actor=..., reason=...)
recover_from_limit(card_id, actor, reason)
set_minimum_balance(category, minimum_balance_minor, actor, reason)
update_balance(card_id, status, balance_minor=None)
set_operational_state(card_id, state, actor, reason)
set_occupied(card_id, occupied, actor, reason)
```

- `move_card` 只在卡为空闲、无租约、无占用、无待确认结果时执行；池变更与审计同事务提交。卡可以在公共池、三个分类池之间移动，历史成功/失败次数和暂停状态不变。
- `update_limits` 只调整非负整数上限并写审计；`max_success` 与 `max_use` 是同一成功/使用上限的两个名称，两者同时传入必须相等。`0` 表示当前成功次数立即达到上限。下调该上限至不高于 `success_count`，或下调失败上限至不高于历史失败数时，持久进入 `limit_paused`；即使随后提高上限，也不得自动清除暂停。
- `recover_from_limit` 必须是有 `actor` 和 `reason` 的显式操作；不得清零或减少任一历史计数。恢复后仍需满足全部其他资格条件。
- `set_minimum_balance` 只接受三个分类；`public` 拒绝。余额下限为非负整数最小货币单位。
- `update_balance` 只接收脱敏后的 `ok`、`missing`、`error` 状态。`ok` 必须有非负 `balance_minor`；其余状态不得携带可用于选卡的余额。
- `set_operational_state` 只管理 `idle`、`maintenance`、`retired` 元数据；只有 `idle` 可能合格，也只有 `idle` 可移池。
- `set_occupied` 显式维护独立占用标志并写审计；`occupied=true` 时不可选、不可移池，预留释放不会替调用方猜测或清除此状态。

## 6. 接口错误与内部异常

03 薄适配器必须区分“暂时没有合格资源”和“请求合同错误”：

- 暂时没有合格资源只能返回 `ReservationDecision(status="WAITING_RESOURCE", ...)`，不是异常。
- 以下错误表示调用不合法或绑定冲突，可以拒绝请求；调用方只依赖稳定错误码，不解析错误文本。

| 接口错误码 | 含义 |
| --- | --- |
| `INVALID_REQUEST` | 缺字段、多字段、非法类别、空引用或非法数值 |
| `IDEMPOTENCY_CONFLICT` | 同一 `request_id` 携带了不同的四字段 |
| `RESERVATION_MISMATCH` | 处理订单已有 reservation、requeue 改变类别，或释放时 opaque 引用不存在/与完整四字段不一致 |
| `INVALID_RESERVATION_STATE` | 内部 `pending_result` 等状态禁止直接释放 |
| `REQUEST_SUPERSEDED` | 该 `request_id` 已被合规补偿轮换永久取代；reserve 重放以终态 Decision 返回，release/retire 以合同错误拒绝 |
| `REQUEST_RETIRED` | 该 `request_id` 已被显式人工退役；reserve/retire 重放以终态 Decision 返回，release 以合同错误拒绝 |
| `DOMAIN_ERROR` | 04 内部领域或持久化失败；不得伪装成 `WAITING_RESOURCE`，不得泄露异常文本或堆栈，是否重试由跨组故障策略决定 |

`NoEligibleCardError`、`ConflictError`、`InvalidTransitionError` 等可继续作为 04 领域内部异常。薄适配器负责把无合格卡异常归一化为 `WAITING_RESOURCE`，并且不得把内部异常类型、数据库 ID 或错误堆栈直接暴露给 03。

## 7. 事务、并发与安全边界

- SQLite 竞争写入使用事务、永久 binding 和部分唯一索引保证：一个请求一份结果、一个处理订单同时最多一个 current 请求和活动预留、一张卡同时最多一个有效预留；补偿轮换或人工退役后的并发新 ID 均只能有一个成为 current。
- 每个版本脚本由迁移运行器枚举连续版本、校验已应用前缀和 SHA-256 checksum，并在独立事务中执行；脚本不得自行 `BEGIN`、`COMMIT` 或 `ROLLBACK`。迁移后必须通过 foreign-key 与 integrity 校验。
- `COMMIT` 失败必须尝试回滚；若回滚也失败，该 `CardPoolDomain` 实例永久不可继续使用，后续领域访问必须失败关闭。
- 业务幂等记录和领域事件与状态变更同事务持久化；进程重启后仍有效。
- 03 接口只暴露本合同定义的两个状态、标准原因码和 opaque 引用。内部事件可以携带脱敏内部资源 ID、类别、计数、阈值、状态、时间和审计主体，但不得穿透到 03，也不得包含真实卡号、余额原始响应、客户/CDK内容或秘密。
- 04 组不读取支付数据库，不定义支付结果，不调用 YIKA/企微，不控制商城订单，也不决定公共队列的全局调度策略。
