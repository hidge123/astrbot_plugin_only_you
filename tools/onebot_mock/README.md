# OnlyYou OneBot v11 Mock Client & Automated E2E Suite

纯 Python 标准库（零第三方依赖）实现的 OneBot v11 反向 WebSocket 虚拟协议端、Mock OpenAI 服务端与群聊/私聊端到端测试套件。

## 模块组成

- `ws_client.py`：纯 stdlib 异步 RFC 6455 WebSocket 客户端。
- `client.py`：`MockOneBotClient`（Universal 反向 WS），完整模拟群聊/私聊消息、`@`、`Reply` 引用（含内存 `get_msg` / `get_group_member_info` 应答）、`notice` 戳一戳、心跳，并实时捕获 Bot 下行的分段回复、富媒体与主动消息。
- `dashboard_client.py`：AstrBot Dashboard 登录与 OnlyYou Plugin Web API（`/api/plug/astrbot_plugin_only_you/*`）客户端。
- `mock_openai.py`：确定性 OpenAI 兼容 Mock LLM（支持非流式与 SSE 流式），提供 `/_mock/requests` 白盒检视接口，用于 GitHub Actions 零 Token CI 回归。
- `e2e_suite.py`：端到端自动化用例集（覆盖指令权限、戳一戳忽略、`RESTING`/`BUSY` 门禁、群聊 `@`+引用解线团、多人非 `@` 防抖与读空气、未读补回与主动回复开关）。
- `ci_bootstrap.py`：GitHub Actions 容器化 AstrBot 启动配置生成与就绪探针。

## 方式一：本地连接远程测试服的独立反向 WS 实例（真机大模型回归）

远程测试服 AstrBot 配置独立的 `aiocqhttp` 测试实例（如 `id: "mock_onebot"`, `port: 6198`，绑定到测试角色 `default_soul`），本机通过 SSH 隧道同时转发 Dashboard 与测试 WS 端口：

```bash
set -a; source .env; set +a
# 1. 建立 SSH 隧道（6185 -> 16185, AstrBot 容器 WS 端口 -> 16198）
ssh -N -L 16185:127.0.0.1:6185 -L 16198:${ONEBOT_TEST_CONTAINER_IP}:${ONEBOT_TEST_WS_PORT} -i "$SSH_KEY_PATH" "$SERVER_USER@$SERVER_IP" &

# 2. 运行群聊 + 私聊端到端套件
python3 -m tools.onebot_mock.e2e_suite \
  --mode live \
  --ws-url ws://127.0.0.1:16198/ws \
  --ws-token "$ONEBOT_TEST_TOKEN" \
  --dashboard-url http://127.0.0.1:16185 \
  --dashboard-user "$ASTRBOT_DASHBOARD_USERNAME" \
  --dashboard-pass "$ASTRBOT_DASHBOARD_PASSWORD" \
  --platform-id mock_onebot \
  --soul-id default_soul \
  --admin-uid "$ONEBOT_TEST_ADMIN_UID"
```

## 方式二：GitHub Actions / 本地 Docker 容器化零 Token CI

参见 `.github/workflows/e2e-onebot.yml`：启动 `mock_openai.py` + 固定标签的 AstrBot 容器（默认 `soulter/astrbot:v4.29.4`，可在 `workflow_dispatch` 手动指定 `astrbot_image` 覆盖），以 `--mode ci` 跑全套确定性群聊/私聊端到端测试。
