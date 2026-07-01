# Codex 额度协调器

这是一个内部任务协调程序，用来把 Codex 任务分发给已注册的执行端。它保存任务、执行端状态和运行输出，不共享 Codex 账号、不保存 Codex 凭据，也不接管 Codex 登录。

## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .[dev]
python scripts\init_db.py
```

`scripts\init_db.py` 会初始化 SQLite 数据库。数据库路径来自 `QC_DATABASE_PATH`，默认是 `quota_coordinator.sqlite3`。只有在不存在可用管理员时，脚本才会创建并打印新的管理员 token；如果管理员已存在，就不会再创建 token。请妥善保存管理员 token。

## 启动服务

```powershell
uvicorn quota_coordinator.server:create_default_app --factory --host 0.0.0.0 --port 8000
```

使用打印出来的 token 打开任务看板：

```text
http://127.0.0.1:8000/?token=qc_xxx
```

当前版本使用内部轻量鉴权：网页通过 URL 参数或表单字段传递 token。页面导航和表单会自动保留 `?token=...`。

## 启动执行端

先创建或准备一个角色为 `worker` 或 `both` 的执行端 token，然后运行：

```powershell
$env:SERVER_URL="http://127.0.0.1:8000"
$env:WORKER_TOKEN="qc_xxx"
$env:WORKER_NAME="my-laptop"
$env:CODEX_COMMAND_ARGV='["codex", "exec", "--", "{prompt}"]'
python -m quota_coordinator.worker_cli
```

执行端会领取任务提示词，并在本机执行配置好的命令。协调器不会保存 Codex 凭据。

## 网页界面

- `/` 显示任务看板。
- `/tasks/new` 新建任务。
- `/tasks/{task_id}` 显示任务状态、提示词、尝试次数、租约和执行输出。
- `/workers` 显示已注册执行端。

`requester`、`admin` 和 `both` 角色可以访问任务页面。管理员可以查看所有任务；普通使用端只能查看自己的任务。`worker`、`admin` 和 `both` 角色可以查看执行端状态。

## 执行范围

创建任务时，使用端可以选择允许谁来执行：

- `shared`：共享执行端，任意在线执行端都可以领取。
- `self_only`：仅使用自己的执行端，只有任务提交者账号名下的执行端可以领取。
- `assigned`：仅指定执行端用户，只有 `allowed_worker_user_ids` 中列出的用户可以领取。

网页表单中的“指定执行端用户 ID”支持逗号分隔，例如 `2, 5`。旧客户端如果不传执行范围，会默认创建 `shared` 任务。

## Token 用量

每次执行记录可以保存 `input_tokens`、`output_tokens`、`total_tokens` 和 `token_source`。

执行端会先尝试从命令输出中解析已上报的 token 用量，例如：

```text
input tokens: 123
output tokens: 456
total tokens: 579
```

如果没有上报值，执行端会用 `ceil(字符数 / 4)` 粗略估算提示词和输出文本的 token。网页会标记 token 来源为“已上报”或“估算”，避免把估算值误认为精确账单。

## 重试行为

只有 `failed` 和 `cancelled` 状态的任务可以重试，并且必须满足 `attempts < max_attempts`。重试会把任务重新放回待领取队列，清空已分配执行端和租约，并保留已有尝试次数。下一次执行端领取任务时，会正常增加尝试次数。

## 测试

```powershell
python -m pytest -v
```
