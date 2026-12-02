# 企业微信智能机器人 × Dify（多机器人）

把企业微信智能机器人的消息转发给 Dify，再把流式回答回给用户。

同一份代码可以同时连接**多台**企微机器人，每台对接不同的 Dify 应用；
会话、图片、消息去重、并发、健康状态全部按机器人隔离，互不串扰。

---

## 功能

- **多机器人**：一个进程连接多台企微机器人，每台一套 Dify 配置
- **流式回复**：先回“正在思考…”，之后持续更新同一条消息
- **文字 / 语音 / 图文混排**：语音直接用企微自带的转写文本
- **图片**：单发图片先暂存，下一条文字一起发给 Dify；支持 JPG / PNG / WEBP / SVG
- **会话管理**：同一个会话串行，不同会话并发；会话过期自动清理
- **并发保护**：每个机器人独立并发池；单个会话有排队上限
- **消息去重**：同一个 `msgid` 只处理一次
- **群聊**：只处理 @机器人 的消息，可配置群白名单
- **健康检查**：一个 HTTP 端口聚合所有机器人状态
- **Docker**：自带镜像和 HEALTHCHECK

---

## 目录结构

```text
.
├── dify_on_wecom/
│   ├── main.py                 # 入口：加载配置并启动 MultiBotService
│   ├── __main__.py             # 支持 python -m dify_on_wecom
│   ├── service.py              # 多机器人容器：健康检查、连接、关闭
│   ├── wecom_app.py            # 单个机器人的全部逻辑（WeComBot）
│   ├── config.py               # 环境变量 / bots.json 读取与校验
│   ├── dify_client.py          # 调 Dify：上传文件、SSE 流式读取
│   ├── session.py              # conversation_id 本地会话管理
│   ├── images.py               # 图片校验、落盘、暂存、过期清理
│   ├── filters.py              # 前缀、@ 提及、群白名单、截断
│   ├── health.py               # HTTP /health
│   ├── healthcheck.py          # 容器探针
│   └── wecom_contacts.py       # 可选：把 open_userid 解析成 姓名(工号)
├── bots.example.json           # 多机器人配置模板
├── .env.example                # 环境变量模板（每一项都有注释）
├── image_pipeline/             # 图片处理单独抽出来的可复用版本
├── docs/                       # 代码导读、图片设计说明
├── tests/                      # 离线测试，不需要真实凭证
├── Dockerfile
└── requirements.txt
```

---

## 环境要求

- Python **3.12**（Docker 镜像使用 3.12）
- 企业微信智能机器人的 `bot_id` + `secret`（长连接模式）
- Dify 应用的 `API Key` 和 `API Base`

依赖只有四个，见 `requirements.txt`。

---

## 快速开始（本地）

### 1. 安装依赖

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> Linux / macOS 用 `python3.12 -m venv .venv` 和 `source .venv/bin/activate`。

### 2. 准备配置

```powershell
Copy-Item .env.example .env
Copy-Item bots.example.json bots.json
```

然后编辑两个文件：

- `.env`：至少保留 `BOTS_CONFIG_FILE=bots.json`
- `bots.json`：把示例里的占位符换成真实的 `DIFY_API_KEY`、`WECOM_BOT_ID`、`WECOM_SECRET`

> `bots.json` 里是真实密钥，不要提交、不要外发。

两个注意点：

- 不需要“把 open_userid 解析成姓名(工号)”时，把 `.env` 里的
  `WECOM_CORP_ID` 和 `WECOM_CORP_SECRET` **都留空**（`.env.example` 默认就是空的）。
  如果填了其中一个，两个都必须填真实值，否则启动会报配置错误。
- 每台机器人的 `IMAGE_STORAGE_DIR` 不写时，会自动变成
  `data/images/<机器人名>`，不用手动配置。

### 3. 启动

在**项目根目录**执行：

```powershell
py -3.12 -m dify_on_wecom.main
```

也可以用：

```powershell
py -3.12 -m dify_on_wecom
```

看到类似日志就说明连上了：

```text
[报销] 企微机器人认证成功
全部机器人已启动，健康检查地址: http://127.0.0.1:8080/health
```

### 4. 检查状态

```powershell
curl.exe http://127.0.0.1:8080/health
```

---

## 配置

### `.env`：全局默认值

