# 02 商城批量CDK非支付合同 v2

状态：`handoff_only`。本目录是可嵌入的Go合同与合成测试，不是独立服务，也不授权02部署生产。

验收基线：`implementation/EXECUTION_BASELINE_20260810.md`，SHA-256
`5A28DA04A001F05610731062332275168A94F3E92F966478CD780931A0E57028`。

## 永久边界

- 02不读取或实现支付判定、支付代码/数据库/配置、Android、Edge或Nginx支付路由。
- 只消费支付责任窗口已经裁决的`FinalPaymentSucceeded`和`FinalPaymentExpired`事实。
- 控制台不接收上述支付事实，只读取商城产生的`reserved`、`issued`、`released`履约事实。
- 不新增业务表。仍只有`cdks`、`processing_orders`、`card_pools`、`cards`和`yika_card_operations`。
- CDK登记是发放属性，不是processing status。商城订单与processing order相互独立。
- 不记录、打印或发送CDK明文。明文只在受保护的原商城订单查看边界揭示。

## 固定商品映射

| 商品槽位 | category | source_id |
|---|---|---|
| Plus | `plus` | `plus` |
| Pro 5x | `pro_5x` | `pro_5x` |
| Pro 20x | `pro_20x` | `pro_20x` |

真实商品ID由宿主通过`FixedProductIDs`注入，必须非空且互不相同。标题、单价、详情、排序和上下架继续由现有商品后台编辑；category/source不可编辑，新建商品默认下架。订单保存创建时的商品单位价格及展示快照。支付金额计算不属于02。

## 库存查询

```text
Inventory(source_id)
  -> category, source_id, valid_available_unlocked, observed_at, version

InventoryForQuantity(product_id, quantity)
  -> requested_quantity, valid_available_unlocked, can_reserve, ...
```

`valid_available_unlocked`严格表示未登记、未使用、未删除、未预留的CDK。`InventoryForQuantity`仅做只读投影，`ReserveBatch`才是并发下的原子库存裁决。`quantity`必须为正整数；最大业务购买量尚未冻结，由真实商城owner在接入时决定，02不猜测。

## 300秒整组预留

```text
ReserveBatch(order_id, category, source_id, quantity, expires_at)
  -> batch_ref, generation, ordered_cdk_refs[], quantity, expires_at
```

- `created_at`必须来自宿主权威订单创建时间，禁止直接采用客户端时间；`expires_at`固定为`created_at + 300秒`。调用方可省略；若提供则必须精确相等。
- 一单只含一个固定category/source；整组共享同一到期点。
- 资源必须全有或全无，禁止循环单码调用及部分预留。
- 有序引用必须非空、唯一且数量精确等于`quantity`。
- 商城先保存可恢复的`locking`意图，再调用01。01的`ErrNoInventory`不落盘；02必须先在现有商城订单记录内将该意图CAS为`sold_out`，才向调用方返回确定性的`ErrSoldOut`。
- `sold_out`保留order_id、product_id、quantity、created_at和expires_at指纹。同指纹重放固定返回`ErrSoldOut`且不再调用01；任一字段变化返回`ErrIdempotencyConflict`。不得为此新增表、负库存账本或消息总线。
- 若`sold_out`写入结果不明，02先回读现有订单：已落盘则返回`ErrSoldOut`；未落盘则返回`ErrPersistence`，不得把未持久化的库存不足暴露为确定结果。

## 发放、释放和迟到成功

```text
IssueReservedBatch(order_id, event_id, batch_ref, generation,
                   expected_cdk_refs[], registration_note, finalized_at)
  -> the same ordered batch

ReleaseBatch(order_id, event_id, batch_ref, generation,
             expected_cdk_refs[], finalized_at)

AcquireAndIssueBatch(order_id, event_id, category, source_id, quantity,
                     registration_note, finalized_at)
  -> a new generation and ordered batch
```

