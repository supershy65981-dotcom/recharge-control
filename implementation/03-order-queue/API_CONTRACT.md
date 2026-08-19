# 03订单队列域契约

## 范围

本模块只实现CDK处理订单的香港权威状态、公共调度顺序和管理投影。公共队列不包含商城订单；`plus`、`pro_5x`、`pro_20x`分类页面是同一订单表的筛选结果，不建立分类订单副本。

模块不读取真实客户资料、CDK明文、卡资料、Cookie、Token或浏览器Profile，不实现浏览器业务、卡成功/失败计数、支付、Android或Nginx路由。

## Python域接口

```python
queue = OrderQueue(database_path)
queue.migrate()

queue.create_order(processing_order_ref, category, command_id)
queue.schedule_next(resource_gateway, command_id)
queue.restore_category(category, command_id)
queue.requeue_order(processing_order_ref, command_id, gateway=None)
queue.record_result(processing_order_ref, status, command_id)
queue.pause_order(processing_order_ref, command_id)
queue.cancel_order(processing_order_ref, command_id)

queue.get_order(processing_order_ref)
queue.list_orders(category=None, status=None)
queue.list_dispatch_queue(category=None)
queue.customer_projection(processing_order_ref)
queue.audit_events(processing_order_ref=None)
```

命令返回订单快照；无可领取订单时，`schedule_next`返回`None`。订单快照至少包含：

- `processing_order_ref`
- `category`
- `original_global_seq`
- `dispatch_seq`
- `status`
- `reservation_ref`（只有成功预留时可非空，且必须是不透明引用）
- `resource_ref`（只有成功预留时可非空，且必须是不透明引用）
- `resource_request_id`（03内部持久化的每订单资源请求幂等键；不进入客户投影）

状态审计项至少包含订单引用、变更前后状态、`command_id`、`original_global_seq`和变更后的`dispatch_seq`。所有03写命令的`command_id`均持久化；同一命令和同一负载重放返回首次结果，不重复分配序号、不重复转换状态、不重复写审计。复用`command_id`但改变负载必须失败。`schedule_next(..., command_id)`只标识一次03调度命令，绝不进入04载荷；04四字段载荷中的`request_id`是独立的每订单资源请求身份。

## 数据与状态不变量

- `category`只允许`plus`、`pro_5x`、`pro_20x`，由01的验证结果写入，创建后不可变。
- `processing_order_ref`唯一，同一CDK处理请求不能创建第二个有效订单。
- 新建订单在同一数据库事务中原子分配权威序号；`original_global_seq == dispatch_seq`。
- `original_global_seq`永不改变，只作初次顺序及审计。
- 每个被扫描订单拥有独立、非空、唯一的`resource_request_id`。该值由不可变订单引用和当前`dispatch_seq`确定并持久化，不得等于或复用本地调度`command_id`。
- 系统资源恢复只把`waiting_resource`恢复为`queued`，保留当前`dispatch_seq`和`resource_request_id`；04因此可用原四字段把`WAITING_RESOURCE`推进为一次`RESERVED`。
- 管理员可对尚无`resource_request_id`绑定的合格订单执行纯本地重排，原子分配新的队尾`dispatch_seq`并保留`original_global_seq`。
- 已绑定订单只有仍为`waiting_resource`、最近等待原因精确为`NO_ELIGIBLE_RESOURCE`、两个资源引用均为空，且04权威确认该旧请求从未预留、没有租约、占用或待确认结果时才可重排。03必须先收到严格的`REQUEST_RETIRED`成功响应，再在同一SQLite事务分配新的队尾`dispatch_seq`和新的`resource_request_id`；两项身份同时更替，`original_global_seq`只作审计。
- 恢复后已为`queued`但仍绑定旧请求的订单、带旧ID的`manual_required`订单及任何`processing`订单均不得直接重排。retire拒绝、异常、超时或非精确响应不得改变原`waiting_resource`、`dispatch_seq`或`resource_request_id`；同一`command_id`允许重试同一幂等retire。只有已经精确确认retire成功后发生03本地写入或提交失败，订单才失败关闭为`manual_required`并保留旧ID。
- 状态词汇固定为`queued`、`waiting_resource`、`processing`、`paused`、`manual_required`、`completed`、`failed`、`cancelled`。
- `completed`、`failed`、`cancelled`为终态。普通领取只允许`queued -> processing`。
- 客户投影把`waiting_resource`显示为`processing`；管理投影保留真实内部状态。
- 调度查询只返回`queued`和`waiting_resource`，管理查询可以返回全部状态。

