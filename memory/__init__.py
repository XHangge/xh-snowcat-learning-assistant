# Author: xhangge
"""memory —— 雪花喵的记忆系统（短期 / 上下文预算 / 长期 / 知识图谱 / 实体 / 整理 / 门控）。

模块分工：
- common.py         公共小工具：时间、JSON 稳健解析、模型调用、相似度、轮次切分、常量
- store.py          memory.db（短期记忆版本、归档摘要、三元组、会话元数据、整理状态）
- budget.py         上下文 token 估算与校准
- short_term.py     短期记忆（当前目标 / 已确认事实 / 待确认事实）
- extractor.py      长期记忆抽取 + mem0 式 ADD/UPDATE/DELETE/NONE 比对
- long_term.py      长期记忆向量库（每会话一个 chroma 集合 + 全局经验教训集合）
- graph.py          知识图谱三元组（冲突失效 + networkx 多跳扩展）
- entity.py         跨会话实体记忆（Fernet 加密、钥匙串密钥、确认/冲突机制）
- consolidation.py  轻量整理 / 深度整理
- gate.py           检索门控（规则优先，拿不准再问模型）
- service.py        对外门面 XhanggeMemoryService + 进程单例

界面与 Agent 运行时只需要：
    from memory import xhangge_get_memory_service
"""


def xhangge_get_memory_service():
    """获取进程内唯一的记忆服务（延迟导入，避免拖慢启动）。"""
    from memory.service import xhangge_get_memory_service as _get

    return _get()