- 有效预留收到最终成功后，只能整组发放原batch/generation和同一有序引用。
- 发放时01必须先将每枚CDK原子登记到该商城订单，再允许揭示；固定备注只能是UTF-8 `商城自动发货`（字节`E5 95 86 E5 9F 8E E8 87 AA E5 8A A8 E5 8F 91 E8 B4 A7`），不接受乱码或别名。
- 最终过期事实的`finalized_at`不得早于`expires_at`；提前事实必须在事件登记和资源调用前以`ErrPrematureRelease`拒绝。
- 合法最终过期事实整组释放原预留；重复释放不得二次回库，已发放组不得释放。
- 已释放订单后来收到最终成功时，按订单冻结的category/source/quantity从当时库存执行`AcquireAndIssueBatch`，不得复用旧批次。
- 若01已释放原批但Repository仍因不确定写保持`awaiting_final_payment`，最终成功可由`IssueReservedBatch`的`ErrReservationReleased`独立触发同一重领流程，不依赖过期事实再次投递。
- 新批次generation必须大于旧generation；同一成功事件重放必须返回同一新批次。
- 当前库存不足必须零部分结果，返回`ErrReacquireUnavailable`，订单保持`released`。相同成功事实可在库存变化后重试；成功后结果固定。
- 成功先于过期时，后续过期不得释放已发放CDK。

状态转换：

```text
locking -> sold_out
locking -> awaiting_final_payment -> issued
locking -> awaiting_final_payment -> released
released -> issued  # 外部最终成功事实触发当前库存重领
```

到达300秒本身不授权02或控制台推导释放，也不创建调度器。最终事实产生、时钟和重试调度属于外部责任窗口。

## 控制台只读事实

`ConsoleFactReader.FactsForOrder`只返回以下非秘密字段：

```text
fact_id, kind, order_id, product_id, category, source_id, quantity,
batch_ref, generation, ordered_cdk_refs[], registration_note, occurred_at
```

- 普通成功顺序：`reserved(g1) -> issued(g1)`。
- 售罄订单没有履约事实，控制台只读返回空列表；最终成功/过期输入以零事件副作用拒绝。
- 仅释放：`reserved(g1) -> released(g1)`。
- 释放后重领成功：`reserved(g1) -> released(g1) -> reserved(g2) -> issued(g2)`。
- 库存不足时不得产生虚假的g2事实。
- 控制台adapter没有`FinalPayment*`、预留、发放、释放或CDK明文方法，读取事实不得产生资源副作用。
- 事实可以包含不透明`cdk_refs[]`，不得包含CDK明文、交易字段、支付状态、Cookie或Token。

## 客户重新查看

`ViewIssuedOrder`要求宿主先提供非空授权决定引用。01按order_id、issued batch_ref、generation及完整有序引用揭示同一批明文；调用方修改返回切片不得影响后续查看。日志、`String`和`GoString`始终只显示`[REDACTED]`。

## 幂等和并发门禁

- 创建指纹包含order_id、product_id、quantity、created_at和固定expires_at。
- 同一order并发创建最多产生一个完整批次。
- 多订单竞争不足库存时只能有完整赢家，不能出现部分赢家。
- 预留、原批发放、整批释放、迟到重领和Repository终态写入均须可重试。
- 全局event_id不得绑定不同订单、事件类型或finalized_at。
- Repository CAS允许`awaiting_final_payment -> issued/released`和`released -> issued`，禁止`issued -> released`。

## 外部handoff

02获批范围内没有定位或打开真实商城Repository/宿主源码，因此不猜文件、Schema或路由路径。正式接入仍需：

1. 01 owner实现并冻结上述四个原子批量写端口和批量揭示端口。
2. 商城Repository owner将quantity、batch_ref、generation和有序引用映射到现有非支付订单存储；不得新增业务表。
3. 支付责任窗口只映射两个最终事实，不向02暴露交易数据或判定逻辑。
4. 控制台宿主只绑定`ConsoleFactReader`，并证明其对`FinalPayments`及所有CDK写端口的绑定数为0。
5. 外部owner冻结最大quantity、最终事实重试/人工处置和客户多码响应格式。
