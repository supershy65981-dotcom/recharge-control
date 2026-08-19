# 卡资源事件与通知合同 v2

## 1. 模型

四类业务事件必须先随领域状态在 SQLite 中持久化，再由通知适配器消费。事件持久化不等于真实通知已经发送；默认适配器为 `disabled`，测试适配器为内存 `mock`，二者均不得访问网络。

事件信封至少包含：

```text
id                   SQLite 内部唯一 ID
event_type           固定四类之一
dedup_token          持久事件去重键
incident_id          关联的持久故障实例 ID
category             plus | pro_5x | pro_20x，按事件可空
card_id              脱敏内部资源 ID，按事件可空
payload              从 payload_json 解析出的允许元数据
created_at           UTC 时间
notification_state   pending | disabled | mocked
delivered_at         disabled/mock 适配完成时间，处理前为空
```

生产通知适配器、企业微信地址、鉴权、接收人和重试策略均不在本模块内。本模块不得读取或保存 Webhook、Secret、Token。

## 2. 固定事件

| `event_type` | 触发条件 | 持久去重 | 允许载荷 | 关闭/恢复 |
| --- | --- | --- | --- | --- |
| `category_no_eligible_card` | 03 的预留请求在某分类找不到合格卡 | 每个类别同一未恢复故障实例只生成一条；后续失败请求更新故障实例但不按订单重复发事件 | `category`，以及故障实例中的首次/最近发生时间和合并次数 | 该类别重新出现至少一张合格卡时关闭故障实例 |
| `card_limit_reached` | 幂等结果计数、卡注册时的初始上限或管理员下调上限，使卡首次满足 `success_count >= max_success` 或 `failure_count >= failure_limit` 并持久进入 `limit_paused` | 同一暂停周期只生成一条事件；重复判定只更新合并次数，结果重放不得重复计数 | `card_id`、`category`、`reached` 上限列表、成功/失败计数和阈值；`use_count`、`max_use_alias` 仅为成功口径兼容字段 | 调高上限不关闭；只有显式管理员恢复成功后结束该暂停周期 |
| `card_balance_anomaly` | 脱敏余额状态进入 `missing` 或 `error` | 每张卡同一连续异常期只生成一次；重复异常更新合并 | `card_id`、`category`、`balance_status`，不得含原始响应 | 获得合法 `ok` 余额后关闭该卡异常期；不单独生成余额恢复通知 |
| `category_resource_recovered` | 存在未关闭的分类无卡故障，且该类别合格卡数量从 0 恢复为至少 1 | 与原无卡故障实例关联，每个实例最多一次 | `category`、原故障事件 ID、恢复时间 | 一次性事件；同时关闭原故障实例 |

只有分类池产生分类无卡与资源恢复事件；`public` 不产生这两类事件。

## 3. 状态变化与事件原子性

- `record_result`：成功时 `use_count` 与 `success_count` 同时加一，失败时只增加 `failure_count`；计数、`limit_paused` 和可能的 `card_limit_reached` 同事务提交，结果重放不增加。
- `register_card` / `update_limits`：初始零上限或下调上限导致暂停时，暂停、审计和 `card_limit_reached` 同事务提交；调高上限只更新配置，不自动恢复。
- `update_balance`：余额状态和首次 `card_balance_anomaly` 同事务提交。
- `reserve` 无候选：这是开启 `category_no_eligible_card` 故障实例的唯一入口；首次事件或合并次数更新与本次判定同事务提交。
- `superseded` / `retired` 旧 ID 的 reserve 重放只返回终态 `WAITING_RESOURCE` Decision，不执行资格查询，不开启或合并无卡故障，也不产生任何通知事件。
- `retire(MANUAL_REQUEUE)` 只持久化请求绑定退役审计，不属于四类企微业务事件；退役失败或回滚不得留下状态或事件。
- `move_card`、`release`、`record_result`、`recover_from_limit`、`update_balance`、余额下限或上限调整均可能改变资格。这些操作不得主动开启无卡故障；如果该分类已有未关闭无卡故障，则在同事务内重新判断并最多生成一次 `category_resource_recovered`。
- 任意事务回滚时，对应事件也必须回滚；不得出现状态未成功却留下通知事件。

## 4. 去重规则

去重必须依赖 SQLite 唯一键/活动故障记录，不能只依赖进程内缓存。

```text
category_no_eligible_card:
  一个 category 同时最多一个 open incident

card_balance_anomaly:
  一个 card_id 同时最多一个 open incident

card_limit_reached:
  每次 false -> true 的 limit_paused 转换最多一个事件

category_resource_recovered:
  一个 no-eligible incident_id 最多一个恢复事件
```

服务重启、相同请求重放和并发事务不得绕过去重。新一轮故障只有在上一故障已恢复关闭后才能建立新的故障实例。

## 5. 通知适配器

```python
class NotificationAdapter:
    def deliver(self, event: DomainEvent) -> str: ...  # disabled | mocked
```

- 默认 `DisabledNotificationAdapter` 不发网络请求并返回 `disabled`，明确记录“未配置真实发送”，而不是伪装成功。
- `MockNotificationAdapter` 只在内存中记录脱敏事件并返回 `mocked`，供合成测试断言。
- 领域事务不得调用真实适配器；应由独立出站消费者读取待处理事件，避免通知失败回滚资源状态。
- 真实企业微信适配器尚未授权实现。未来接入时必须按事件 `id` 幂等，并且只能接收本合同允许载荷。

## 6. 企业微信文案所需最小字段

```text
分类无可用卡：id, incident_id, category, opened_at
达到上限：id, incident_id, card_id, category, reached, use_count, success_count, failure_count, max_success, max_use_alias, failure_limit
余额异常：id, incident_id, card_id, category, balance_status, opened_at
资源恢复：id, incident_id, category, created_at
```

通知中禁止出现订单引用、`request_id`、`dispatch_seq`、真实卡号/卡资料、余额值或原始响应、客户资料、CDK、支付内容、Cookie、Token、Profile、Webhook 或密钥。

## 7. 验收要点

1. 同一无卡故障下并发或重复预留只留下一个活动故障事件。
2. 资源恢复只在存在未关闭无卡故障时产生，且每个故障实例只有一次。
3. 幂等结果重放不重复增加任何计数，也不重复产生达到上限事件；只有成功首次结果增加 `use_count`/`success_count`，失败首次结果只增加 `failure_count`。
4. 连续余额异常只告警一次；恢复后再次异常可建立新故障实例。
5. 进程重启后去重仍有效。
6. 默认配置运行全部合成测试时没有任何网络调用或真实通知。
