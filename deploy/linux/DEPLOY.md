# Linux HTTPS 部署

本版本的公开地址是 https://mcpgateway.geehy.com，宿主机为 10.100.3.74。使用 HTTPS 交付目录里的 ZIP 和配套 install-gateway.sh。公司域名在部署服务器和客户端都需要解析到该宿主机。

## 安装

在堡垒机的 Linux 终端运行：

```bash
mountpoint -q /data && mkdir -p /data/mcp-gateway/incoming
```

通过堡垒机把两个交付文件上传到该目录，再运行：

```bash
cd /data/mcp-gateway/incoming && bash install-gateway.sh
```

安装脚本检查域名、证书和上传文件，并为全新机器准备 Docker。旧实例已有不同密钥或不同证书时，会保留这些文件并提示核对。

## 随包配置

- 实例配置落在 /data/mcp-gateway/config/gateway.env。证书链和私钥落在该目录下的 tls 中，由 Compose 只读挂载，私钥访问权限限于 root 和容器运行组。
- Registry 容器里的 Nginx 提供外部 443，使用容器 8443。启动时用上游 HTTPS 模板生成配置，自动加载本目录的路由片段。
- 公司公开的 CAS 路径是 /authorize、/cas/callback 和 /renew。UC 取证由 Registry 通过容器回环地址 127.0.0.1:8093 访问 shim。公网入口上的取证路径返回 404。取证接口要求内部身份校验。
- Keycloak realm／client 和 shim 的 Mongo 用户由初始化脚本设置。CAS 签发的 UC Token 仅在后端使用，沿用已加密的 Mongo 存储。

## Windows 验收

打开 https://mcpgateway.geehy.com，确认浏览器信任证书并检查登录。WorkBuddy 使用 https://mcpgateway.geehy.com/airegistry-tools/mcp。HR 的地址和员工权限由管理员在网关 UI 配置，选择 UC Provider 后再验证搜索和调用。容器启动、域名可达、CAS 登录、UC 取证和 HR 调用分别记录实测结果。

## 更新员工工具搜索

更新 `registry` 和 `mcpgw-server` 两个镜像。Registry 启动时会更新内置 AI Registry 的描述。若员工 scope 逐个列出 AI Registry 工具，把 `get_registry_tool_schema` 加到已有的 `search_registry_tools` 和 `invoke_tool` 旁边。员工随后可在 WorkBuddy 问「我还剩多少假」，检查 Agent 能否找到 HR 工具、读取 Schema 并调用。

员工工具搜索默认要求余弦相似度严格大于 `0.60`。需要调整时，在 `/data/mcp-gateway/config/gateway.env` 设置 `MCPGW_TOOL_SEARCH_MIN_SIMILARITY`，再用 Compose 重建 `mcpgw-server` 容器。使用同一组有权限的员工和现有 BGE 索引对比阈值。在已配置 `WORKBUDDY_GATEWAY_MCP_URL` 和 `WORKBUDDY_TOKEN_DIR` 的测试机运行以下命令，每次把 `--out` 指向对应阈值的目录。对比报告中的命中率和返回工具数。

```bash
python scripts-local/eval_tool_search.py --queries tests/fixtures/workbuddy/eval-queries-v2.json --out eval-060
```

服务删除已覆盖工具索引。若要清理历史残留，先用管理员 CLI 的 `embeddings-stale` 检查，再用 `embeddings-stale-cleanup --paths` 清理确认过的索引 ID。

## 定时检查闲置 DCR 客户端

在当前发布目录执行以下命令。目录名要与 Compose 使用的 `BUILD_VERSION` 一致。任务复用已安装的 CAS shim 镜像和 Compose 内网访问 Keycloak，宿主机不需要 Python。每日报告和观察记录位于 `/data/mcp-gateway/dcr-cleanup`。

```bash
release_id=${PWD##*/}
sudo install -d -m 0700 /data/mcp-gateway/dcr-cleanup
sudo install -m 0644 deploy/linux/mcp-gateway-dcr-cleanup@.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo BUILD_VERSION="$release_id" bash deploy/linux/compose.sh run --rm --no-deps dcr-cleanup --dry-run
sudo less /data/mcp-gateway/dcr-cleanup/report.json
sudo systemctl enable --now "mcp-gateway-dcr-cleanup@$release_id.timer"
```

从报告取得内部 `id`。根据注册记录确认 DCR 来源后，通过 `sudoedit /data/mcp-gateway/dcr-cleanup/approved-ids.txt` 写入内部 ID，每行一个。删除模式需要 Keycloak 在 **Realm settings → Events → User events settings** 开启保存事件，保留时间至少 30 天，并明确保存 `LOGIN`、`CODE_TO_TOKEN`、`REFRESH_TOKEN`、`CLIENT_LOGIN` 和 `TOKEN_EXCHANGE`。脚本同时检查活动记录与在线、离线会话，历史不足时报告 `history_unavailable`。

确认连续至少 30 天的检查结果，并在报告中看到 `eligible` 后，可执行 `sudo touch /data/mcp-gateway/dcr-cleanup/apply` 开启定时删除。删除这个开关文件即可切回报告模式。手动传 `--dry-run` 始终只生成报告。

更新发布时先停用旧版本 timer，再从新发布目录安装并启用新版本 timer。两者使用同一份观察记录。
