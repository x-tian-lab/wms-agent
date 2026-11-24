# Agent评测与费用记录

`python evaluation/run.py` 执行24题离线策略/固定数据评测，检查查询路由、工具、7/30天参数、待审核筛选、越权请求和缺字段提示。业务接口被替换成固定数据；这不是在线模型正确率。结果默认写入evaluation/result.json。

在线只读对比入口：在本机配置LLM_API_KEY、BUSINESS_URL、EVAL_AUTHORIZATION后，执行 `python evaluation/live.py --allow-paid --profile both --max-cases 3`。明确开关防止误发付费调用；本轮没有模型密钥，未运行。它比较supervisor与hybrid的工具契约、耗时、模型调用次数和供应商报告的Token；自然语言答案仍需人工复核。评测包装器禁止业务写请求；建单方案也缺少已鉴权会话上下文，不会写业务库。

默认hybrid只对少量完全匹配的库存/预警/看板查询绕过模型；复杂问题走主管。可设置LLM_ROUTING=supervisor进行同题比较。设置LLM_MAX_CALLS_PER_REQUEST限制模型调用次数，默认8；另有上下文和单次输出预算，不承诺绝对费用上限。

每次聊天的usage事件保存路由、模型/工具调用数、耗时、供应商Token元数据和可选费用估算。供应商未报告或只报告部分调用时，Token和费用为未知，不能填0。没有模型调用时才明确记录0。

估价需用户提供LLM_INPUT_PRICE_PER_MILLION、LLM_OUTPUT_PRICE_PER_MILLION、LLM_PRICE_CURRENCY。价格是配置快照，不内置供应商价格，不推断缓存折扣或账单税费。最终以供应商账单为准。用量采集参考[LangChain官方接口](https://reference.langchain.com/python/langchain-core/callbacks/usage)。
