# Aidrobe Durable Agent OS v2.1 本地环境

iOS Simulator 的 API 地址为 `http://127.0.0.1:18081`。开发鉴权使用专属随机 UUID 作为 `X-User-Id`。首次访问受保护接口会创建该账号。事件订阅使用 `Accept: text/event-stream`。

**交付状态（2026-12-06，上海时间）**　隔离库已迁移至 `0068_durable_tool_calls`。API 和 Durable worker 正在使用获授权的 Qwen 与 QWeather 配置。真实联调已验证中文 Ask、深圳天气回答和 SSE 事件。空衣橱穿搭请求仍有一例结构化输出解析失败，详见下方 Run 记录。

## 项目与地址

Compose 项目名为 `aidrobe-durable-v21`，网络为 `aidrobe-durable-v21_default`。每个容器名都是 `aidrobe-durable-v21-` 加下表服务名。命令从 Durable 后端工作树根目录运行。启动、迁移和联调仅限此隔离项目及数据库 `aidrobe_durable_v21`，严禁连接主项目数据库或生产环境。

| 服务 | 主机入口或用途 |
| --- | --- |
| `api` | http://127.0.0.1:18081 |
| `nginx` | http://127.0.0.1:18082 |
| `postgres` | `127.0.0.1:15432`，库 `aidrobe_durable_v21`，开发角色 `durable_dev` |
| `redis` | `redis://127.0.0.1:16379/0`，ARQ 使用 DB 1 |
| `minio` | RustFS S3 地址 http://127.0.0.1:19001；控制台 http://127.0.0.1:19002 |
| `temporal` | gRPC `127.0.0.1:17233`，namespace `default` |
| `durable-worker`、`durable-fanout` | Temporal 工作流与事件分发 |
| `worker`、`scheduler` | ARQ 后台任务与调度 |
| `minio-init`、`migrate` | 一次性 bucket 初始化与手动正向迁移 |

四个持久卷均使用 `aidrobe-durable-v21_` 前缀，后缀分别为 `postgres-data`、`redis-data`、`minio-data`、`durable-temporal-dev`。对象存储 bucket 为 `aidrobe-durable-v21`。隔离覆盖文件设置本地数据库、Redis 和对象存储，并移除继承的应用 `env_file`。`--env-file /dev/null` 关闭 Compose 对默认项目环境文件的读取。

## 当前 provider 配置与运行命令

本工作树的本地覆盖文件 `docker-compose.durable-providers.yml` 通过服务级 `env_file` 引用 `/private/tmp/aidrobe-durable-v21-provider.env`（权限 `0600`）。该文件仅含获准提取的 `QWEN_API_KEY` 和 `QWEATHER_API_KEY`，密钥值在提取记录中均已遮蔽。主项目的 `DATABASE_URL`、JWT 和存储凭据均未复制。此覆盖文件仅向隔离项目的 `api` 和 `durable-worker` 注入两个 provider 密钥。

本次只读核对了两个运行容器的 Docker 配置。二者均报告下表中的设置。两个 API key 和 `QWEATHER_BASE_URL` 均已设置，检查仅返回配置标志；普通 ARQ `worker` 没有这三个变量。

| 设置 | API 与 Durable worker 的运行值 |
| --- | --- |
| `LLM_PROVIDER` / `QWEN_LLM_MODEL` | `qwen` / `qwen3.8-flash` |
| `WEATHER_PROVIDER` / `QWEATHER_BASE_URL` | `qweather` / 已配置专属 HTTPS 端点 |
| `ENABLE_ASK_AIDROBE`、`ENABLE_ASK_TOOLS`、`ENABLE_ASK_STRUCTURED_OUTPUT`、`ENABLE_ASK_CONVERSATIONS`、`ENABLE_DESIGNER_SESSIONS` | 全部为 `true` |
| `ENABLE_COST_GUARD` / `LLM_DAILY_TOKEN_LIMIT` / `LLM_ASK_TIMEOUT_SECONDS` | `true` / `50000` / `30` |

