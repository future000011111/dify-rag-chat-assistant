# 基于 Dify 工作流的聊天助手搭建及智能数据分析

一个**可私有化部署**的微信公众号智能问答系统：用户在微信里问一句，5 秒内直接收到答案；同时把对话落到 MySQL，并对历史聊天数据做清洗、分析与可视化大屏。

- 编排层：openEuler 虚拟机 + Docker Compose 部署的 Dify 1.8.0（chatflow）
- 模型层：`cloud` / `local` 双分支 —— 云端 Qwen2.5-7B 保证响应速度，或本地 Xinference `qwen-local` 实现完全不出内网的 CPU 推理
- 接入层：Windows 端 Python / Flask，负责微信安全模式加解密、超时控制与流式转发
- 数据层：MySQL 落库 + pandas 离线分析与可视化大屏
- **全程 CPU-only，不依赖 GPU**

## 解决了什么问题

| 痛点 | 本项目的做法 |
| --- | --- |
| 公有云对话服务数据外泄、隐私不足 | 编排、知识库、向量库、数据库均在内网；切到 `local` 分支后模型也在本机 |
| 商用客服定制成本高 | 用 Dify 可视化编排工作流，改提示词 / 知识库无需改业务代码 |
| 本地部署环境复杂 | Docker Compose 一键起服务，CPU 即可推理 |
| 微信公众号 5 秒被动回复硬限制 | 流式快通道 + 答案缓存 + 启动预热 + MsgId 去重 |

## 系统架构

```mermaid
flowchart LR
    U[微信公众号] -->|HTTPS 回调 /wechat| T[cpolar 内网穿透]
    T --> F[Flask 接入层<br/>app.py]
    F -->|streaming SSE| D[Dify 1.8.0 chatflow<br/>Docker Compose · openEuler]
    D -->|cloud / local 双分支| M[云端 Qwen2.5-7B<br/>或 Xinference qwen-local]
    D -->|RAG 召回| V[(Weaviate 向量库<br/>BGE-M3)]
    D -->|末尾 MCP 工具| DB[(MySQL<br/>chat_record)]
    H[历史数据 chat.sql] -->|pandas 清洗 / 分析| O[CSV · Excel · 可视化大屏]
```

数据链路分两条：

- **在线链路**：每一轮微信消息 → 接入层 → Dify chatflow → LLM 生成 → 末尾 MCP 工具 `INSERT` 写入 `chat_record`。
- **离线分析链路**：课程提供的 `chat.sql`（84252 条）清洗为 66862 条有效对话 → 导出 5 份 CSV + 大屏 Excel → 聊天密度、月度趋势、主题、情感、词频等可视化。

## 目录结构

| 文件 | 作用 |
| --- | --- |
| `app.py` | **接入层主程序**。Flask 服务 `/wechat`：SHA1 验签、AES 安全模式加解密、MsgId 去重、Dify 流式调用（4.3s 快窗口）、答案缓存与启动预热、`NO_PROXY` 内网直连。 |
| `wechat_crypto_fallback.py` | 微信消息加解密的本地实现（不依赖 wechatpy）：AES-256-CBC + PKCS7 + SHA1 签名，长度字段按**大端** `>I` 打包 / 解包。 |
| `wechat_public_bot.py` | 早期接入脚本，`start_bot.bat` 默认调用它；配置以明文写在文件内，仅用于本地演示。 |
| `mysql_server.py` | 基于 FastMCP 的 MySQL 工具服务示例（SSE，端口 8095），演示「大模型通过 MCP 工具执行 SQL」。实际落库以 Dify chatflow 末尾的 MCP 工具为准。 |
| `start_bot.bat` | Windows 启动器：先清理占用 5000 端口的旧进程，再设置 `MODEL_CHOICE` / `REPLY_MODE` / `FAST_WINDOW` 并启动接入脚本。 |
| `check_env.py` | 开机自检：本机 5000、cpolar 隧道、虚拟机 Dify:80 / Xinference:9997 / MySQL:3306 的连通性，并提示隧道地址是否变更。 |
| `selftest_wechat.py` | 协议对拍：模拟微信服务器按大端加密 → 签名 → POST → 解密回包并校验尾部 AppID。 |
| `test_aes.py` | 本地自测：向运行中的 `/wechat` 发一条加密文本消息，验证解密与回复链路。 |
| `test_dom.py` | 遗留调试脚本（Playwright 分析第三方页面 DOM），与本项目运行无关。 |

## 快速开始

### 1. 前置条件

openEuler 虚拟机（Docker / Docker Compose、Dify 1.8.0、MySQL 8.x）、Windows 端 Python 3.10.9、微信公众号、cpolar 内网穿透。

### 2. 安装依赖

```bash
pip install flask requests cryptography pymysql fastmcp
# 数据分析部分另需：pandas jieba snownlp gensim matplotlib wordcloud
```

### 3. 编排层与模型

```bash
cd dify/docker && docker compose up -d
```

在 Dify 中导入 chatflow，配置模型供应商、知识库（商品介绍文档 → 分段 → BGE-M3 向量化 → Weaviate 召回 Top-K → 重排 → 拼提示词）以及末尾的 MCP 落库工具；`inputs` 需显式传入 `model_choice`（`cloud` / `local`）。

