# 02 商城批量合同宿主接入

本包是`handoff_only`嵌入组件，不监听端口、不拥有数据库、不启动调度器，也不部署生产。

## 组合根

```go
type HostConfig struct {
    ProductIDs FixedProductIDs
}

component, err := NewComponent(
    config,
    products ProductReader,
    cdks CDKResourcePort,
    orders StoreOrderRepository,
)
```

三个真实商品ID必须非空、互不相同；类别和来源固定为`plus`、`pro_5x`、`pro_20x`的一一映射。

## 三个严格分离的宿主表面

### 商城命令面

```go
component.Store.InventoryForQuantity(ctx, productID, quantity)
component.Store.CreateOrder(ctx, CreateOrderCommand{...})
component.Store.ViewIssuedOrder(ctx, ViewIssuedOrderRequest{...})
```

商城创建命令提供来自现有订单权威时钟的`created_at`和正整数`quantity`，不得透传客户端时间。组件固定生成`expires_at=created_at+5m`；宿主不得配置其他期限。客户查看前必须由商城现有授权层生成非空`AuthorizationDecisionRef`。

### 最终事实输入面

```go
component.FinalPayments.FinalPaymentSucceeded(ctx, event)
component.FinalPayments.FinalPaymentExpired(ctx, event)
```

只有支付责任窗口可以调用该适配器。字段仅为`event_id`、`order_id`和`finalized_at`。02不读取交易、账号、金额、中间状态或支付配置，也不判断哪个事件应该产生。

### 控制台只读面

```go
component.ConsoleFacts.FactsForOrder(ctx, orderID)
```

控制台只获得`ConsoleFactReader`接口，不得获得`Service`、`FinalPaymentAdapter`或`CDKResourcePort`。它只读取`reserved/issued/released`事实，不根据时钟或支付字段推导状态，不触发预留、发放、释放或重领。

## 01原子批量端口

宿主必须提供以下原子实现，禁止用循环单码调用适配：

- `Inventory`
- `ReserveBatch`
- `IssueReservedBatch`
- `AcquireAndIssueBatch`
- `ReleaseBatch`
- `RevealIssuedBatch`

每个批次必须同类别、全有或全无、有序唯一、按完整请求指纹幂等。发放和迟到重领必须先把每枚CDK登记到商城订单，固定备注`商城自动发货`，再允许揭示。登记字段不得写入processing status。

## Repository CAS

Repository使用现有非支付商城订单存储，不新增表：

- `BeginCreate`保存未提交的可恢复意图。
- `MarkCreateSoldOut`将`locking`按订单CAS为`sold_out`并保留完整创建指纹；重复调用幂等，其他状态拒绝。
- `MarkReserved`保存quantity、batch_ref、generation及有序引用。
- `ClaimFinalEvent`全局绑定event_id。
- `MarkIssued`允许从`awaiting_final_payment`或`released`CAS到`issued`。
- `MarkReleased`只允许从`awaiting_final_payment`CAS到`released`。
- 01不保存`ErrNoInventory`负结果；02只在`MarkCreateSoldOut`成功或回读确认已落盘后返回确定性的`ErrSoldOut`。同订单号重放不得因补货转为成功。
- 已创建商城订单以及它的`sold_out`创建指纹永不由02删除；不得增加负库存表或通用幂等账本。

## 接入顺序

1. 01 owner冻结批量端口实现和错误语义。
2. 商城Repository owner冻结现有存储映射、CAS及有序引用编码；不得增加第六张业务表。
3. 宿主配置三个真实商品ID并补齐默认下架商品。
4. 商城命令面接入库存、创建和受保护查看。
5. 支付责任窗口只接两个最终事实输入。
6. 控制台只接`ConsoleFactReader`，验证CDK写端口及FinalPayments绑定数均为0。
7. 使用合成数据复跑本包test、vet和race后，由06重新生成最终候选。

## 当前handoff

本组没有在永久禁区之外定位到真实商城Repository或宿主owner文件，因此没有打开或猜测super-store路径，也没有生成数据库迁移、路由或部署补丁。真实owner必须提供：

- 最大quantity和客户多码响应格式；
- 01批量端口的真实适配器与冻结SHA；
- Repository/CAS现有字段映射与冻结SHA；
- 最终事实传输、重试及迟到成功库存不足后的人工责任；
- 控制台只读绑定和负向能力证明。

任一项缺失只阻塞正式宿主接入，不影响本目录离线合同测试；02不得自行进入支付或super-store查找答案。