重建 `api` 或 `durable-worker` 时，必须在 `docker-compose.durable-isolated.yml` 后加载 `docker-compose.durable-providers.yml`。**禁止仅用基础 Compose 文件重建**，否则会丢失隔离或 provider 配置。从本工作树根目录重建两个服务的完整命令如下。

```sh
docker compose --env-file /dev/null -p aidrobe-durable-v21 \
  -f docker-compose.yml -f docker-compose.durable.yml \
  -f docker-compose.durable-isolated.yml -f docker-compose.durable-providers.yml \
  up -d --no-deps --no-build --force-recreate api durable-worker
```

## 真实 provider 联调记录

以下结果来自运行中隔离环境的实测。一次性测试用户为 `d3a7b8c1-4e92-4f6b-8d31-7a2c9e5f1048`，Thread 为 `qwen-smoke-20261206-001`。

| Run | 实测结果 |
| --- | --- |
| `qwen-smoke-run-20261206-001` | **失败边界。** 空衣橱下请求穿搭时，结构化输出解析失败，系统抑制了回答。此场景仍待解决。 |
| `qwen-smoke-run-20261206-002` | Run 完成，`outcome_code=committed`。从 Ask 历史读取到了连贯的 Qwen 中文回答。 |
| `qwen-smoke-run-20261206-003` | Run 完成，Ask 返回 QWeather 的深圳天气预报，并根据预报给出中文建议。 |

从 API 容器直接调用 `QWeatherProvider` 也成功返回了深圳天气数据。

`GET /healthz` 和 `GET /readyz` 均返回 200。`GET /platform/v1/products/aidrobe/capabilities` 和 `GET /platform/v1/tools` 也均返回 200，已开放 `aidrobe.ask` 能力与 `ui.focus_garment_slot` 工具。Durable API 共 13 个操作，其中 12 个属于平台接口（`/platform/v1`），1 个属于 AG-UI（`/agui/v1`）。

`GET /platform/v1/threads/qwen-smoke-20261206-001/events?after_seq=0` 的 SSE 订阅收到了序号 1–11 的 Durable envelope，其中包括 `STATE_SNAPSHOT`、`TEXT_MESSAGE_START`、`TEXT_MESSAGE_CONTENT`、`TEXT_MESSAGE_END` 和 `RUN_FINISHED`。客户端为结束长连接设置了 6 秒 curl 超时，已在关闭前收到上述事件。

## 首次启动与迁移前核验

```sh
dc() {
  docker compose --env-file /dev/null -p aidrobe-durable-v21 \
    -f docker-compose.yml -f docker-compose.durable.yml \
    -f docker-compose.durable-isolated.yml -f docker-compose.durable-providers.yml "$@"
}
dc build migrate
dc up -d --no-build postgres redis minio temporal
dc ps -a
dc run --rm --no-deps -T migrate alembic heads
```

检查 Postgres 的 Compose 标签、唯一网络及数据卷。下面的只读探针在迁移服务内部读取 Alembic 使用的应用配置，先核对主机名与 DNS，再连接并比对数据库返回的服务器地址。空库通过系统目录确认版本表是否存在。本项目的 Alembic 在线环境会预建版本表，因此首次核验使用只读 SQL。

