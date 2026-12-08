# Author: xhangge
"""agent_context —— Agent 上下文管理（五状态栏 + 五层压缩，解耦独立包）。

- status.py      五种状态栏技术（时间戳/工具计数/TODO/详细错误/系统状态）
- compaction.py  五层上下文压缩（预算控制/噪声删除/API层预留/归档摘要/全量压缩）
- builder.py     按设置里的开关组装成 LangChain middleware 列表，接入 Agent

设计原则：全部做成可独立开关；任一环节失败都降级（try/except），绝不把 Agent 跑崩。
"""
