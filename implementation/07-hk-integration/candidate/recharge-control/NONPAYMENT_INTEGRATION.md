# 香港非支付候选接入合同

## 发布范围

本候选只包含卡池元数据、四个卡池页面、03/04 reserve/release/retire wire、余额 Provider 边界和 disabled/mock outbox。它不包含浏览器、worker、自动执行、远程派单、订单源、真实通知、支付、真实卡资料或 provider 凭据。

新版 BalanceProvider 契约待下一阶段注入。当前默认 `DisabledBalanceProvider` 不执行 I/O；`FakeBalanceProvider` 只用于纯合成离线测试。

## 四页与只读 HTTP

页面严格为：

```text
/business-v2/public
/business-v2/plus
/business-v2/pro_5x
/business-v2/pro_20x
```

卡池元数据合同版本为 `card-pool-metadata.v1`：

```text
GET /api/business-v2/cards/{public|plus|pro_5x|pro_20x}
GET /api/business-v2/pools
GET /api/business-v2/events
```

所有响应设置 `Cache-Control: no-store`。卡列表只来自独立卡池数据库及固定 legacy 元数据 allowlist，不读取或返回真实卡资料、客户资料、provider 原始响应或凭据。

`GET /api/business-v2/orders` 固定返回 HTTP 503：

```json
{"ok":false,"error":"ORDER_SOURCE_OFFLINE","status":"OUT_OF_SCOPE_THIS_PHASE"}
```

该路由不调用传入 reader、旧 worker 或远程队列。

## 管理与资源 HTTP

POST 请求使用精确字段集合，缺失或额外字段均返回 `INVALID_REQUEST`：

```text
/api/business-v2/cards/move
/api/business-v2/cards/limits
/api/business-v2/cards/recover
/api/business-v2/cards/state
/api/business-v2/pools/minimum-balance
/api/business-v2/pools/balance-sync
/api/business-v2/events/consume
/api/business-v2/resource/reserve
/api/business-v2/resource/retire
/api/business-v2/resource/release
```

普通 reserve 请求严格为 `processing_order_ref`、`category`、`dispatch_seq`、`request_id` 四键，并返回严格四键 Decision。正常无资源返回 `WAITING_RESOURCE / NO_ELIGIBLE_RESOURCE`。

retire 是独立的显式人工重排端点。请求严格为上述四键加 `reason_code` 五键，且 `reason_code` 只能是 `MANUAL_REQUEUE`；请求不含 `reservation_ref`。首次成功和相同请求的幂等重放均以 HTTP 200 返回以下严格四键 Decision：

```json
{"status":"WAITING_RESOURCE","reservation_ref":null,"resource_ref":null,"reason_code":"REQUEST_RETIRED"}
```

retire 后，使用已退役旧身份进行的 reserve 重放必须终止并返回同一 `REQUEST_RETIRED` Decision，不得重新选卡或预留。release 仍严格为普通四键加 `reservation_ref` 五键，并以空 body 成功。

## BalanceProvider

Provider 只实现：

```python
read_category(category) -> BalanceBatch
```

`BalanceObservation` 只含 opaque `resource_key`、固定 `category`、`ok|missing|error` 和整数 `balance_minor`。非 `ok` 状态不得携带余额。合同不定义任何现有供应方端点、认证、字段或返回结构。

- `disabled`：该分类卡余额统一转为 `missing`，保持不可选。
- provider 异常或非法 batch：异常被隔离，该分类卡余额统一转为 `error`，响应不泄露异常文本。
- `ready`：未出现在完整分类快照中的卡转为 `missing`；未知 opaque key 被计数并忽略。
- 分类同步不跨池，不接受 `public`。

## Outbox

`POST /api/business-v2/events/consume` 只接受：

```json
{"mode":"disabled","limit":100}
```

或 `mode=mock`。其他模式拒绝。内置消费者不包含企业微信地址、凭据或网络实现，也不会真实发送。

## 阻塞

- 真实 BalanceProvider、新版协议、绑定注入和运行期所有权待下一阶段确定。
- 07 中的 `card_pool_domain.py` 必须由组长同步 04 最新权威版本后再做总回归；本接入任务不自行修改领域生命周期。
- 旧 `app.py`、`yika_api.py` 和旧测试不属于本候选发布门禁，manifest 由组长排除。