```sh
docker inspect --format '{{.Id}} {{.Name}} {{index .Config.Labels "com.docker.compose.project"}} {{json .NetworkSettings.Networks}} {{range .Mounts}}{{.Name}} {{.Destination}}{{end}}' aidrobe-durable-v21-postgres
db_ip=$(docker inspect --format '{{(index .NetworkSettings.Networks "aidrobe-durable-v21_default").IPAddress}}' aidrobe-durable-v21-postgres)
dc run --rm --no-deps -T migrate python - "$db_ip" <<'PY'
import socket
import sys

import psycopg2
from sqlalchemy.engine import make_url
from app.config.settings import get_settings

url = make_url(get_settings().DATABASE_URL)
host = "aidrobe-durable-v21-postgres"
assert (url.host, url.port, url.database, url.username) == (
    host, 5432, "aidrobe_durable_v21", "durable_dev"
)
expected_ip = sys.argv[1]
assert socket.gethostbyname_ex(host)[2] == [expected_ip]
with psycopg2.connect(host=host, port=url.port, dbname=url.database,
                      user=url.username, password=url.password, connect_timeout=5,
                      options="-c default_transaction_read_only=on") as db:
    with db.cursor() as cur:
        cur.execute("""SELECT current_database(), current_user, host(inet_server_addr()),
                              inet_server_port(), current_setting('cluster_name'),
                              current_setting('transaction_read_only'), system_identifier,
                              to_regclass('public.alembic_version')::text
                       FROM pg_control_system()""")
        row = cur.fetchone()
        print("database, role, address, port, cluster, read_only, system_id, version_table:", row)
        assert row[:6] == (url.database, url.username, expected_ip, 5432, "aidrobe-durable-v21", "on")
        if row[7] is not None:
            cur.execute("SELECT version_num FROM public.alembic_version")
            print("current revision:", cur.fetchall())
        else:
            print("current revision: base (no version table)")
PY
```

确认以上结果属于本项目后执行正向迁移，再启动依赖数据库的服务。

```sh
dc up --no-deps --no-build --exit-code-from migrate migrate
dc up -d --no-build
dc ps -a
```

## 首次建库与基础环境验证记录

**工作树与镜像。** 分支 `feat/durable-agent-os-v2.1`，基线提交 `14b4d1276af6`。工作树包括未提交的 Durable 代码。构建时 PyPI 下载超时，改用临时 wheel 目录预取运行依赖，按 `uv.lock` 验证全部 83 个 SHA-256，镜像内完成 `uv sync --offline --frozen --no-dev`。运行标签为 `aidrobe-durable-v21-app:local`，镜像 ID 为 `sha256:175995dfadb823f85a2bb4d4fc3f75bd713e8c1db7006abd3a00250e833eb4e1`。工作树、迁移容器和 API 中的 `app/`、`alembic/`、`contracts/`、`alembic.ini` 共 1010 个文件，按相对路径与内容 SHA-256 汇总的指纹均为 `ac5964fc5ccba6517f70aa262976e0a0833df40bcf2fd2cae6f6ddf3b490b442`。该镜像的 `/version` 返回 `git_sha=unknown`。

**迁移前。** Docker context 为本机 `orbstack`。`dc ps -a` 显示 postgres、redis、minio、temporal 均为 healthy。Postgres 容器 ID 为 `388e9b729079e224544670412ad2d0b023e4a7ff5eaef11229cf0c869c48c38c`。Docker inspect 显示它只连接 `aidrobe-durable-v21_default`，地址 `192.168.97.5`，挂载新建的 `aidrobe-durable-v21_postgres-data` 至 `/var/lib/postgresql/data`。迁移服务中实际生效的数据库主机名 `aidrobe-durable-v21-postgres` 解析到同一地址。只读 SQL 返回如下。

| SQL 读数 | 迁移前 | 迁移后（从 API 容器） |
| --- | --- | --- |
| 数据库 / 角色 | `aidrobe_durable_v21 / durable_dev` | 相同 |
| 服务器地址 | `192.168.97.5:5432` | 相同 |
| 集群名 / system identifier | `aidrobe-durable-v21 / 7715772662089474085` | 相同 |
| `transaction_read_only` | `on` | `on` |
| 当前 revision | base，无版本表 | `0068_durable_tool_calls`，唯一一行 |