本地模型用 Xinference 的 **REST API** 启动并显式指定 `n_threads=4`（CLI 无该参数）：虚拟机为 4 物理核、超线程暴露 8 核，按默认 8 线程跑小模型会因同步开销降到约 0.44 字/秒，显式 4 线程后约 15~21 字/秒，相差约 40 倍。

### 4. 配置

配置集中在 `app.py` 顶部的 `CFG` 字典，多数项可用同名环境变量覆盖。**真实凭据请通过环境变量注入，不要写进代码或提交到公开仓库。**&#8203;

| 配置项（`CFG` 键） | 说明 | 示例 |
| --- | --- | --- |
| `WECHAT_TOKEN` | 公众号「服务器配置」Token | `<your-token>` |
| `WECHAT_APPID` / `WECHAT_SECRET` | 公众号 AppID / AppSecret | `<your-appid>` |
| `WECHAT_AES_KEY` | 43 位 EncodingAESKey，大小写敏感 | `<your-aes-key>` |
| `REAL_AES_KEY` / `TEST_AES_KEY` | 多公众号共用一个回调时，按 `AES_KEYS` 中的原始 ID 分别指定密钥 | `<your-aes-key>` |
| `PUBLIC_BASE` | cpolar 分配的公网地址（不带结尾斜杠） | `https://<subdomain>.r6.cpolar.cn` |
| `DIFY_API_URL` / `DIFY_API_KEY` | Dify 工作流 API 地址与应用密钥 | `http://<内网IP>/v1` / `app-xxx` |
| `MODEL_CHOICE` | `cloud` 云端 / `local` 本地 Xinference | `cloud` |
| `FAST_WINDOW` / `CACHE_TTL` | 快通道等待秒数 / 缓存有效期秒数 | `4.3` / `86400` |
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_PASS` / `DB_NAME` | MySQL 连接信息 | `<your-db-host>` 等 |
| `PORT` / `DB_SAVE` | 监听端口 / 是否由接入层直接写库（默认 `0`） | `5000` / `0` |

`NO_PROXY` 无需手填：接入层会把 `DIFY_API_URL` 的主机名、`DB_HOST`、`127.0.0.1`、`localhost` 自动追加进去，避免系统 HTTP 代理劫持内网请求（曾导致偶发 403 与连接重置）。

### 5. 启动与自检

```bash
python app.py          # 或用 start_bot.bat（注意其默认启动的是 wechat_public_bot.py）
python check_env.py    # 全部显示「正常」即可演示
```

### 6. 内网穿透与公众号后台

免费版 cpolar **每次重启都会更换公网地址**，旧地址立即作废。地址变更后需同步三处：

1. 公众号后台「服务器配置」URL → `https://<新地址>/wechat`
2. 接入脚本中的 `PUBLIC_BASE`
3. `check_env.py` 中的 `PUBLIC_BASE_IN_CODE`

从 **worker 日志**（`cpolar_service.log.<日期>`，不是 `*.master.log.*`）里找 `Tunnel established at ...` 取当前地址。用 `curl https://<地址>/wechat` 快速判断：

| 返回 | 含义 |
| --- | --- |
| `403` / `fail` | 隧道通、后端在线（签名不对时的正常回包）✅ |
| `502` | 隧道通，但本机 5000 没有服务 → 启动接入层 |
| `404` | 该地址已失效 → 重新查日志并同步三处 |

## 关键实现

**微信 5 秒超时**：云端模型单轮问答 4.5~6.5 秒，超过微信被动回复的 5 秒硬限制。解法是三件套 —— Dify `response_mode=streaming` 边收边写，主线程轮询到 `FAST_WINDOW`（4.3s）即取已生成的部分回复（LLM 节点 `node_finished` 就置 ready，不等末尾落库节点）；命中答案缓存 0.01~0.03 秒直接返回；启动时对 7 条高频问题分批并发预热。因此不会出现「已收到，正在查询…」这类兜底话术。微信超时会重发同一条消息（MsgId 相同，最多 3 次），按 MsgId 去重 300 秒避免重复回复。

**安全模式加解密**：明文结构为 `16 字节随机数 + 4 字节大端长度 + XML + AppID`，`struct.pack/unpack(">I")` 必须双向一致；解密后校验尾部 AppID 是否等于自己的 AppID，可快速区分密钥配错与 Token 配错。

**Dify 1.8.0 SSE**：`node_*` 事件内容在 `data` 子对象里，`message` 事件却平铺在顶层且文本字段是 `answer`（不是 `text`），解析时需同时兼容。

**数据落库**：主路径是 chatflow 末尾的 MCP 工具写入；接入层另提供 `DB_SAVE=1` 直接写库的备用路径，默认关闭以避免双写重复。

**数据分析**：84252 条 → 去重、空值与异常过滤后 66862 条有效对话；用 pandas 做时间聚合、jieba 分词、SnowNLP 情感、gensim LDA 主题，产出小时密度、月分布、月度主题趋势、情感分布、词频等结果，导出 CSV / Excel 供可视化大屏使用，并用 matplotlib 生成图表。

## 说明

本项目为课程设计作业，侧重「私有化部署 + 低代码编排 + 微信端可达 + 数据闭环」的完整链路演示；生产使用还需补充鉴权、限流、日志脱敏、密钥托管与 HTTPS 证书等。部署时请使用环境变量注入凭据，不要在公开仓库提交真实 Token、AppSecret、EncodingAESKey、API Key 或数据库口令。
