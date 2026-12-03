# webcrafter-lite

零第三方依赖的极简 Codex CLI Web 应用一键部署工具，完全基于 Python 3.9+ 标准库实现（无需 `pip`、`.venv`、`pyproject.toml` 或 `uv`）。只需传入目标 GitHub 仓库地址，即可自动完成源码拉取、容器构建/编排、服务启动与连通性验证，并输出结构化访问信息与运行记录。

---

## 如何安装（Installation）

### 1. 环境前提

使用前请确认本地环境满足以下条件：

- **Python 3.9+**：仅依赖 Python 标准库，无需安装任何第三方包或创建虚拟环境。
- **Codex CLI**：已安装 `codex` 命令并位于 `PATH` 中（也可通过 `--codex-bin` 或环境变量 `CODEX_BIN` 指定路径）。
- **Docker 运行时**：已安装并启动 Docker 守护进程（支持 Docker Desktop、Colima、OrbStack 或 Linux Docker Engine）。
- **模型鉴权**：推荐配置环境变量 `DASHSCOPE_API_KEY`（检测到该变量时将自动启用 DashScope Responses API 与默认模型 `deepseek-v4.1-flash`）；若使用其他模型服务，可在 `~/.codex/config.toml` 或 `OPENAI_API_KEY` 中配置自定义 Codex Provider。

### 2. 安装步骤

克隆专用分支 `webcrafter-lite`，赋予脚本可执行权限，并创建全局命令软链：

```bash
git clone -b webcrafter-lite --single-branch https://github.com/nnin-nnin/WebAppEnv_tmp.git webcrafter-lite
cd webcrafter-lite && chmod +x webcrafter-lite codex_environment_runner.py
mkdir -p ~/.local/bin && ln -sf "$(pwd)/webcrafter-lite" ~/.local/bin/webcrafter-lite
```

确保 `~/.local/bin` 已加入你的 `PATH`（若尚未配置，可将下面一行写入 `~/.zshrc` 或 `~/.bashrc` 并重新加载终端）：

```bash
export PATH="$HOME/.local/bin:$PATH"
```

若使用 DashScope，请配置 API Key：

```bash
export DASHSCOPE_API_KEY="your-dashscope-api-key"
```

### 3. 验证安装

运行内置环境预检，确认 `codex` CLI、鉴权/Provider、Docker 守护进程与提示词模板均已就绪：

```bash
webcrafter-lite --check
```

如需针对特定 Provider 进行预检：

```bash
webcrafter-lite --check --model-provider dashscope
webcrafter-lite --check -c 'model_provider="custom"'
```

如需运行内置标准库单元测试（位于仓库目录内执行）：

```bash
python3 test_codex_environment_runner.py -v
```

### 4. 仓库文件说明

- `webcrafter-lite`：可执行入口脚本（软链至 `~/.local/bin/webcrafter-lite` 后可在任意目录直接调用）。
- `codex_environment_runner.py`：核心调度与日志/摘要处理脚本（100% Python 3.9+ 标准库）。
- `test_codex_environment_runner.py`：基于标准库 `unittest` 的离线测试套件。
- `prompts/deploy-pragmatic.md`：默认 `pragmatic` 模式提示词，聚焦真机可访问、可登录并稳定运行。
- `prompts/application-environment-all-in-one.md`：`all-in-one` 模式提示词，用于构建单容器镜像环境。
- `prompts/application-environment-compose.md`：`compose` 模式提示词，用于构建原生 Docker Compose 多容器环境。

---

## 安装后如何使用（Usage）

### 1. 一行命令部署

安装完成后，在任意目录下传入目标 GitHub 仓库地址即可启动一键部署：

```bash
webcrafter-lite https://github.com/ZongXR/SuperMarket
```

也可以直接传入带分支或 Commit 的 URL，工具会自动推断 `--version` 与 `--commit`（同样支持 `/commit/<sha>` 与 GitLab `/-/tree/<ref>`）：

```bash
webcrafter-lite https://github.com/ZongXR/SuperMarket/tree/ef4f8ef
```

### 2. 随时查看已有部署摘要

读取已生成部署目录中的 `deployment_info.json`，并自动关联最近的运行记录以展示耗时与 Token 统计：

```bash
webcrafter-lite --show supermarket_ef4f8ef
```

如需机器可读的 JSON 输出（方便脚本二次消费）：

```bash
webcrafter-lite --show supermarket_ef4f8ef --json
```

`--show` 既可以传入部署目录名（如 `supermarket_ef4f8ef`），也可以传入目录路径或具体的 `deployment_info.json` 文件路径。

### 3. 常用可选参数

根据需要覆盖默认端口、模型、Provider、部署模式或输出路径：