`bots.json` 里没写的字段，都继承这里的值。最常用的几项：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BOTS_CONFIG_FILE` | 空（必填） | 多机器人配置文件，例如 `bots.json` |
| `DIFY_API_BASE` | `https://api.dify.ai/v1` | Dify 地址 |
| `DIFY_APP_TYPE` | `chatbot` | `chatbot` / `agent` / `workflow` |
| `HEALTH_HOST` / `HEALTH_PORT` | `0.0.0.0` / `8080` | 健康检查监听地址 |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `MAX_CONCURRENT_TURNS` | `20` | 每个机器人同时打 Dify 的上限 |
| `SESSION_QUEUE_SIZE` | `3` | 单会话积压上限（1 条处理 + 2 条排队） |
| `WECOM_STREAM_MAX_SECONDS` | `60` | 单轮回复最长等待秒数 |
| `IMAGE_MAX_BYTES` | `1048576` | 单张图片上限（1MB） |
| `IMAGE_MAX_PER_USER` | `3` | 每人最多暂存几张 |
| `IMAGE_TTL_SECONDS` | `300` | 暂存有效期（5 分钟） |

完整列表和注释见 `.env.example`。

### `bots.json`：多机器人

最直观的扁平写法（键名和 `.env` 完全一致）：

```json
{
  "bots": [
    {
      "name": "报销",
      "DIFY_API_BASE": "https://api.dify.ai/v1",
      "DIFY_API_KEY": "app-xxxxxxxx",
      "DIFY_APP_TYPE": "chatbot",
      "WECOM_BOT_ID": "aib-xxxxxxxx",
      "WECOM_SECRET": "your-bot-secret",
      "IMAGE_STORAGE_DIR": "data/images/报销"
    },
    {
      "name": "人资与行政",
      "DIFY_API_KEY": "app-yyyyyyyy",
      "WECOM_BOT_ID": "aib-yyyyyyyy",
      "WECOM_SECRET": "your-bot-secret-2"
    }
  ]
}
```

也支持按 `wecom` / `dify` / `limits` / `storage` 分组的嵌套写法，
两种可以混用，同一个字段顶层优先。嵌套示例见 `docs/代码导读.md`；
`bots.example.json` 用的是扁平写法。

规则：

- `name` 不能重复（用于日志、`/health` 和默认图片目录）
- `WECOM_BOT_ID` 不能重复（同一个企微机器人不能配两次）
- 图片目录不能重复（否则清理任务会互删文件）
- 没写 `IMAGE_STORAGE_DIR` 时自动变成 `data/images/<机器人名>`
- 相对路径（配置文件、图片目录）统一按**项目根目录**解析

### Dify 应用类型

| `DIFY_APP_TYPE` | 图片怎么传 |
| --- | --- |
| `chatbot` / `agent` | 放在请求顶层的 `files` 数组 |
| `workflow` | 放在 `inputs[DIFY_IMAGE_INPUT_KEY]`，变量类型必须是 file |

### 企业微信侧

- 智能机器人使用**长连接**，不需要公网回调地址
- 群聊只有 @机器人 时才会收到回调
- `GROUP_NAME_WHITE_LIST=["ALL_GROUP"]` 放行所有群，也可以填具体群 `chatid`
- 单聊默认不需要前缀（`SINGLE_CHAT_PREFIX=[""]`）

---

## 机器人会怎么回复

| 用户操作 | 行为 |
| --- | --- |
| 单聊发文字 | 直接问 Dify，流式回复 |
| 群里 @机器人 发文字 | 去掉 @ 后问 Dify |
| 只发 1 张图片 | 暂存，回复“已收到 N 张，会和下一条文字一起发送” |
| 再发文字 | 暂存图片 + 文字一起发给 Dify |
| 一条消息里图片+文字 | 不暂存，直接一起发 |
| 连续发多张 | 每人最多 3 张，超出提示 |
| 回复“删除” | 清空该用户暂存图片（群里 `@机器人 删除` 同样生效） |
| 图片超过 1MB / 格式不对 | 不落盘，直接回复原因 |
| 暂存超过 5 分钟 | 后台任务自动删除 |
| 本轮问答结束 | 删除本轮用过的本地图片 |
| 图片上传 Dify 失败 | 跳过这张图，用纯文字继续，并在回答前提示 |

并发与超时：

- 同一个会话串行，不同会话并发
- 单会话积压超过 `SESSION_QUEUE_SIZE`：回复“上一条还在处理中，请稍后再发”
- 机器人并发名额等不到：回复“当前咨询较多，请稍后再试”
- 单轮超过 `WECOM_STREAM_MAX_SECONDS`（默认 60 秒）：返回已有内容，没有内容则回超时提示

Dify 异常：

- 会话在 Dify 侧失效（400/404）：清空会话重试一次
- 网络抖动 / 5xx / 限流且还没输出内容：等 `DIFY_RETRY_DELAY_SECONDS` 后重试一次
- 其他错误：回复 `DIFY_ERROR_REPLY`（留空使用内置文案）

---

## 健康检查

```powershell
curl.exe http://127.0.0.1:8080/health
```

返回所有机器人的状态，整体 `status` 取最差的那个：

