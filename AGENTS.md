# kohaku-fleet Project Guidelines

## 项目入口与职责边界
- 项目名称：`kohaku-fleet`（面向 KohakuTerrarium 的 SSH/Colab 算力机池管理、加密凭证保险箱热注入与远端执行扩展包）。
- 核心入口：`kohaku.yaml`（KT 扩展清单）、`pyproject.toml`、`kohaku_fleet/`（后端系统凭据与网关密码加密存储、本机 `os.environ` 热注入、受管 `~/.ssh/config.d/kohaku-fleet.conf`、Paramiko 一键免密配机与 `nvidia-smi` 探卡、`kt-ssh` 无落盘环境变量管道包装器、Colab GPU 池管理、`fleet_ssh`/`fleet_colab` 工具与训练保护锁插件）、`ui/`（前端算力机池与凭证保险箱工作台、设置面板及 `v2-dock` 悬浮坞快切胶囊）。
- 团队协作分工：
  - 主控代理：架构设计、跨端契约协调、只读审查与真机集成验收。
  - 后端专员：唯一负责 `kohaku.yaml`、`pyproject.toml`、`README.md`、`kohaku_fleet/**` 及后端集成验证。
  - 前端专员：唯一负责 `ui/**` 及前端交互/语法检查。

## 执行与交付约定
- 代码注释仅使用 English；优先纯函数与清晰不可变结构化模型（KT 框架要求的 `UIOwnerMixin`、`BasePlugin`、FastAPI/Paramiko 连接器除外）；禁止普通业务函数默认参数值（KT 框架协议签名除外）与静默吞错。
- 严禁向任何前端响应、日志、命令行参数或大模型提示词回显任何 API Key 或 SSH 密码明文。
- 未经用户明确指令，不创建 Git 提交、不重写历史；保持工作区可审阅。

## 文档维护职责
- `AGENTS.md` 记录项目执行约定、写入边界与交付约束；`MEMORY.md`（已加入 `.gitignore`）记录已核实的项目架构事实、文件地图与避坑结论，两份文档不重复记载同一内容。
- 每轮涉及项目的任务收尾前核查是否产生影响后续理解的新事实或旧误区，仅在有实际变化时就地更新 `MEMORY.md`。

## 仓库内容边界

Git 仅保留最终项目本体所需的代码、资源、配置及正式文件；build 产物、开发需求、任务说明、设计草稿、验证测试、日志、报告、上下文记录、中间产物以及 Agent 或用户在开发过程中产生的其他工作痕迹，均应删除或加入 `.gitignore`，不要纳入版本控制。严禁过度保护、冗余测试、过度哈希校验等严重拖慢开发速度的行为。严禁在代码中使用硬编码路径；确需固定路径时，只允许使用项目目录内的相对路径。
