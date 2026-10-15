---
name: agent-dev
description: AI Agent 开发教学脚手架（LangChain/LangGraph、工具调用、ReAct、RAG、HITL），可运行最小 agent
---

# Agent 开发脚手架

## 适用
大模型应用与 Agent 开发：Prompt 工程、LangChain ChatModel 调用、工具（@tool）定义与绑定、函数/工具调用循环、ReAct 思路、LangGraph 状态图、记忆/检查点、人机确认（HITL）、RAG（切块/向量化/检索）、流式输出。

## 项目骨架
```
chapterXX/
├── requirements.txt   # langchain / langgraph / langchain-ollama 等（按本项目已装版本）
└── agent_demo.py      # 可运行最小 agent，含自测/演示
```
- 本项目已内置可用环境（Ollama + 这些库），教学可直接复用本机 Ollama：`base_url=http://localhost:11434`。
- 可运行性检查：`python3 agent_demo.py`；无网络/模型时用 FakeListLLM/桩模型让工具调用循环仍可跑通并断言。

## 注释与教学规范
- 讲清"工具调用循环"：模型产出 tool_call → 执行工具 → 结果回灌 → 再推理，直到给最终答案。
- 练习：给 agent 骨架，挖空"定义一个 @tool"、"把工具绑定到模型"、"实现一轮工具调用解析"；用桩模型做确定性自测（不依赖真实大模型随机性）。

## 练习设计建议
- 工具章：挖空实现计算器/查天气（桩）工具并让 agent 正确调用。
- RAG 章：挖空切块 + 余弦相似检索（可用 numpy 手写，不依赖向量库）。
- HITL 章：挖空在高危工具前插入确认钩子。

## 常见坑
- 工具描述写不清导致模型不调或乱调；参数 schema 不匹配。
- 真实模型输出不稳定——教学里优先用桩模型保证练习可复现。
- 并发/事件循环复用导致 "event loop is closed"（每次新建循环）。
