# WMS Agent

FastAPI + SQLAlchemy + LangChain 1.x（底层 LangGraph）主管 / 四专家架构。独立实现，非课程源代码。

`pip install -r requirements.lock.txt` 安装锁定版本，从 `.env.example` 复制本地 `.env`，执行 `uvicorn app.main:app --port 8000 --workers 1`。本地与Docker镜像统一Python3.14；Docker镜像组合仍待实跑。

默认 `LLM_MODE=offline`：用确定性路由查询真实业务接口，明确标记离线联调，不声称有大模型推理，不解析自然语言建单。`live` 使用 `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` 调用 OpenAI 兼容模型，会产生供应商费用；本任务测试不发起付费调用。

所有请求转发用户 Bearer Token 到业务服务检查登录、退出和当前权限，还要求agent.use。会话按用户隔离，聊天消息与执行事件持久化。live模式使用LangGraph原生messages流传递主管文本，并过滤专家内部消息；离线模式明确标记为接口联调。一次会话只有一个在途请求，由数据库时间驱动的共享租约约束；60秒租约、10秒续租、owner校验防止旧进程释放新租约。SQLite和MySQL跨进程争用均有测试，尚未做多实例负载压测。

历史消息完整落库，调用模型时最多带最近20条且合计不超过24000字符，单次模型输出最多2048 token。字符预算不等于精确token计费。原生流已用本地脚本模型验证，真实供应商尚未验证。取消请求会记录interrupted，不把未完成回答保存成完整assistant消息。

默认本地 SQLite 便于启动，生产可设置 `AGENT_DATABASE_URL=mysql+pymysql://.../wms`，和 Java 服务共享 MySQL 实例；工具通过业务 API 访问数据，不绕过业务校验直接写表。此处是相对课程介绍的有意改造。

默认LLM_ROUTING=hybrid，完全匹配的简单只读问题直接查询业务接口，不调用模型；其他live请求走主管。usage事件保存模型/工具调用次数、耗时、供应商Token与可选价格估算；漏报用量显示未知。详情及离线/在线对比入口见evaluation/README.md。

create_draft工具现在只持久化待确认方案。用户在界面核对商品、数量、仓库和库位并点击确认后，确认接口才转发当前Token和Idempotency-Key给Java；重复确认得到同一草稿，库存仍需人工审核才生效。聊天请求可携带request_id，同一内容完成后重试直接重放，不重复调用模型；同一标识换内容返回409。

MySQL启动会串行执行建表和旧消息/事件TEXT到LONGTEXT的扩容升级，保留已有聊天。使用共享MySQL的多实例部署应先确认数据库权限和备份；本轮验证为隔离合成数据。

## Pre-release security verification

Known vulnerable dependency versions were updated after an OSV scan of the resolved Python, Maven and npm inventory. Recheck before deployment; a clean dependency scan is not a complete security assessment. Sensitive files are blocked by the local pre-commit hook and release packaging, and CI performs secret, regression and container checks. Container checks have to pass on the target runtime or CI before production deployment.