迁移按版本在单一`BEGIN IMMEDIATE`事务内执行，并在提交前验证既有表、列、索引、视图、触发器、活动请求身份和权威序号。版本3为历史等待/处理订单从同一`dispatch_seq`的最近资源审计恢复旧资源请求ID；不可恢复的活动行必须失败关闭。版本4原子迁移本地幂等表及审计列为`command_id`，并拒绝新旧身份列并存。操作、前向修复和回滚材料见`MIGRATIONS.md`及`migrations/`。

## 精确调度规则

一次调度轮次按当前`dispatch_seq ASC`扫描全部类别的`queued`订单：

1. 03先为当前订单读取或持久化专属`resource_request_id`，再以它作为四字段载荷的`request_id`向04申请对应类别的资源；04必须返回显式`ReservationDecision`，正常无资源不是异常。
2. 若决策为`WAITING_RESOURCE`，其两个引用必须为空且`reason_code`必须精确为`NO_ELIGIBLE_RESOURCE`。03将订单条件更新为`waiting_resource`、把原因码和资源请求ID写入审计，然后继续扫描后续订单。
3. 若决策为`WAITING_RESOURCE`且原因是`REQUEST_SUPERSEDED`或`REQUEST_RETIRED`，该资源请求已永久终止。03把订单转为`manual_required`、分别写入对应审计动作，并继续扫描后续订单。
4. 若决策为`RESERVED`，必须同时包含不透明`reservation_ref`和`resource_ref`且不含原因码。03以状态和版本条件更新完成`queued -> processing`；只有更新成功者取得订单。
5. 并发竞争失败或预留后的数据库操作/事务提交失败时，不得返回重复领取。03在事务退出后发送由原四字段请求加`reservation_ref`构成的五字段释放载荷；释放失败不得覆盖原始异常或伪造订单领取成功。
6. 已是`processing`的订单不会因资源恢复而被抢占或改写。

03必须在独立的最佳努力写事务中先锁定并复核订单，再调用04释放。补偿只允许命中同一订单、同一当前`dispatch_seq`、状态仍为`queued`或`waiting_resource`，且当前资源请求ID等于旧值或为`NULL`的行；若已是`processing`或身份已变化，则既不释放也不改变订单。

- 只有04的`release`明确正常返回`None`，并由此确认不存在活动租约、占用或待确认结果，03才在同一事务生成新的`resource_request_id`，保持原状态及`dispatch_seq`，并审计旧ID、新ID和`REQUEST_SUPERSEDED`原因。后续新ID允许04原子supersede旧绑定。
- 若`release`抛错、超时或返回任何非`None`的不确定结果，03不得生成新ID；同一事务把订单转为`manual_required`并保留旧ID。若数据库因原事务回滚仍为`NULL`，必须先写回刚才发送给04的旧ID。该订单退出普通调度，等待后续获批处置。
- 补偿状态、ID或审计提交失败只能给原异常附加诊断，不得覆盖原异常或伪造补偿成功。

04的`REQUEST_SUPERSEDED`和`REQUEST_RETIRED`是旧请求终止语义，不是第三种决策状态：一旦旧ID被supersede或retire，旧ID永久失败关闭，绝不能再次返回`RESERVED`。旧ID请求与新ID请求并发时，04必须原子保证最多一个有效绑定；只有已明确成功释放或retire的旧绑定才允许对应路径生成新ID。03不得据此新增其他订单状态或实现执行逻辑。

多个等待订单恢复后仍按各自当前`dispatch_seq`排序。订单若曾被管理员移到队尾，不得使用`original_global_seq`恢复旧优先级。

## 01与03契约

01拥有CDK生成、大小写敏感验证、单次占用、池归属和类别权威。01向03提供：

- 非秘密、不可反推出CDK明文的`processing_order_ref`
- 固定`category`
- 01侧请求或占用幂等标识

