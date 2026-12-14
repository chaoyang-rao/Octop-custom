# 标准运营系统与培训管理平台 MCP 企业接入

两项连接使用 Octop 企业授权中心现有 HTTPS 入口。成员通过「连接器 → 企业 MCP」同步管理员分配的项目，再用本人在对应业务系统的有效会话完成 Bearer 授权。Octop 的目录分配和业务系统数据权限各自生效，目录只保存地址和授权方式。业务源站负责校验每次请求使用的账号权限。

| 企业目录 ID | HTTPS 路径 | 本人令牌 |
| --- | --- | --- |
| `standard-operations` | `/team-mcp/standard-operations` | 标准运营系统 `qc_session` 的值 |
| `training-platform` | `/team-mcp/training-platform` | 培训管理平台 `training_session` 的值 |

标准运营开放线上模板、规则、标准资料和登记过的线上素材。培训开放业务查询。标准运营本机快照、会触发同步的原图请求，以及培训包中输出到本机磁盘的附件下载，仍使用原本机版本。

## 服务部署

`scripts/enterprise_mcp/project_bridge.py` 使用 Octop 已安装的 Python MCP SDK。把桥接文件放在 `/opt/octop-enterprise/project-mcp/`，用相同版本的 Octop Python 环境提供 `.venv`。在该目录的 `packages/` 放置两个项目提供的运行包。标准运营包只需部署打包后的 `server.mjs`、许可文件和内容为 `{"datasets":{}}` 的 `snapshots/manifest.json`，无需上传本机快照和素材。培训包需要用 Node.js 22 或更新版本运行 `npm ci --omit=dev`。业务会话随各次请求进入隔离的子进程，部署包和服务环境均无需共享业务凭据。

业务服务器使用专用 SSH 账号 `octop-mcp-tunnel`，公钥使用 `restrict,port-forwarding,permitopen="127.0.0.1:8096",permitopen="127.0.0.1:8081",command="/usr/sbin/nologin"` 约束。私钥只在 Octop 服务器通过 systemd 凭据加载。业务服务器主机公钥经核对后保存为 `/etc/octop/project-mcp/known_hosts`。`project_bridge_tunnel.service` 安装为 `octop-project-mcp-tunnel.service`，`project_bridge.service` 安装为 `octop-project-mcp.service`。两端业务通信走 SSH 隧道，HTTP 服务和转发端口只监听本机回环地址。

在现有企业 TLS `server` 块引入 `project_bridge.nginx.conf`。先校验 `nginx -t`，再平滑重载。两条 HTTPS 路径在未带业务凭据时应返回 401，带有效业务凭据时才可以发现或调用工具。企业受众调整在「企业授权中心 → 成员开放权限」，普通成员账户仍需各业务系统已有的权限。

## 目录分发和验收

1. 在企业 MCP 目录草稿新增表中两条记录。地址使用企业授权中心的 HTTPS 源站加对应路径，授权方式选择个人 MCP 令牌。首次发布只分配给明确授权的试用账号。
2. 试用成员在 Octop 同步企业 MCP，授权后分别用当前账号查询标准运营系统会话和培训平台身份。核对正确及错误令牌、未分配账号、TLS 证书、工具列表和原有条目。
3. 管理员再按实际需要给其他同事勾选这两项。成员可在聊天或专家设置中选择连接器。

使用现有企业 MCP 目录回滚功能可撤回目录发布。服务侧回滚时，移除 TLS 配置中的本次引用，校验并重载 Nginx，再停用本次单独部署的两项 systemd 服务。

## 2026-12-03 上线验证

- 企业目录版本从 13 更新到 14，12 项中包含本次新增的两个条目。首次分发范围为当前管理员。另核对了 5 名已验证成员的目录，未分配时均看不到这两项，两项均可在成员开放权限中单独勾选。
- Octop 客户端同步到了版本 14，两项连接均显示企业 HTTPS 地址和本人授权入口。真实业务账号授权后的查询尚待验收。
- 两个 HTTPS 入口通过证书校验，匿名和无效令牌均返回 HTTP 401。业务源站通过专用 SSH 隧道返回健康或就绪 HTTP 200。隔离环境使用真实 MCP 程序验证了标准运营 3 个工具、培训 64 个工具，以及两个业务账号的数据隔离。

## Octop 内置一键授权试点

从「连接器 → 企业 MCP → 一键授权」发起。已有企业网关连接复用 Octop 企业身份。标准运营和培训管理也沿用 Octop 企业登录及已有飞书回调。企业桥确认设备、成员及目录权限后，向对应业务平台提交短时只读委托。培训管理用本人飞书身份找到业务账号。标准运营缺少身份映射时，成员从已登录的标准运营页面确认一次账号绑定。

业务会话仅在服务端使用。Octop 收到按成员和项目限定的短时 MCP 凭据。项目桥在每次请求时重新校验企业权限，业务平台继续核对账号及只读权限。试点仅对配置的成员生效，已有目录分配和个人令牌入口可以继续使用。

### 试点服务配置

- 项目桥部署时将 `project_authorization.py` 和 `project_bridge.py` 放在同一目录。授权通过企业 HTTPS 入口的 `/team-mcp/<id>/authorization/builtin` 和 `/authorization/link` 路由进入项目桥。其中账号绑定仅用于标准运营。
- 设置 `OCTOP_PROJECT_AUTH_CENTER` 为原有授权中心的 HTTPS 源站，并设置 `OCTOP_MCP_PILOT_SUBJECT` 为试点成员的企业主体。按项目配置 `OCTOP_PROJECT_AUTH_STANDARD_OPERATIONS_*` 和 `OCTOP_PROJECT_AUTH_TRAINING_PLATFORM_*` 下的 `ORIGIN` 与 `DELEGATION_SECRET`。业务 HTTPS 地址须包含对应的 `/octop-mcp-pilot/<id>` 路径。两项目使用各自的密钥，由企业桥和对应业务服务分别保管。
- 已部署的业务试点服务在 `/api/octop-mcp/delegate` 验证委托签名、主体、用途及有效期，再签发短时业务会话。标准运营还在 `/api/octop-mcp/link` 核验绑定票据和本人当前的业务登录。业务服务的部署配置随各系统独立管理。
- 项目桥未配置委托时继续接受原个人令牌。重启试点项目桥后，成员可重新点击一键授权。