- **指定端口（`-p` / `--port` / `--host-port`）**：固定宿主机映射端口，跳过自动端口分配。
- **指定模型（`--model`）**：覆盖默认模型名称。
- **指定 Provider 或 Codex 配置（`--model-provider` / `-c`）**：`--model-provider dashscope` 启用 DashScope 预设；使用自定义 Provider 时可通过 `-c 'model_provider="custom"'`（可重复传入多次）透传给 Codex CLI。
- **切换部署模式（`--mode`）**：可选 `pragmatic`（默认）、`all-in-one`、`compose`。
- **自定义输出根目录（`--workdir`）**：覆盖应用部署目录的父路径（默认为工具所在仓库目录）。
- **离线校验（`--validate-only`）**：仅校验参数与渲染提示词并打印最终 Codex 命令，不实际启动 Codex（支持与 `--json` 联用）。

常用组合示例：

```bash
# 指定端口与模型
webcrafter-lite https://github.com/ZongXR/SuperMarket -p 19420 --model deepseek-v4.1-flash

# 切换为 compose 模式并使用自定义 Provider
webcrafter-lite https://github.com/ZongXR/SuperMarket --mode compose -c 'model_provider="custom"'

# 指定输出目录并输出机器可读 JSON 结果
webcrafter-lite https://github.com/ZongXR/SuperMarket --workdir ./deployments --json

# 仅做离线校验（不启动 Codex）
webcrafter-lite https://github.com/ZongXR/SuperMarket --validate-only
webcrafter-lite https://github.com/ZongXR/SuperMarket --validate-only --json
```

原有的完整显式参数调用方式完全向后兼容：

```bash
CODEX_ADMIN_PASSWORD='AdminPass123!' python3 codex_environment_runner.py \
  --application SuperMarket \
  --version ef4f8ef \
  --source-repository https://github.com/ZongXR/SuperMarket \
  --commit ef4f8ef \
  --host-port 19400 \
  --sandbox danger-full-access \
  --approval never \
  --model-provider dashscope
```

### 4. 停止与重启已部署容器

每次部署完成后，摘要卡片和 `deployment_info.json` 都会给出该应用专属的 `Start Command` 与 `Stop Command`。你也可以随时执行 `webcrafter-lite --show <app_dir>` 重新查看。

对于基于 Docker Compose 部署的应用，常见运维命令如下：

```bash
# 停止服务（保留容器与数据卷）
cd <output-dir> && docker compose stop

# 启动或重启服务
cd <output-dir> && docker compose up -d

# 彻底停止并移除容器（如需同时清理数据卷可追加 -v）
cd <output-dir> && docker compose down
```

---

## 输入与输出说明（Inputs & Outputs）

### 输入（Inputs）

#### 必填输入

仅需提供一个位置参数 `<github_url>`（目标源码仓库 URL），支持仓库主页地址以及携带 `/tree/<ref>`、`/commit/<sha>` 或 `/-/tree/<ref>` 的引用地址。

#### 自动补全的默认值

未显式传参时，`webcrafter-lite` 会按以下规则自动填充所有常规参数：

- **应用名（`--application`）**：从仓库 URL 末段自动推断，自动去除末尾 `/` 与 `.git` 后缀。
- **版本与提交（`--version` / `--commit`）**：若 URL 包含 `/tree/<ref>` 或 `/commit/<sha>`，两者自动设为 `<ref>`；否则默认 `version=default`、`commit=HEAD`。
- **宿主机端口（`-p` / `--port` / `--host-port`）**：自动扫描 `127.0.0.1` 的 `19400..19999` 端口区间，跳过已占用端口并分配首个空闲 TCP 端口。
- **部署模式（`--mode`）**：默认 `pragmatic`（加载 `prompts/deploy-pragmatic.md`）。
- **Provider 与模型（`--model-provider` / `--model`）**：检测到环境变量 `DASHSCOPE_API_KEY` 且未显式指定其他 Provider 或 `-c model_provider=...` 时，自动启用 `dashscope` 预设并默认使用 `deepseek-v4.1-flash`。
- **管理员账号与密码（`--admin-username` / `--admin-password`）**：默认用户名为 `admin`；密码按优先级依次读取 `--admin-password`、环境变量 `CODEX_ADMIN_PASSWORD`，若均未设置则默认使用 `AdminPass123!`。
- **沙箱与审批策略（`--sandbox` / `--approval`）**：默认 `danger-full-access` 与 `never`，适合无人值守一键部署。
- **默认输出与记录目录（`--workdir` / `--app-dir` / `--record-dir`）**：无论从哪个工作目录执行 `webcrafter-lite`，应用默认输出至 `<repo-dir>/<app>_<version>`，运行记录默认写入 `<repo-dir>/runs/`，均可通过对应参数覆盖。

#### 环境变量