03拥有处理订单创建、不可变类别快照、双序号、状态机、调度、管理员重排、订单审计和页面查询投影。03不自行重新判断或修改01的类别，也不保存CDK明文。

01占用与03建单的跨域失败补偿协议需要在集成阶段单独冻结；本地模块不假设跨库事务。

## 03与04契约

03与04只交换可直接JSON编码的`Mapping`。04不得导入、构造或返回03的Python数据类；Python数据类仅是03内部的严格编解码器：

```python
request_payload = ResourceRequest(...).to_payload()
decision_payload = gateway.reserve(request_payload)
decision = ReservationDecision.from_payload(decision_payload)
```

04的最小接口为：

```python
decision_payload = gateway.reserve(request_payload)       # Mapping -> Mapping
gateway.release(release_payload)                          # Mapping -> None
retire_decision = gateway.retire(retire_request_payload)  # Mapping -> Mapping
```

所有载荷必须满足下列权威JSON Schema。字段必须完整，禁止附加字段；JSON布尔值不能充当整数。

预留请求中的`request_id`是当前订单和当前`dispatch_seq`对应的`resource_request_id`，不是`schedule_next`的`command_id`。同一轮扫描不同订单的该字段必须不同。

### 资源预留请求Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "03-04-resource-reserve-request.schema.json",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "processing_order_ref",
    "category",
    "dispatch_seq",
    "request_id"
  ],
  "properties": {
    "processing_order_ref": {"type": "string", "pattern": "\\S"},
    "category": {"enum": ["plus", "pro_5x", "pro_20x"]},
    "dispatch_seq": {"type": "integer", "minimum": 1},
    "request_id": {"type": "string", "pattern": "\\S"}
  }
}
```

### 资源预留响应Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "03-04-resource-reserve-response.schema.json",
  "oneOf": [
    {
      "type": "object",
      "additionalProperties": false,
      "required": ["status", "reservation_ref", "resource_ref", "reason_code"],
      "properties": {
        "status": {"const": "RESERVED"},
        "reservation_ref": {"type": "string", "pattern": "\\S"},
        "resource_ref": {"type": "string", "pattern": "\\S"},
        "reason_code": {"type": "null"}
      }
    },
    {
      "type": "object",
      "additionalProperties": false,
      "required": ["status", "reservation_ref", "resource_ref", "reason_code"],
      "properties": {
        "status": {"const": "WAITING_RESOURCE"},
        "reservation_ref": {"type": "null"},
        "resource_ref": {"type": "null"},
        "reason_code": {
          "enum": [
            "NO_ELIGIBLE_RESOURCE",
            "REQUEST_SUPERSEDED",
            "REQUEST_RETIRED"
          ]
        }
      }
    }
  ]
}
```

### 资源释放请求Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "03-04-resource-release-request.schema.json",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "processing_order_ref",
    "category",
    "dispatch_seq",
    "request_id",
    "reservation_ref"
  ],
  "properties": {
    "processing_order_ref": {"type": "string", "pattern": "\\S"},
    "category": {"enum": ["plus", "pro_5x", "pro_20x"]},
    "dispatch_seq": {"type": "integer", "minimum": 1},
    "request_id": {"type": "string", "pattern": "\\S"},
    "reservation_ref": {"type": "string", "pattern": "\\S"}
  }
}
```

### 等待绑定retire请求Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "03-04-resource-retire-request.schema.json",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "processing_order_ref",
    "category",
    "dispatch_seq",
    "request_id",
    "reason_code"
  ],
  "properties": {
    "processing_order_ref": {"type": "string", "pattern": "\\S"},
    "category": {"enum": ["plus", "pro_5x", "pro_20x"]},
    "dispatch_seq": {"type": "integer", "minimum": 1},
    "request_id": {"type": "string", "pattern": "\\S"},
    "reason_code": {"const": "MANUAL_REQUEUE"}
  }
}
```

### 等待绑定retire成功响应Schema

