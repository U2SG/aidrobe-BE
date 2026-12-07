# 注册一个产品的只读节点

`adapter.py` 展示可信后端如何把一个已经鉴权的记录读取方法同时注册为产品 Tool 和版本化 DAG 节点。合成产品为 `sample_records`，`lookup(session, tenant, principal, record_id)` 必须在领域存储的查询条件中同时约束租户、可访问主体和记录。Worker 只向 Workflow History 返回 UUID。

1. 复制模板并替换产品标识、版本、Manifest、权限裁决和所属记录读取方法。使用已认证身份；不要从模型参数读取主体。
2. 将 `plugin.register()` 的注册表传给该产品 Worker 的 `DagActivities`，由服务端已接纳、已登记的 Run 启动定义。保留正在执行的旧版本。
3. 在产品 CI 中用其测试数据库替换测试中的临时表，按相同输入验证合法读取、重复读取、错误产品、无权限、跨租户、跨主体和伪造输入。写工具另行接入 `ToolGateway`，用实际领域收据验证超时、重放及补偿。
4. 公开接入还需要该产品的认证与路由、投影与出站白名单、领域提交协议和原生客户端映射。记录产品版本与契约 digest 后再开放产品能力。

[输入与 manifest](../../contracts/fixtures/plugins/record-lookup.json) · [可替换的 CI 用例](../../tests/durable/test_plugin_conformance.py)