- `DASHSCOPE_API_KEY`：配置后自动启用 DashScope Responses API 预设并用于鉴权。
- `CODEX_ADMIN_PASSWORD`：指定初始管理员密码，推荐通过环境变量传入以避免密码出现在 Shell 历史记录中。
- 其他可选环境变量：`CODEX_MODEL_PROVIDER`（默认 Provider）、`CODEX_MODEL`（默认模型）、`CODEX_BIN`（自定义 `codex` 可执行文件路径）、`CODEX_SANDBOX`（默认沙箱策略）、`CODEX_APPROVAL`（默认审批策略）、`OPENAI_API_KEY`（OpenAI Provider 鉴权）、`CODEX_HOME`（自定义 Codex 配置目录，默认 `~/.codex`）。

### 输出（Outputs）

#### 1. 终端输出

- **实时进度（`stderr`）**：运行期间的阶段状态与进度日志输出到 `stderr`，不干扰 `stdout` 的结构化结果或管道重定向。
- **部署摘要卡片（`stdout`）**：部署结束（或执行 `--show`）后，在 `stdout` 输出包含访问地址、登录地址、账号密码、启停命令、输出目录、耗时及 Token 统计的汇总卡片。

部署摘要卡片示例：

```text
==================== Deployment Summary ====================
Application:       SuperMarket (ef4f8ef)
Status:            running
Deployment Method: prebuilt_image
URL:               http://127.0.0.1:19400/
Login URL:         http://127.0.0.1:19400/login.html
Accounts:
  - [admin] username=admin  password=AdminPass123!
Start Command:     cd /path/to/webcrafter-lite/supermarket_ef4f8ef && docker compose up -d
Stop Command:      cd /path/to/webcrafter-lite/supermarket_ef4f8ef && docker compose stop
Verification:      http_ok=true, browser_verified=true, login_verified=true
Output Directory:  /path/to/webcrafter-lite/supermarket_ef4f8ef
Duration:          1218.6s (20m 19s)
Tokens:            billing=372,654 | total=18,100,782 (in=18,018,927, cached=17,728,128, out=81,855, reasoning=30,940)
Run Record:        /path/to/webcrafter-lite/runs/20261203-103332-267898.json
Events Log:        /path/to/webcrafter-lite/runs/20261203-103332-267898.events.log
============================================================
```

- **JSON 输出模式（`--json`）**：在部署命令、`--show` 或 `--validate-only` 后追加 `--json`，`stdout` 将仅打印单个合法 JSON 对象（整合 `record`、`record_file`、`output_dir`、`deployment_info_path`、`deployment_info`、`billing_tokens` 字段），便于自动化流程直接解析。

#### 2. 应用部署目录 `<app>_<version>/`

默认生成在 `<workdir>/<app>_<version>/` 下，主要包含：

- **`deployment_info.json`**：结构化部署元数据，记录服务状态、访问 URL、登录入口、测试/管理员账号、启停命令与验证结果，供摘要展示和 `--show` 查询使用。
- **`README.md`**：针对该应用自动生成的部署说明与使用指引。
- **容器与运行时产物**：包括 `docker-compose.yml`、`Dockerfile`、`runtime/` 配置文件以及拉取的应用源码和构建产物。

`deployment_info.json` 示例：

```json
{
  "application": "SuperMarket",
  "version": "ef4f8ef",
  "status": "running",
  "deployment_method": "prebuilt_image",
  "base_url": "http://127.0.0.1:19400/",
  "host_port": 19400,
  "auth_required": true,
  "login_url": "http://127.0.0.1:19400/login.html",
  "accounts": [
    {
      "username": "admin",
      "password": "AdminPass123!",
      "role": "admin"
    }
  ],
  "start_command": "cd /path/to/webcrafter-lite/supermarket_ef4f8ef && docker compose up -d",
  "stop_command": "cd /path/to/webcrafter-lite/supermarket_ef4f8ef && docker compose stop",
  "verification": {
    "http_ok": true,
    "browser_verified": true,
    "login_verified": true,
    "notes": "Verified homepage, product pages, cart, order flow, and admin login with HTTP 200."
  }
}
```

#### 3. 运行记录目录 `runs/`

每次执行部署都会在 `runs/`（可通过 `--record-dir` 覆盖）下生成三份以时间戳 `<run-id>` 命名的审计记录：

- **`<run-id>.json`**：完整运行元数据，记录执行状态、起止时间与耗时、脱敏后的入参（不包含密码明文）、Codex 命令快照、事件计数、Token 用量（含 `billing_tokens`）及关联产物路径。
- **`<run-id>.events.log`**：Codex CLI 输出的原始 JSONL 事件流日志（已脱敏）。
- **`<run-id>.last-message.md`**：Codex 最终生成的文本总结（已脱敏）。

**敏感信息自动脱敏**：无论使用默认管理员密码还是自定义密码，以及检测到敏感令牌/凭据时，工具都会在 `stderr` 实时输出、`<run-id>.json`、`<run-id>.events.log`、`<run-id>.last-message.md` 与错误信息中自动替换为 `[REDACTED]`，防止敏感凭据写入运行日志。