retire成功只能返回下列严格四字段对象；没有`RETIRED`或`REJECTED`第三种状态：

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "03-04-resource-retire-response.schema.json",
  "type": "object",
  "additionalProperties": false,
  "required": ["status", "reservation_ref", "resource_ref", "reason_code"],
  "properties": {
    "status": {"const": "WAITING_RESOURCE"},
    "reservation_ref": {"type": "null"},
    "resource_ref": {"type": "null"},
    "reason_code": {"const": "REQUEST_RETIRED"}
  }
}
```

`ReservationDecision.from_payload`必须拒绝非Mapping、缺字段、附加字段、错误JSON类型、未知状态和不符合状态组合的字段。决策状态仅有`RESERVED`和`WAITING_RESOURCE`。`RESERVED`必须含非空不透明`reservation_ref`和`resource_ref`且`reason_code`为`null`；`WAITING_RESOURCE`必须使用上述三个标准原因码之一且两个引用均为`null`。03只持久化和原样传递不透明引用，只审计原因码，不解释它们或据此读取卡资料。

`ResourceRequest.to_payload`必须始终生成严格四字段对象。释放载荷必须复用原请求四字段并只增加`reservation_ref`；04按该载荷保持幂等。原因是`NO_ELIGIBLE_RESOURCE`的`WAITING_RESOURCE`是可重试非终态：同一四字段可在资源恢复后至多推进为一次`RESERVED`；一旦预留成功，重放必须返回完全相同的两个opaque引用。原因是`REQUEST_SUPERSEDED`或`REQUEST_RETIRED`时，旧请求永久终止。04拥有资源资格、分类隔离、已明确释放旧绑定的supersede、从未预留等待绑定的retire、标准原因码、预留/释放和卡计数，03不实现这些规则。

`REQUEST_SUPERSEDED`和`REQUEST_RETIRED`都使用`WAITING_RESOURCE`线状态表达终止的旧请求，不是新的订单状态。调度收到任一原因时都把该订单转为`manual_required`并继续扫描后项，但审计动作必须分别记录为superseded和retired。03/04集成必须验证旧ID永久失败关闭、新旧并发最多一个有效绑定，并区分两条ID更替路径：预留后补偿仅在`release`明确返回`None`后轮换资源请求ID而保持当前`dispatch_seq`；等待单手工重排仅在retire精确成功后同时生成新队尾`dispatch_seq`和新资源请求ID。

retire请求必须复用旧绑定的订单引用、类别、当前`dispatch_seq`和`resource_request_id`，只增加`reason_code=MANUAL_REQUEUE`。04对相同五字段请求保持幂等；精确成功重放必须始终返回同一四字段`WAITING_RESOURCE/REQUEST_RETIRED`响应。retire拒绝、异常、超时或任何非精确响应时，03回滚本地事务并保持旧等待绑定不变；不得分配新序号、生成新ID或写成功审计。若04已精确确认成功而03后续本地写入或提交失败，03以`REQUEST_RETIRED`原因最佳努力转`manual_required`并保留旧ID，防止已退休请求重新进入普通调度。

资源恢复事件只需携带类别、事件请求ID和资源版本；03适配层将其映射为本地`restore_category(category, command_id)`，以`command_id`去重，并保持订单当前`dispatch_seq`及`resource_request_id`。恢复后的调度必须使用新的调度`command_id`，但发往04的订单资源`request_id`保持不变。

## 未来执行适配层

未来执行适配层拥有浏览器任务协议、实际业务执行、心跳/租约以及最终业务结果的翻译。它可以在结果发生后：

- 以独立`command_id`幂等通知03调用`record_result`更新订单状态；
- 独立以幂等请求通知04更新成功/失败计数及释放资源。

03与04之间不传递浏览器最终业务结果。`record_result`只接受`manual_required`、`completed`或`failed`等冻结结果状态，不执行浏览器动作，也不替04计数。

## 旧Chrome1废弃边界

旧美国Chrome1 worker、领取/心跳/结果端点及其任务协议全部废弃，并明确排除本轮实现。03不兼容、不调用、不修改、不发布任何旧Chrome1脚本、服务或协议，也不为其建立桥接、回退或双写路径。

新的浏览器执行系统及最终结果协议由未来执行适配层在后续阶段独立设计。该设计不得以复用旧Chrome1入口为前提；本轮仅保留03订单状态入口与04资源预留/释放边界，不连接任何真实浏览器执行流。
