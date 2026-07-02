# Codex 额度协调器

这是一个几个人内部使用的 Codex 任务协调程序。它把任务放到中心队列，再由各台电脑上的执行端领取并调用本机 Codex 执行。它不共享 Codex 账号、不保存 Codex 凭据，也不接管 Codex 登录；每台执行端电脑仍然使用自己本机已经登录好的 Codex。

## 适用场景

- A 今天 Codex 额度没用完，可以开一个执行端，把空闲额度贡献出来。
- B 需要执行任务但自己账号额度不够，可以在网页里提交任务，选择是否允许共享执行端处理。
- 多台电脑可以随时启动或停止执行端；执行端停止后不会再领取新任务。
- 使用端可以选择 `共享执行端`、`仅使用自己的执行端`、`仅指定执行端用户`。

## 安装

在服务端电脑进入项目目录后运行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .[dev]
python scripts\init_db.py
```

`scripts\init_db.py` 会初始化 SQLite 数据库，并在第一次运行时打印管理员 token。请保存这个 token，后续打开管理页面会用到。

## 快速启动

启动服务：

```powershell
uvicorn quota_coordinator.server:create_default_app --factory --host 0.0.0.0 --port 8000
```

本机打开：

```text
http://127.0.0.1:8000/?token=管理员token
```

如果给局域网其他电脑使用，把 `127.0.0.1` 换成服务端电脑的局域网 IP，例如：

```text
http://192.168.1.20:8000/?token=使用端token
```

## 创建用户

创建一个既能提交任务又能执行任务的用户：

```powershell
python scripts\create_user.py --name lei --role both
```

只创建使用端用户：

```powershell
python scripts\create_user.py --name user-a --role requester
```

只创建执行端用户：

```powershell
python scripts\create_user.py --name worker-a --role worker
```

角色说明：

- `admin`：管理员，可以查看所有任务。
- `requester`：使用端，只能提交和查看自己的任务。
- `worker`：执行端，只能注册 worker、领取任务和上报结果。
- `both`：同时拥有使用端和执行端能力，适合个人测试或一人多用。

token 只会在创建时显示一次，数据库里只保存哈希。忘记 token 时，建议重新创建一个用户。

## 使用端提交任务

1. 打开任务看板：

```text
http://服务端IP:8000/?token=使用端token
```

2. 点击“新建任务”。
3. 填写任务标题和提示词。
4. 选择执行范围：
   - `共享执行端`：任何在线执行端都可以领取。
   - `仅使用自己的执行端`：只有提交者自己账号名下的执行端可以领取。
   - `仅指定执行端用户`：只有填写的执行端用户 ID 可以领取。
5. 创建任务后，在详情页查看状态、输出和 token 用量。

## 执行端启动

在贡献额度的电脑上，先确认这台电脑已经登录并能正常运行 Codex CLI。然后设置环境变量并启动执行端：

```powershell
$env:SERVER_URL="http://服务端IP:8000"
$env:WORKER_TOKEN="执行端token"
$env:WORKER_NAME="my-laptop"
$env:CODEX_COMMAND_ARGV='["codex", "exec", "--", "{prompt}"]'
python -m quota_coordinator.worker_cli
```

常用环境变量：

- `SERVER_URL`：服务端地址。
- `WORKER_TOKEN`：执行端用户 token。
- `WORKER_NAME`：这台执行端电脑显示的名称。
- `CODEX_COMMAND_ARGV`：执行任务时调用的命令，推荐使用 JSON 数组形式。
- `TASK_TIMEOUT_SECONDS`：单个任务最长执行时间，默认 3600 秒。
- `POLL_INTERVAL_SECONDS`：没有任务时的轮询间隔，默认 5 秒。
- `MAX_OUTPUT_BYTES`：单次输出保存上限，默认 20000 字节。

执行端窗口保持运行时会自动领取任务。关闭窗口或停止进程后，这台电脑就不会继续领取新任务。

## 推荐的内部使用流程

1. 一台电脑作为服务端，启动 FastAPI 服务。
2. 为每个人创建一个 `both` 用户，或者分别创建 `requester` / `worker` 用户。
3. 需要贡献额度的人，在自己的电脑上启动执行端。
4. 需要使用额度的人，在网页里提交任务。
5. 对敏感任务选择“仅使用自己的执行端”或“仅指定执行端用户”。
6. 对普通任务选择“共享执行端”，让空闲额度自动接单。

## Token 用量显示

执行记录会保存：

- `input_tokens`
- `output_tokens`
- `total_tokens`
- `token_source`

执行端会先尝试从命令输出中解析 token 用量，例如：

```text
input tokens: 123
output tokens: 456
total tokens: 579
```

如果命令没有上报 token，用量会按 `ceil(字符数 / 4)` 估算。网页会标记来源为“已上报”或“估算”。

## 安全注意事项

- 不要把 token 发给不信任的人。
- 不要把服务端直接暴露到公网；建议只在内网或 VPN 中使用。
- 执行端会在本机执行收到的提示词任务，只给可信成员开放。
- 任务提示词和输出会保存在服务端 SQLite 数据库里，敏感内容请选择合适的执行范围。
- 当前版本是内部协作用的轻量工具，不是多租户商业系统。

## 常用命令

运行测试：

```powershell
python -m pytest -v
```

查看当前 Git 状态：

```powershell
git status
```

启动服务后，本机访问：

```text
http://127.0.0.1:8000/?token=你的token
```
