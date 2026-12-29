# VoxBrief

上传一段录音，立即获得任务 ID，再按需查询转写和结构化摘要。服务使用 Python 3.12、FastAPI 和 MySQL 8.4。转写按题目要求模拟，摘要调用真实的 DeepSeek API。

## 启动与试用

准备 Docker 和 Docker Compose v2，在仓库根目录将 `.env.example` 复制为 `.env`，填入自己的 `DEEPSEEK_API_KEY`。首次运行需要联网拉取镜像和安装依赖。启动命令如下。

```sh
docker compose up --build -d --wait
```

Compose 等待 MySQL 就绪，执行 Alembic 迁移，随后启动应用。用 `docker compose ps -a` 检查状态，`migrate` 退出码为 0 表示迁移成功。打开 [Swagger UI](http://127.0.0.1:8000/docs) 或导入 [Postman Collection](postman/VoxBrief.postman_collection.json)。

1. 在 Postman 的 **01 上传录音** 中，为 Body 里的 `file` 选择本地文件。支持 wav、mp3、m4a、aac，扩展名忽略大小写，文件上限为 50 MiB（52,428,800 字节）。
2. 发送上传请求，集合会保存 `recording_id` 和 `task_id`。每隔 1～2 秒发送 **02 查询任务进度**，直到 `done` 或 `failed`。
3. 用 **04 查看转写与摘要** 读取 `transcript` 和 `result`。若任务失败，先查看 `task_error`，处理原因后发送 **05 重试失败任务**，再用 02 跟踪新任务。
4. **06 删除当前录音** 会清理文件及所有关联任务。需要保留结果时，请逐个发送请求，避免直接运行整个集合。

通过 `docker compose logs -f app` 查看任务日志，可按任务 ID 搜索。停止服务用 `docker compose down`，默认保留数据库及音频卷。端口冲突时在 `.env` 设置 `APP_PORT`，同步修改 Postman 的 `base_url`。更换密钥或调整配置后重新执行启动命令。

## 接口约定

| 方法与路径 | 行为 |
| --- | --- |
| `POST /v1/recordings` | 用 `multipart/form-data` 提交一个 `file`。新建返回 202 和 `recording_id`、`task_id`、`status: pending`，`Location` 指向任务 |
| `GET /v1/tasks/{task_id}` | 查询指定任务的阶段、执行轮次、自动重试次数、下次执行时间与错误 |
| `GET /v1/recordings?page=1&page_size=20` | 按创建时间和录音 ID 倒序分页，每页 1～100 条，包含各录音的 `latest_task` |
| `GET /v1/recordings/{id}` | 查询最新任务，转写成功即可查看原文。完成后 `result` 含 `summary`、`key_points` 和 `todos` |
| `POST /v1/tasks/{task_id}/retry` | 仅最新失败任务可创建后继，返回 202。对同一来源重复请求返回 200 和第一次生成的后继，原任务保留 |
| `DELETE /v1/recordings/{id}` | 支持处理中删除。清理完成返回空的 204，再次删除返回 404 |

上传时可选请求头 `Idempotency-Key`，使用 1～128 个不含空格的可见 ASCII 字符。相同键和相同文件内容返回 200、原录音及首个任务。同键换内容返回 409。未传键时每次都创建新录音。键在整个实例内共享，录音彻底删除后释放。

HTTP 错误统一返回 `code`、`message`、`field` 和 `request_id`，最后一项与响应头 `X-Request-ID` 相同。参数不合法返回 400，资源不存在返回 404，状态冲突返回 409，文件过大返回 413。成功查到失败任务仍返回 200，此时查看 `task_error`。时间均为 UTC。

## 处理流程与取舍

下图展示一条录音从上传到生成摘要的正常流程。FastAPI 在录音和首个任务提交后返回 `202`，后台 Worker 独立执行转写和摘要。客户端可随时轮询进度，图中以摘要阶段的一次查询为例。

```mermaid
sequenceDiagram
    participant C as 客户端
    participant A as FastAPI
    participant D as MySQL
    participant W as 后台 Worker
    participant L as DeepSeek

    C->>A: 上传录音
    A->>A: 校验并保存文件
    A->>D: 创建录音和首个任务（pending）
    D-->>A: 事务提交成功
    A-->>C: 202 返回录音 ID 和任务 ID

    W->>D: 领取到期任务并更新为 transcribing
    D-->>W: 返回任务
    W->>W: 模拟语音转写
    W->>D: 保存转写文本并更新为 summarizing
    W->>L: 请求生成摘要

    opt 客户端查询任务进度
        C->>A: 按任务 ID 查询进度
        A->>D: 查询任务状态
        D-->>A: summarizing
        A-->>C: 正在生成摘要
    end

    L-->>W: 返回结构化结果
    W->>W: 校验摘要格式
    W->>D: 保存结果并更新为 done

    C->>A: 按录音 ID 查询详情
    A->>D: 查询最新任务的结果
    D-->>A: 返回转写与摘要
    A-->>C: 返回最终结果
```

- **文件存储**　录音保存在本地数据卷，简化单机部署。文件先分块写入暂存目录，校验大小后再以随机文件名移入正式目录，避免同名文件冲突和未写完的文件被读取。
- **异步调度**　MySQL 任务表兼作持久化队列，省去独立消息服务。单个 Uvicorn 进程默认启动 3 个 asyncio 协程，通过 `FOR UPDATE SKIP LOCKED` 领取到期任务。领取事务提交后再执行耗时操作，等待转写和模型响应期间不占用数据库连接。
- **转写与摘要**　模拟转写耗时 5～15 秒，约有 20% 的概率失败，成功时返回固定的中文会议文本。应用只将转写文本发给 DeepSeek，默认模型为 `deepseek-flash`，单次请求超时为 45 秒。响应截断、JSON 解析失败或未通过 Pydantic 结构校验，均按摘要失败处理。
- **失败重试与恢复**　转写和摘要共用 3 次自动重试机会，依次退避 2、4、8 秒。退避期间任务回到 `pending`，可通过 `next_stage` 和 `next_run_at` 查看下次执行安排。最后一次重试仍失败才进入 `failed`。服务重启会保留原有排队和退避时间，将中断的任务重新入队，不消耗重试次数。自动重试、手动重试和重启恢复都会复用已保存的转写文本。
- **数据一致性**　录音和首个任务在同一事务中创建。删除时先在事务内隐藏录音并删除关联任务，再移除文件和录音记录。清理失败返回 `503 CLEANUP_PENDING`，可再次请求删除，服务重启时也会继续清理。任务写回时校验状态、执行轮次和领取标识，防止过期结果覆盖新结果。

## 表结构

[数据库迁移](migrations/versions/32a5e68074c0_recordings_and_tasks.py) 定义两张业务表。接口使用 UUID 字符串，库内按 16 字节保存。

| 表 | 主要字段和约束 |
| --- | --- |
| `recordings` | `id` 为主键，保存原文件名、唯一存储名、字节数、创建和删除时间。可选的 `idempotency_key` 唯一，配合内容 SHA-256 判断重发 |
| `tasks` | `recording_id` 外键指向录音。保存状态、调度时间、重试次数、执行轮次、错误、转写和 JSON 摘要。按状态及到期时间建立调度索引 |

每条录音可有多次手动尝试。`(recording_id, task_no)` 唯一，序号最大的是最新任务。`source_task_id` 唯一，避免对同一来源创建多个后继。生成列 `active_slot` 仅在任务未结束时取 1，其余为 NULL，配合录音 ID 的联合唯一约束，确保每条录音最多有一个活动任务。

## 测试

本机安装 Python 3.12 和 uv 后执行以下命令。测试使用模拟模型响应，不调用付费 API。

```sh
uv sync --frozen
uv run --frozen ruff check .
uv run --frozen pytest -q
```

默认只执行无需数据库的测试。完整测试需要一个独立的空 MySQL 8.4 测试库，库名以 `_test` 结尾。按 `.env.example` 中的格式在 `.env` 里配置 `TEST_DATABASE_URL`，再执行 `uv run --frozen --env-file .env pytest -q`。测试会执行迁移并清理测试记录，覆盖上传边界、六个接口、并发领取、失败退避、重启恢复和删除竞争。

## 已知限制与未完成项

- 面向本地单实例使用，默认只监听宿主机的 `127.0.0.1`。未做鉴权、公网部署和 SSE 流式输出。启动恢复假设旧进程已经退出，请保持单进程运行。
- 文件仅校验扩展名与实际大小，未接入真实语音识别。文件系统和数据库无法原子提交，极端情况下进程在文件落盘后、事务提交前中断，可能留下未关联文件。
- 外部模型请求发出后，删除或重启无法保证撤销调用。若模型已经计费、结果尚未写入，恢复后可能再次调用并计费。
- 当前 Worker 采用固定间隔轮询，空闲时仍会定期查询数据库。考虑到项目规模较小，优先保持调度逻辑简单。后续可通过 `asyncio.Event` 在新任务提交后主动唤醒 Worker，并保留低频轮询处理到期重试任务，减少空闲查询。
