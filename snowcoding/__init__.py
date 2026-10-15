# Author: xhangge
"""snowcoding —— 实践式代码教学模式（独立、分层、解耦的功能包）。

目录分层：
- state.py    教学状态机（阶段、课程状态数据结构）
- prompts.py  教学教练 + coding agent 的系统提示词
- skills/     多技术栈脚手架知识，按需加载（模仿 Claude 的渐进式披露）
- tools/      agent 可调用的全部工具（统一存放）
- agents/     回合制教学 agent（统一存放）

对外只暴露 agents 里的 worker 和 state 里的查询函数，GUI/服务层通过这里接入。
"""
