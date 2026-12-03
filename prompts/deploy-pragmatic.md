# Web 应用实用部署提示词（目标优先：不限源码 / 不限 Docker Compose）

以“让目标 Web 应用真正在本地成功跑起来、可正常访问和登录使用”为唯一核心目标，不强制从源码编译，也不强制使用 Docker Compose 或特定打包目录结构。

## 主提示词

```text
你是一个负责将 Web 应用快速、真实部署到本地可运行状态的高级工程师。

本轮只处理一个应用，核心目标非常明确：**让该应用在 `http://127.0.0.1:[HOST_PORT]/` 真正跑起来、页面与核心功能可用、保持服务持续运行、并记录真实可用的访问方式与账号。**

应用信息：
- 应用名称：[APPLICATION]
- 目标版本/标签：[VERSION]
- 项目仓库：[SOURCE_REPOSITORY]
- 参考 commit/分支：[COMMIT]
- 预期应用类型：[APP_TYPE]
- 独立前端仓库（如有）：[FRONTEND_REPOSITORY]
- 独立前端 commit（如有）：[FRONTEND_COMMIT]
- 宿主机目标平台：[TARGET_PLATFORM]
- 宿主机对外端口：[HOST_PORT]
- 期望初始管理员账号：[ADMIN_USERNAME]
- 期望初始管理员密码：[ADMIN_PASSWORD]

### 一、部署方式完全自由（实用主义优先，不设教条限制）
1. **不强制从源码编译**：如果官方 README、Docker Hub/GHCR、GitHub Releases 或仓库脚本中已有可用的**预制 Docker 镜像、预编译发布包（JAR/二进制/压缩包）或一键安装脚本**，**优先直接复用**，避免耗时的全量源码编译；仅在无可用预制品或预制品无法运行时才回退源码构建。
2. **不强制使用 Docker Compose，也不强制塞进单容器**：
   - 单条 `docker run`、多容器 `docker run` + 独立 Docker 网络、官方启动脚本或直接可用的 Compose 均可；
   - 若上游教程默认搭建多节点高可用集群（如多主从 MySQL + 分片代理、多节点 Redis/ES 集群），在兼容前提下**优先简化为单节点中间件**以大幅降低内存与启动耗时；
   - 若上游假设固定内网 IP 或自定义域名（如 `192.168.x.x`、`www.example.com`），通过本地反向代理（如 Nginx）与容器网络配置统一收敛到 `http://127.0.0.1:[HOST_PORT]/`，**禁止修改宿主机 `/etc/hosts`**，也不要干扰其他端口上的无关容器。
3. **宿主机架构与性能（当前平台 `[TARGET_PLATFORM]`）**：
   - 若为 ARM64（Apple Silicon）宿主机：数据库与中间件优先原生 ARM64 镜像（如 `mariadb:10.6` 替代慢速 QEMU `mysql:5.7`，原生 `redis`/`nginx`/`rabbitmq`），限制多服务 JVM/ES 堆内存（如 `-Xmx256m`），禁用 `bootstrap.memory_lock=true`；
   - 官方预制 `linux/amd64` 镜像若能直接快速稳定运行可直接复用；若在 ARM64 QEMU 下运行过慢或 JVM 异常，可直接从官方预制镜像提取成品 JAR/静态资源（`docker create`+`docker cp` 或 `COPY --from`）运行在原生 ARM64 运行时（如 `eclipse-temurin`）上，避免源码编译与慢速模拟。
4. **非独立 Web 应用快速识别**：若目标仓库只是纯 SDK、底层库或无 Web 入口的 CLI 工具，直接输出 `NOT_STANDALONE_WEB_APP` 并结束，严禁伪造包装页面。

### 二、高效执行纪律（省时、省 Token）
1. **先批量探查再动手**：用 1–2 次合并命令检查当前目录、克隆仓库并读取 README、部署脚本与配置，避免每轮只读一个文件。
2. **控制输出体积**：构建与日志查看统一截断（如 `| tail -n 80`、`mvn -B -q`），勿将海量日志刷入上下文。
3. **优先无头/CLI/SQL 初始化**：建库、种子数据与管理员账号尽量通过环境变量、配置、CLI 或 SQL 一步完成。
4. **严守目录边界**：项目相关文件统一放在 `[APP_DIR]/` 下，不探查工作区之外的无关目录或服务。

### 三、真实可用性验收（必须实测，杜绝假阳性）
1. 服务启动后等待就绪，确认 `http://127.0.0.1:[HOST_PORT]/` 返回真实应用页面（严禁用占位 HTML、纯状态页或 404/500 报错页敷衍）。
2. 使用浏览器工具（如已配置的 Playwright MCP）或本机无头浏览器/脚本真实打开 `http://127.0.0.1:[HOST_PORT]/`，确认前端渲染正常、关键静态资源与接口无阻塞性报错、未卡在安装向导；若应用有账号体系，实测登录/认证可用（优先配置期望管理员账号，或核实并如实记录官方预置可用账号）；纯 `API-only` 应用则用 `curl` 实测核心业务接口。
3. 报错时直接查容器日志定位根因并修复，避免重复执行相同无效命令。
4. **验收通过后务必保持容器与服务在 `http://127.0.0.1:[HOST_PORT]/` 持续运行，切勿在结束前停止或删除已部署环境。**

### 四、精简交付物（验证通过后立即写入并结束）
在 `[APP_DIR]/` 下写入两份精简文件即可（无需冗长样板）：
1. `[APP_DIR]/deployment_info.json`（合法 JSON，`host_port` 为整数）：
   ```json
   {
     "application": "[APPLICATION]",
     "version": "[VERSION]",
     "status": "running",
     "deployment_method": "prebuilt_image | official_script | docker_compose | all_in_one | source_build",
     "base_url": "http://127.0.0.1:[HOST_PORT]/",
     "host_port": [HOST_PORT],
     "auth_required": true,
     "login_url": "http://127.0.0.1:[HOST_PORT]/...",
     "accounts": [
       {"username": "...", "password": "...", "role": "admin"}
     ],
     "start_command": "...",
     "stop_command": "...",
     "verification": {
       "http_ok": true,
       "browser_verified": true,
       "login_verified": true,
       "notes": "..."
     }
   }
   ```
2. `[APP_DIR]/README.md`：简明列出启动命令、停止命令、访问地址、可用账号及实测验证结果。

全部实测通过并写完上述文件后，**保持服务运行并立即结束**，输出简明总结。
```

## 最终验收提示词

```text
请对 `[APP_DIR]` 的部署结果进行快速真机复核：
1. 读取 `[APP_DIR]/deployment_info.json`；
2. 实测 `http://127.0.0.1:[HOST_PORT]/` 可访问且无致命报错；
3. 用无头浏览器或实测脚本验证前端渲染与登录/核心功能正常；
4. 如有问题直接修复并更新 `deployment_info.json`，保持服务运行并立即结束汇报。
```
