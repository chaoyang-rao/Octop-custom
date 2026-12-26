# 标准运营系统与培训管理平台 MCP 企业接入

两项连接已正式并入企业 MCP 网关。成员在「连接器 → 企业 MCP」同步后，用企业登录身份启用即可，无需再粘贴业务会话。管理员在「成员开放权限」中勾选后生效。网关上游仍走企业 HTTPS 桥接，并使用服务器绑定的只读业务会话；成员开放范围与调用审计由企业中心控制。

| 企业目录 ID | 成员可见地址 | 上游桥接 |
| --- | --- | --- |
| `standard-operations` | `/api/enterprise/mcp/gateway/standard-operations` | `/team-mcp/standard-operations` |
| `training-platform` | `/api/enterprise/mcp/gateway/training-platform` | `/team-mcp/training-platform` |

标准运营开放线上模板、规则、标准资料和登记过的线上素材。培训开放业务查询。标准运营本机快照、会触发同步的原图请求，以及培训包中输出到本机磁盘的附件下载，仍使用原本机版本。

## 服务部署

`scripts/enterprise_mcp/project_bridge.py` 使用 Octop 已安装的 Python MCP SDK。把桥接文件放在 `/opt/octop-enterprise/project-mcp/`，用相同版本的 Octop Python 环境提供 `.venv`。在该目录的 `packages/` 放置两个项目提供的运行包。标准运营包只需部署打包后的 `server.mjs`、许可文件和内容为 `{"datasets":{}}` 的 `snapshots/manifest.json`，无需上传本机快照和素材。培训包需要用 Node.js 22 或更新版本运行 `npm ci --omit=dev`。业务会话随各次请求进入隔离的子进程，部署包和服务环境均无需共享业务凭据。

业务服务器使用专用 SSH 账号 `octop-mcp-tunnel`，公钥使用 `restrict,port-forwarding,permitopen="127.0.0.1:8096",permitopen="127.0.0.1:8081",command="/usr/sbin/nologin"` 约束。私钥只在 Octop 服务器通过 systemd 凭据加载。业务服务器主机公钥经核对后保存为 `/etc/octop/project-mcp/known_hosts`。`project_bridge_tunnel.service` 安装为 `octop-project-mcp-tunnel.service`，`project_bridge.service` 安装为 `octop-project-mcp.service`。两端业务通信走 SSH 隧道，HTTP 服务和转发端口只监听本机回环地址。

在现有企业 TLS `server` 块引入 `project_bridge.nginx.conf`。先校验 `nginx -t`，再平滑重载。两条 HTTPS 路径在未带业务凭据时应返回 401，带有效业务凭据时才可以发现或调用工具。企业受众调整在「企业授权中心 → 成员开放权限」，普通成员账户仍需各业务系统已有的权限。

## 目录分发和验收

1. 确认企业中心已配置 `OCTOP_PROJECT_AUTH_*_ORIGIN`、`OCTOP_PROJECT_AUTH_*_DELEGATION_SECRET` 与 `OCTOP_PROJECT_MCP_SERVICE_SUBJECT`，桥接与隧道服务正常。
2. 在授权中心主机执行 `scripts/enterprise_mcp/publish_project_mcp_gateway.py --admin-user-id <管理员>`，把目录改为网关地址并发布。成员开放权限表保持不变。
3. 已开放成员同步企业 MCP 后启用连接（企业身份免填），在专家或聊天中勾选后做只读查询。未开放成员不应看到或调用这两项。

使用现有企业 MCP 目录回滚功能可撤回目录发布。服务侧回滚时，移除 TLS 配置中的本次引用，校验并重载 Nginx，再停用本次单独部署的两项 systemd 服务。

## 2026-12-03 上线验证

- 企业目录版本从 13 更新到 14，12 项中包含本次新增的两个条目。首次分发范围为当前管理员。另核对了 5 名已验证成员的目录，未分配时均看不到这两项，两项均可在成员开放权限中单独勾选。
- Octop 客户端同步到了版本 14，两项连接均显示企业 HTTPS 地址和本人授权入口。真实业务账号授权后的查询尚待验收。
- 两个 HTTPS 入口通过证书校验，匿名和无效令牌均返回 HTTP 401。业务源站通过专用 SSH 隧道返回健康或就绪 HTTP 200。隔离环境使用真实 MCP 程序验证了标准运营 3 个工具、培训 64 个工具，以及两个业务账号的数据隔离。

## 2026-12-18 网关并入

- 目录改为企业网关地址，`auth_kind=none`；上游目标仍为 `/team-mcp/standard-operations` 与 `/team-mcp/training-platform`。
- 网关按服务器绑定业务身份短时换取只读会话，再转发到桥接；成员侧不再填写 `qc_session` / `training_session`。
- 既有成员开放勾选保留。客户端同步后需重新启用一次连接以匹配新的目录指纹。
