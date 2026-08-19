# 07候选订单资源接口阻断项

范围仅限订单到资源控制的JSON预留/释放。旧worker、远程派单、执行器、浏览器和Chrome1完全排除在本轮之外。

## 补偿释放后的旧请求重放失去排他性

07 recharge-app候选副本仍使用其本地资源`request_id`命名和旧补偿行为：

- `07-hk-integration/candidate/recharge-app/business_v2/order_queue.py:801`持久化订单资源请求ID。
- 同文件`:803-809`用该ID构造严格四字段JSON并请求资源。
- 同文件`:896-900`在预留后的订单事务失败时执行释放补偿。
- 同文件`:1573-1583`发送原四字段加`reservation_ref`的五字段释放载荷。
- `07-hk-integration/candidate/recharge-control/business_v2_control.py:742-748`把JSON载荷交给资源适配器处理。

纯合成黑盒复现：资源预留成功后，订单侧合成审计写入失败并成功release；同一订单重试复用旧资源请求ID，收到旧`RESERVED`引用但未重新建立排他租约。该订单进入`processing`时资源仍为`eligible`，第二订单随后也进入`processing`并取得相同`resource_ref`。

规范03已经在release确认成功后条件轮换资源请求ID；主线测试确认首次和重试ID不同。但是当前07 recharge-control候选尚未同步最新supersede裁决，仍对这份新ID返回稳定接口错误`RESERVATION_MISMATCH`。因此旧候选存在一个不可恢复的二选一：复用旧ID会重放已释放引用并导致双占；轮换新ID会被旧资源入口拒绝。

最新冻结规则要求：release成功后，新ID必须原子supersede旧绑定并建立新预留；旧ID永久返回严格四字段`WAITING_RESOURCE`，其中`reason_code=REQUEST_SUPERSEDED`；并发新旧请求最多一份有效预留。03收到该原因必须失败关闭且不得再预留。release失败或结果不确定时，03不得轮换ID，订单必须进入`manual_required`并保留旧资源请求ID以供核对；普通重排不得绕过人工核对生成新ID。

## 手工重排必须先原子退役纯等待绑定

手工重排只允许04中处于`active_waiting / NO_ELIGIBLE_RESOURCE`、从未返回`RESERVED`且没有reservation、lease、occupancy或`pending_result`的绑定。03发送严格五键JSON：原四字段身份加`reason_code=MANUAL_REQUEUE`，不含`reservation_ref`。成功和幂等重放都必须返回严格四键`WAITING_RESOURCE`，两个引用为JSON `null`且`reason_code=REQUEST_RETIRED`；旧ID此后的reserve重放也永久返回同一终止组合。03只有收到这一精确组合才分配新队尾`dispatch_seq`和新`request_id`，并保留`original_global_seq`审计。

合成并发测试覆盖旧ID重放与新ID请求同时到达时最多一份`CURRENT`绑定。退役拒绝或接口异常时03保持原等待绑定不变；已确认退役后若03本地提交失败，则订单转`manual_required`并保留旧ID，禁止普通重排继续轮换。曾预留、释放不确定、存在租约、占用或待确认结果的绑定均不能走这条普通重排路径。

该跨组候选是集成阻断项，03、04、07均未由本测试修改。主线用纯内存`SupersedeAwareControl`验证冻结的supersede与retire规则；07 recharge-control实际适配测试只覆盖严格JSON预留成功、等待和释放路径，未把任何worker、执行器或浏览器入口纳入验证。

本目录主线测试加载`implementation/03-order-queue/order_queue.py`作为recharge-app订单域，并只连接07 recharge-control的纯本地资源入口。