```json
{
  "service": "dify_on_wecom",
  "version": "1.0.0",
  "status": "ok",
  "running": true,
  "bots_count": 2,
  "bots_ok": 2,
  "bots": [
    {
      "bot": "报销",
      "status": "ok",
      "wecom_connected": true,
      "wecom_authenticated": true,
      "dify_app_type": "chatbot",
      "active_sessions": 0,
      "pending_turns": 0,
      "staged_images": 0
    }
  ]
}
```

| 状态 | 含义 | HTTP |
| --- | --- | --- |
| `starting` | 启动宽限期内还没连上（默认 120 秒） | 200 |
| `ok` | 已连接且已认证 | 200 |
| `degraded` | 断连，但没超过阈值 | 200 |
| `unhealthy` | 断连超过 `HEALTH_UNHEALTHY_AFTER_SECONDS`（默认 300 秒） | 503 |

容器探针：

```powershell
py -3.12 -m dify_on_wecom.healthcheck
```

---

## Docker

```bash
docker build -t dify-on-wecom .

docker run -d --name dify-on-wecom \
  -e BOTS_CONFIG_FILE=bots.json \
  -v "$PWD/bots.json:/app/bots.json:ro" \
  -v "$PWD/data:/app/data" \
  -p 8080:8080 \
  dify-on-wecom
```

说明：

- `bots.json` 不打进镜像，运行时挂载
- `data` 目录要挂载，否则容器重建后暂存图片目录会丢
- 需要改全局配置时，用 `-e` 传环境变量，或把 `.env` 挂到 `/app/.env`
- 改了 `HEALTH_PORT` 时，用 `-e HEALTH_PORT=xxxx` 传（`healthcheck` 只读环境变量，
  不读 `.env`），并同步修改端口映射

---

## 多机器人 / 多进程

### 一个进程跑多台机器人（默认）

直接往 `bots.json` 的 `bots` 数组里加对象，重启即可。
所有机器人共用一个健康检查端口，Ctrl+C 会一起停掉。

### 一个进程只连一台（按机器人分片）

同一个机器人**不要**跑多个进程 / 副本，否则会话、去重、暂存图片会各算各的。
需要扩容时，优先加机器人，而不是给同一台机器人加副本：

```text
进程 1  BOTS_CONFIG_FILE=bots.报销.json   HEALTH_PORT=8080
进程 2  BOTS_CONFIG_FILE=bots.人资.json   HEALTH_PORT=8081
```

- 每个 `bots.json` 里只放一个机器人对象
- 同一台机器上同时跑，`HEALTH_PORT` 必须不同
- 图片目录本来就按机器人名分开，不需要额外处理

---

## 测试

项目内测试不需要真实企微 / Dify 凭证（在项目根目录执行）：

```powershell
py -3.12 tests\test_multibot.py    # 配置、会话、去重、图片、健康、关闭
py -3.12 tests\test_hardening.py   # 健康状态、重试、回复兜底、图片降级
```

图片处理单独抽出来的版本在 `image_pipeline/`，有自己的 README 和可运行示例：

```powershell
cd image_pipeline
py -3.12 demo.py
py -3.12 multi_bot_demo.py
```

---

## 文档

- `docs/代码导读.md`：代码结构、隔离矩阵、消息处理流程
- `docs/图片消息设计说明.md`：图片链路的设计取舍和常见坑
- `image_pipeline/README.md`：图片模块的独立使用说明

---

## 常见问题

**启动报“必须配置 BOTS_CONFIG_FILE”**
没有 `.env`，或环境变量里没有这一项。复制 `.env.example` 为 `.env` 即可。

**`/health` 一直是 `starting`**
默认有 120 秒启动宽限期。超过还连不上就看日志里的企微认证错误。

**群里 @机器人 没反应**
确认真的 @ 了机器人，并且群 `chatid` 在 `GROUP_NAME_WHITE_LIST` 里
（或配置成 `ALL_GROUP`）。

**Dify 返回 401**
`DIFY_API_KEY` 和 `DIFY_API_BASE` 不匹配。注意 UAT 地址和 `api.dify.ai` 的 Key 不能混用。

**图片发了，但模型没识别**
先确认 Dify 应用使用的模型支持视觉输入；
workflow 应用还要把 `DIFY_IMAGE_INPUT_KEY` 配成文件类型的输入变量。

**8080 端口被占用**
改 `HEALTH_PORT`，或在启动前停掉旧进程。

**可以只用图片、不要文字吗**
不行。Dify 的 `query` 不能为空，所以单发图片会先暂存，等用户下一条文字一起发。

---

## 安全

- `bots.json` 和 `.env` 可能包含真实密钥，**不要提交到仓库、不要外发**
- 发给别人时，用 `bots.example.json` / `.env.example` 模板即可
- 如果密钥泄露，去企业微信后台和 Dify 后台重新生成
