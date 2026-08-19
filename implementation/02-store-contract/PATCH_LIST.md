# 02 商城批量CDK候选补丁清单

## 本目录实际变更

| 文件 | 变更 |
|---|---|
| `contract/types.go` | quantity、批次generation、有序CDK refs、sold_out/released终态、客户多码查看、控制台事实类型、固定300秒和正确中文登记备注 |
| `contract/ports.go` | 原子批量预留、原批发放、释放后重领发放、整批释放/揭示，以及Repository的sold_out与批量CAS；不保留旧单码兼容别名 |
| `contract/service.go` | 整组库存/预留/发放/释放、库存不足指纹落盘、迟到成功重领、批次校验、防御性复制和幂等处理 |
| `contract/facts.go` | 控制台只读`reserved/issued/released`事实适配器；sold_out返回空事实 |
| `contract/component.go` | 将商城命令、最终事实输入和控制台事实读取分为三个宿主表面 |
| `contract/fixture_test.go` | 合成01与Repository的全有或全无批次fixture，01不缓存库存不足负结果 |
| `contract/service_test.go` | 批量、TTL、并发、sold_out持久化/重放、重试、迟到成功和客户查看测试 |
| `contract/facts_test.go` | 控制台零写能力、generation顺序和负向字段测试 |
| `contract/component_test.go` | 三个宿主表面的组合测试 |
| `INTEGRATION_CONTRACT.md` | v2业务与原子接口合同 |
| `HOST_INTEGRATION.md` | 真实owner接线和能力隔离 |
| `HARD_GATE.md` | 执行、禁区及发布门禁 |

`catalog.go`、`adapter.go`和`secret.go`继续复用既有固定映射、最终事实输入和明文包装边界；除非格式或测试证明需要，不做无关重写。

## 不存在的补丁

本组没有生成以下内容：

- 支付实现、支付数据库/配置或支付事件生产者；
- super-store、Android或Nginx路由修改；
- 数据库migration、新业务表、history/outbox或消息总线；
- 独立服务、监听器、调度器、部署脚本或生产配置；
- CAT/YIKA真实写、真实通知或真实数据fixture。

## 交给外部owner合并

获批02范围内无法定位真实商城Repository或宿主源码。以下仅是接口handoff，**没有猜测文件路径**：

1. 01 owner提供`CDKResourcePort`五个批量原子方法及冻结SHA。
2. 商城Repository owner把quantity、batch_ref、generation、有序refs和CAS映射到现有非支付订单存储，不新增表。
3. 商城商品owner接入三固定商品的数量库存查询、创建命令和受保护多码查看。
4. 支付责任窗口只把两个最终事实映射到`FinalPayments`，不向02暴露交易字段。
5. 控制台宿主只绑定`ConsoleFactReader`，对最终事实适配器及CDK写端口保持零绑定。
6. 06在合并后的真实宿主上重新生成候选、manifest和生产验收证据。

正式合并前还需外部冻结：最大quantity、客户多码响应格式、现有订单字段编码、事件重试与重领库存不足后的人工责任。