**正向迁移。** `alembic heads` 返回唯一 head `0068_durable_tool_calls`。`alembic upgrade head` 在新空库执行一次，先建立 0061 及之前的前置结构，再依次记录以下七个 revision，进程退出码为 0。

```text
0062_durable_ledger
0063_durable_runtime
0064_durable_frontend
0065_observed_product_jobs
0066_durable_domain_sync
0067_durable_plan_receipts
0068_durable_tool_calls
```

**服务状态。** 最终 Compose 快照中有 10 个常驻容器在运行，api、worker、postgres、redis、minio、temporal 均为 healthy。minio-init 与 migrate 均 Exited (0)。原项目五个容器在首尾两次只读 Docker 清单中的 ID 一致且均为 healthy，包括 Postgres `70b1e51cdcdd` 和 API `de8404358d3f`。本次数据库核验与业务请求仅针对新项目。

以下表格记录启用真实 provider 之前的基础环境冒烟结果。当前 Ask、tools 和 capabilities 结果见上方真实 provider 联调记录。

| API 请求 | HTTP | 基础环境观测结果 |
| --- | ---: | --- |
| `GET /healthz` | 200 | API 与 nginx 回环入口均返回 `ok` |
| `GET /readyz` | 200 | `ready`，database 与 redis 均为 `ok` |
| `GET /version` | 200 | `alembic_revision=0068_durable_tool_calls` |
| `GET /openapi.json` | 200 | 主 API 文档中的 Durable operation 数为 0 |
| `GET /contracts/durable-profile/api.openapi.yaml` | 200 | 独立契约与运行镜像 router 均为 **13** 个 operation，其中 `/platform/v1` 12 个、`/agui/v1` 1 个 |
| `GET /platform/v1/products/aidrobe/capabilities` | 200 | `durable/1`，能力为 `observe.import`、`observe.tryon` |
| `GET /platform/v1/tools` | 200 | `{"tools":[]}` |
| `POST /platform/v1/threads` | 201 | 创建临时 Thread，初始序号 0 |
| `GET /platform/v1/threads/{id}`、`GET …/snapshot` | 200 | generation 一致，初始 snapshot 的 `through_seq_id="0"` |
| `GET …/events?after_seq=0` | 200 | `text/event-stream`，profile 为 `durable/1`，generation 一致，读到 `RUN_STARTED` |
| `POST …/runs`（Ask） | 503 | 当时配置为 `LLM_PROVIDER=none`，返回 `adapter_disabled` |
| `POST …/runs`（observe.import） | 202 | 上传有效 PNG 后创建观察 Run，`GET /platform/v1/runs/{id}` 返回 200 和 `completed` |
| `POST …/replay` | 200 | 成功 Run 的序号 5–8 依次为 `RUN_STARTED`、两条 `ACTIVITY_SNAPSHOT`、`RUN_FINISHED` |

**测试数据。** 临时账号为 `c199f607-50f1-49fe-b62e-cce6c6b2c936`，Thread 为 `disposable-local-smoke-c199f607`，generation 为 `3e501491-75d3-46a1-acff-c6e535420b14`。第一次导入使用不属于该账号的回环 URL，API 返回 422。改用该账号的预签名上传后，第一份测试图未通过图片校验，观察 Run 以 `RUN_ERROR` 结束。换用有效 PNG 后，预签名、S3 上传、创建导入分别返回 200、204、202；导入 ID 为 `adba80a7-cd2c-4771-be4c-e30c63663814`，成功 Run 为 `observe-import-c199f607-valid`。观察流程使用本地 fake vision，没有生成模型答复。

**清理。** 该账号调用 `DELETE /v1/profile/data` 返回 200（`cleared_rows=2`），再次读取 Thread 返回 404。`DELETE /v1/me` 返回 200，停用后访问 tools 返回 401。API 报告计划硬删除时间为 `2027-01-04T16:23:57.433003Z`，保留项目默认的 30 天宽限期。
