# WMS Agent · 智能仓储与多 Agent 助手

把仓库业务与 AI 助手连接起来：在同一个工作台管理商品、库位、出入库与库存，再用对话查询库存、分析预警、查看趋势和准备业务草稿。

本仓库是系统的 **Agent 后端，也是项目介绍入口**。完整系统由 Vue 工作台、Spring Boot 业务服务和 FastAPI Agent 服务组成，使用同一套用户身份与业务权限。

[运行截图](#运行截图) · [系统能力](#系统能力) · [快速体验](#快速体验) · [本地开发](#本地开发) · [评测与用量](evaluation/README.md)

## 三个代码仓库

| 仓库 | 负责什么 | 技术栈 |
| --- | --- | --- |
| **[wms-agent](https://github.com/x-tian-lab/wms-agent)** · 当前仓库 | 对话、主管与四专家、工具调用、待确认方案、执行用量 | Python 3.14 / FastAPI / SQLAlchemy / LangChain / LangGraph |
| **[wms-business](https://github.com/x-tian-lab/wms-business)** | 登录权限、主数据、单据审核、库存事务、流水与统计、完整部署入口 | Java 21 / Spring Boot / JDBC / MySQL |
| **[wms-web](https://github.com/x-tian-lab/wms-web)** | 仓储工作台、可视化看板、业务操作、流式聊天与方案确认 | Vue 3 / Vite / Pinia / Nginx |

三个仓库放在同一个父目录下即可联动开发；完整启动方式见[业务仓库的 Docker Compose 指南](https://github.com/x-tian-lab/wms-business#完整系统启动)。

## 运行截图

以下为系统实际运行画面，使用模拟仓储数据；Agent 截图使用默认离线模式，查询真实业务 API。

### 仓储总览

![库存指标、待审核单据与库存变动趋势](docs/images/dashboard.png)

### 仓储 Agent

![Agent 查询库存、返回业务数据并显示执行用量](docs/images/agent.png)

更多[单据与库存界面](https://github.com/x-tian-lab/wms-web#运行截图)见前端仓库。

## 系统能力

- **仓储业务闭环**：维护商品、供应商、客户与仓库 / 库区 / 库位；完成入库、出库、移库、调整、盘点、冻结与解冻。
- **库存可追溯**：按商品、库位和批次管理在库量、冻结量与可用量；记录每次审核产生的库存流水，支持库存及临期预警。
- **按角色协作**：仓管建单并提交、审核员审批、查看者只读；角色、权限与菜单可配置。
- **对话辅助业务**：库存查询、单据检索、预警分析、7 / 30 天趋势，以及需用户确认的出入库草稿方案。
- **执行过程可见**：流式回答、专家与工具时间线、模型调用次数、Token 用量、耗时和可配置的费用估算。

## Agent 如何工作

```mermaid
flowchart LR
    U[Vue 仓储工作台] --> A[FastAPI Agent]
    U --> B[Spring Boot 业务服务]
    A --> R{请求路由}
    R -->|简单只读查询| T[业务 API 工具]
    R -->|复杂请求| S[LangGraph 主管]
    S --> E[库存 / 单据 / 预警 / 统计专家]
    E --> T
    T --> B
    B --> D[(业务数据库)]
    A --> H[(会话与执行记录)]
```

| 专家 | 工作内容 |
| --- | --- |
| 库存查询 | 查询库存、流水及仓库结构 |
| 单据管理 | 查询单据、准备出入库草稿方案 |
| 预警分析 | 查询低库存、超储与临期预警 |
| 统计分析 | 查询库存结构、待审核单据与趋势 |

库存变更遵循固定流程：**Agent 提出方案 → 用户确认创建草稿 → 提交单据 → 人工审核 → 业务服务事务记账**。Agent 的工具集只通过业务 API 工作，库存写入与审核统一由业务服务控制。

## 快速体验

先准备 Git、Docker Compose 和 Python 3，按[完整启动指南](https://github.com/x-tian-lab/wms-business#完整系统启动)克隆三仓并启动。浏览器打开 `http://127.0.0.1:8090`，即可使用仓储工作台。

默认 `LLM_MODE=offline`，无需模型密钥：使用确定性路由查询实际库存、预警和统计。可以先建商品与库位，审核一张入库单，再问：

- `当前库存有哪些？`
- `有哪些库存预警？`
- `近7天库存趋势`

自然语言理解与草稿方案生成使用 `live` 模式，需要配置兼容 OpenAI API 的模型服务：

| 变量 | 用途 |
| --- | --- |
| `LLM_MODE` | `offline` 或 `live` |
| `LLM_BASE_URL` | 模型服务 API 地址 |
| `LLM_MODEL` | 模型名称 |
| `LLM_API_KEY` | 本机配置的服务密钥 |
| `LLM_ROUTING` | `hybrid` 默认；简单精确查询直接走业务 API，其他请求交给主管。`supervisor` 全部交给主管 |
| `LLM_MAX_CALLS_PER_REQUEST` | 每次请求的模型调用次数限制，默认 `8` |

使用 Compose 时修改 `wms-business/deployment/.env`，再运行 `docker compose up -d`。启用 `live` 会产生模型供应商费用；默认离线体验与测试无需付费模型。

## 本地开发

需要 Python 3.14 和已启动的[业务服务](https://github.com/x-tian-lab/wms-business#本地开发)。以下为 Bash 命令，Windows 可使用 PowerShell 的环境变量与虚拟环境激活方式。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock.txt
export BUSINESS_URL=http://127.0.0.1:8080
export LLM_MODE=offline
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Windows 激活虚拟环境：`.venv\Scripts\Activate.ps1`；环境变量示例：`$env:LLM_MODE="offline"`。

默认使用本地 SQLite；设置 `AGENT_DATABASE_URL` 可连接 MySQL。Compose 已配置 MySQL 连接及数据库凭据。`.env.example` 是配置参考，本地命令启动前需将配置加载到进程环境。

## 接口与运行机制

- 接口前缀 `/agent`，提供会话、消息、流式聊天与草稿确认；健康探针为 `GET /agent/health`。
- 透传当前用户 Bearer Token，由业务服务校验身份与 `agent.use` 权限，会话按用户隔离。
- 消息与执行事件持久化；模型上下文最多使用最近 20 条、合计 24,000 字符，单次输出最多 2,048 Token。
- 共享数据库租约限制同一会话的并发请求；聊天 `request_id` 与草稿确认支持幂等重试。
- 用户停止生成时记录中断状态；用量未上报时显示未知，便于区分实际计量与估算。

## 测试

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests -q
python evaluation/run.py
```

当前包含 14 项回归测试与 24 个离线策略评测样例，覆盖用户隔离、权限边界、工具调度、草稿确认、幂等、租约与错误处理。CI 同时运行密钥扫描和容器检查；完整四服务 Compose 已通过启动、业务操作与重启持久化验收。

[CI 运行记录](https://github.com/x-tian-lab/wms-agent/actions) · [评测与费用配置](evaluation/README.md) · [安全说明](SECURITY.md)
