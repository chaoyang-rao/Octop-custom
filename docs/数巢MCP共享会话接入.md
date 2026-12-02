# 数巢 MCP：本地查询，服务器维护登录

同事在本地 Octop 中查询数巢，数巢账号只在原服务器维护登录。企业中心验证成员授权后，通过专用 SSH 通道调用原有受管入口 `/opt/aihuishoubi-mcp/run-mcp`，继续使用服务器既有凭据缓存和固定身份保护。

## 成员如何使用

1. 管理员在企业授权中心的成员开放权限中，给需要使用的同事勾选“数巢”。新条目先只对原账号负责人开放，其他成员不会自动获得权限。
2. 同事在本地登录企业版 Octop，打开“连接器 → 企业 MCP”，点击“立即同步”或等待目录同步。
3. 将“数巢”选择给需要查询的专家。沿用企业身份授权，不需要重新登录数巢，也不需要安装 SSH 或复制服务器凭据。

工具仅限 `table.search`、`table.describe`、`table.query`。数巢看到的是共享账号，数据范围按这个账号的数巢权限；Octop 单独控制哪些成员可调用，并在企业网关记录调用人和工具名，不记录原始查询数据。

## 登录与隔离

- 成员凭据只用于 Octop 网关，不是数巢 access token 或 refresh token。数巢凭据不离开原服务器。
- 多个成员复用一个受管代理进程，排队执行；客户端请求编号会转换，防止不同成员的相同编号串结果。
- 专用 SSH 密钥只允许从企业中心执行固定的受管 MCP 命令，不允许终端、端口转发或代理转发。
- 日常查询不调用 CAS 登录、登出、清理缓存或替换身份。官方受管入口仍可按原规则静默续期。
- 无法续期时返回 `manual_login_required`，由原账号负责人使用既有服务器登录助手处理。成员不会自动发起新登录。
- 新服务只监听企业中心回环地址；内层 HTTPS 路径同时限制来源和独立服务凭据。对外入口仍是受成员授权保护的企业 MCP 网关。

## 部署与验证

转接实现与服务定义在 `scripts/enterprise_mcp/shuchao_bridge.mjs`、`shuchao_bridge.service`。服务器安装由 `install_shuchao_bridge.py` 准备；`patch_shuchao_center.py` 仅在当前线上版本的副本中追加数巢接入，保留线上成员权限、审计和会话保护。`publish_shuchao.py` 从标准输入接收独立转接凭据，并通过项目服务写入加密凭据与新目录版本。

现有客户端可以同步新增目录，不需要重新发布客户端。服务器登录到期仍受数巢和公司认证策略控制，本接入不延长登录有效期。

验证命令：

```sh
node --test scripts/enterprise_mcp/test_shuchao_bridge.mjs
uv run pytest tests/unit/enterprise_resources/test_mcp_gateway.py -q
make all
```

本次线上结果及回滚位置以 `output/shuchao-mcp-20261130/verification.json` 为准；没有实际验收的成员电脑不计为已完成。
