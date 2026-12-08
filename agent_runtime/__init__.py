# Author: xhangge
"""agent_runtime —— Agent 运行时（档位 / 混合路由 / 领域 agent / workflow /
plan-and-execute / reflection / 多 agent 编排 / Agent State / 执行轨迹）。

模块分工：
- context.py       运行上下文与共享数据结构（所有模块的公共契约）
- llm.py           统一的模型调用（并发闸门、JSON 解析、推理内容采集、轨迹）
- tiers.py         档位能力表
- agents.py        领域 agent 注册表（通用/coding/写作/学术/辅导/调研 + 评审/集成）
- router.py        混合路由（规则 → 向量 → LLM）
- state.py         Agent State（每步动态生成、脱敏）
- trace.py         执行轨迹 / 思维链持久化与工具调用记录
- runner.py        单 agent ReAct 执行（含 HITL 中断循环）
- planning.py      plan-and-execute（DAG 并发 + 动态 replan）
- reflection.py    评估器 + 经验教训
- orchestrator.py  多 agent 协作（线性 / 并行 / 动态派发）
- workflows.py     7 个静态 workflow
- reminders.py     复习提醒
- safety_bridge.py max 档并发安全接入（agent_safety）
- worker.py        QThread 入口：路由 → 分派 → 汇总
"""
