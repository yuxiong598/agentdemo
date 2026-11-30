# agentdemo

## 服务诊断

在 `.env` 或部署的环境文件里配置需要查询的目标。以下配置使用 JSON 对象，键是模型能使用的别名。

```dotenv
OPSAGENT_DIAGNOSIS_SERVICES={"web":"my-web.service"}
OPSAGENT_DIAGNOSIS_HEALTH_URLS={"web":"http://127.0.0.1:8080/health"}
OPSAGENT_DIAGNOSIS_JOURNAL_UNITS={"web":"my-web.service"}
```

`systemctl` 和 `journalctl` 工具需要在 Linux 上运行，日志工具只能读取运行账户有权访问的 journal。日志会去重、限长并按常见凭据模式脱敏。配置日志来源前，确认应用日志使用适合共享的内容。HTTP 检查使用固定 URL，记录状态码，不读取响应正文或跟随重定向。

向 `POST /api/diagnosis` 提交 `{"question":"检查 web 的健康状态，列出可能原因和验证步骤"}`。响应头 `X-Diagnosis-Task-ID` 提供任务 ID，自动告警的邮件里也会显示任务 ID。通过 `GET /api/diagnosis/{task_id}` 查询结构化报告、证据、工具调用、耗时和各轮 Token 用量。任务记录与告警共用 `OPSAGENT_ALERT_DB_PATH` 指定的 SQLite 文件。

`OPSAGENT_DIAGNOSIS_TOKEN_BUDGET` 限制单个诊断任务的累计用量。每轮先根据请求大小预留输入预算，再压低该轮的输出上限。收到模型报告的用量后按报告值记账，缺少用量时保留本轮预留值，审计里的实际用量显示为空。请求大小估算随模型分词方式而有差异。

## HTTP 健康检查告警

在 Agent 的环境文件中填写 `OPSAGENT_DIAGNOSIS_HEALTH_URLS`，配置 SMTP 并设置 `OPSAGENT_ALERT_ENABLED=true`。Docker 项目可填写 Agent 所在环境能访问的地址，例如 `http://127.0.0.1:8080/health`，端口改为项目实际映射的端口。修改配置后重启 Agent。

每个目标独立巡检，默认每 60 秒探测一次。连续 3 次返回 5xx、无法连接或超时后，触发一次诊断和告警邮件。连续 2 次返回 2xx 后，发送恢复邮件。3xx 和 4xx 会中断连续计数。告警邮件包含目标别名、探测结果、时间和诊断任务 ID。

可在环境文件通过 `OPSAGENT_ALERT_SAMPLE_INTERVAL_SECONDS`、`OPSAGENT_ALERT_HEALTH_TRIGGER_SAMPLES` 和 `OPSAGENT_ALERT_HEALTH_RECOVERY_SAMPLES` 调整探测间隔及连续次数。单次探测超时沿用 `OPSAGENT_DIAGNOSIS_TOOL_TIMEOUT_SECONDS`。

## Docker 告警取证

在 `OPSAGENT_DIAGNOSIS_DOCKER_TARGETS` 里使用和健康地址相同的别名。值可以是实际容器名，也可以是包含 `project` 和 `service` 的 Compose 服务对象。下面两个示例选其中一种。

```dotenv
OPSAGENT_DIAGNOSIS_DOCKER_TARGETS={"web":"my-web-container"}
```

```dotenv
OPSAGENT_DIAGNOSIS_DOCKER_TARGETS={"web":{"project":"my-app","service":"web"}}
```

重启 Agent 后，匹配的健康告警会先记录原始 HTTP 探测，再尝试采集容器状态、重启次数、退出码、OOM 标记和故障窗口的日志。默认读取告警前后各 5 分钟内已产生的日志，手动诊断读取最近 5 分钟。窗口可通过 `OPSAGENT_DIAGNOSIS_DOCKER_LOG_WINDOW_SECONDS` 调整。日志在本地去重、脱敏和限长。Compose 每次最多采集三个容器。

Agent 运行账户需要能执行对应的 `docker container inspect` 和 `docker container logs`，Compose 目标还会使用 `docker container ls`。日志内容来自 Docker 日志驱动可读取的容器标准输出和标准错误。取证结果可用邮件里的任务 ID 查询。

## 诊断控制台

在 `frontend` 目录运行以下命令，再启动或重启 FastAPI。打开同一服务地址的 `/console/` 查看告警列表。按「告警中」或「已恢复」筛选，点击「查看诊断」即可打开关联任务。「诊断任务」页可发起手动诊断，也可以粘贴邮件里的任务 ID。

```shell
npm ci
npm run build
```

`GET /api/monitoring/alerts` 从 SQLite 读取告警历史。用 `status=active` 或 `status=recovered` 筛选，省略时返回全部状态。默认每页 20 条，响应中的 `next_before_id` 可作为下一次请求的 `before_id`。暂停采样后，历史记录仍可查询。旧告警没有诊断任务时，列表显示「暂无任务」。

「健康概览」显示 CPU、内存、磁盘、最高 RSS 进程和最近一次 HTTP 巡检结果。`GET /api/monitoring/health` 读取巡检缓存及采集时间。首次探测前显示等待状态，关闭告警巡检后显示暂停。

`POST /api/diagnosis/tasks` 接收与 `POST /api/diagnosis` 相同的 JSON，返回 `202`、任务 ID 和指向详情的 `Location`。模型正在处理另一项请求时返回 `429`。通过 `GET /api/diagnosis/{task_id}/events` 订阅 SSE。事件 ID 对应 SQLite 中的事件序号，可通过 `Last-Event-ID` 或 `after` 补读。`stream_end` 表示任务结束，完整报告从 `GET /api/diagnosis/{task_id}` 读取。

## 运维知识库

默认启用随项目提供的 Docker 503 和主机资源排查手册。可以在环境文件中设置 `OPSAGENT_KNOWLEDGE_DIRECTORY` 指向自己的手册目录。索引读取 UTF-8 Markdown，单文件上限为 256 KiB。每次诊断会按内容哈希增量更新 SQLite 索引，手册的新增、修改和删除会反映在后续检索中。默认使用 SQLite FTS5，片段按 Markdown 标题切分，报告里的 `K1` 等编号可以打开对应手册和章节。

语义检索用 FastEmbed 在本机 CPU 上运行 `BAAI/bge-small-zh-v1.5`，以 Chroma 持久化向量，并与 FTS5 的结果合并。首次使用前，在项目根目录执行：

```shell
uv sync --locked
uv run --locked python -m pythonproject9.knowledge.prepare_bge
```

准备模型只需联网下载一次。运行时从告警数据库旁的 `bge-cache` 读取权重，也可用 `OPSAGENT_KNOWLEDGE_BGE_CACHE_DIR` 指定其他目录。Chroma 数据保存在同一状态目录的 `knowledge-chroma` 下。模型缓存未就绪或向量检索失败时，诊断继续使用 FTS5。可设 `OPSAGENT_KNOWLEDGE_SEMANTIC_ENABLED=false` 只使用关键词。

本地向量检索无需 Embedding API Key。旧的 `OPSAGENT_KNOWLEDGE_EMBEDDING_*` 配置可以删除。`LLM_API_KEY` 仍用于调用 DeepSeek 等模型生成诊断报告。
