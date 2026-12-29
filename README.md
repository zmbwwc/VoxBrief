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

```mermaid
flowchart LR
    C[客户端] -->|上传与查询| A[FastAPI]
    A -->|音频| F[(本地数据卷)]
    A -->|录音与任务| D[(MySQL 8.4)]
    W[后台协程 × 3] -->|领取任务和保存进度| D
    W -->|读取文件| F
    W --> T[模拟转写]
    T -->|转写文本| L[DeepSeek]
    L -->|校验结构化结果| W
```

文件分块写入暂存目录，再用随机文件名移入正式目录。录音和首个任务在同一个事务中创建。提交成功即可返回，客户端无需等待模型。

- **执行**　MySQL 同时保存业务数据和待处理队列，省去独立消息服务。单个 Uvicorn 进程默认启动 3 个 asyncio 协程，通过 `FOR UPDATE SKIP LOCKED` 领取到期任务，领取后立即提交。等待转写和模型响应期间不占用数据库连接。
- **状态**　正常路径为 `pending → transcribing → summarizing → done`。模拟转写耗时 5～15 秒，约 20% 概率失败，成功返回固定的中文会议文本。只有转写文本会发送给 DeepSeek。默认模型为 `deepseek-flash`，超时 45 秒。非 JSON、截断、空摘要或字段类型错误都会按失败处理。
- **失败与恢复**　转写和摘要共用 3 次自动重试机会。按 2、4、8 秒退避，期间回到 `pending`，用 `next_stage` 和 `next_run_at` 说明后续安排。耗尽后进入 `failed`。重启时保留排队及退避时间，把中断的执行重新入队，不消耗重试次数。已保存转写的任务直接从摘要继续，手动重试也复用已有转写。
- **删除**　先在事务内隐藏录音并删除任务，再移除文件和录音行。文件清理失败会返回 `503 CLEANUP_PENDING`，可再次删除，服务重启时也会续做。任务写回要匹配状态、执行轮次和本轮领取标识，旧响应无法覆盖新结果。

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
