# Author: xhangge
"""QThread 入口：路由 → 分派（react / workflow / plan_execute / multi_agent）→ 汇总。

XhanggeAgentRuntimeWorker 继承现有 XhanggeAgentWorker，复用它的 Qt 信号、停止机制
与人工确认（HITL）等待装置，只把"跑一次 agent"换成 agent_runtime 的完整流程。

约定：规划 / workflow / 多 agent 这几个分支的函数只返回最终文本、不自己 emit，
由这里统一经 chunk_received 发出；react 分支 stream=True 已经流出，不重复发。
"""

import asyncio
import importlib
import inspect
import time
import uuid

from PySide6.QtCore import Signal

from agent_runtime.context import XhanggeRoutePlan, XhanggeRunContext
from agent_runtime.state import XhanggeAgentStateTracker
from agent_runtime.tiers import xhangge_normalize_tier
from agent_runtime.trace import XhanggeTraceRecorder, XhanggeTraceStore
from services.xhangge_agent_service import XhanggeAgentWorker


async def _xhangge_maybe_await(value):
    """同事模块的函数可能是同步也可能是异步：统一拿到结果。"""
    if inspect.isawaitable(value):
        return await value
    return value


def _xhangge_import(module_name):
    """导入可选模块；失败返回 (None, 错误说明)。"""
    try:
        return importlib.import_module(module_name), ""
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


class XhanggeAgentRuntimeWorker(XhanggeAgentWorker):
    """在后台线程里跑一次 agent_runtime 任务。"""

    trace_event = Signal(dict)     # 每条轨迹事件（界面轨迹面板实时刷新）
    plan_updated = Signal(dict)    # 计划 / DAG 状态变化
    run_info = Signal(dict)        # 路由结果：模式、agent、理由
    course_updated = Signal()      # snowcoding 大纲 / 章节变化

    def __init__(self, db, session_id, api_messages, settings, *, domain="general",
                 tier="low", collab_mode="auto", project_dir=None, course=None,
                 memory_context=None, skill_context=None, skill_dir=None,
                 trace_store=None, embedder=None, parent=None):
        super().__init__(db, session_id, api_messages, settings, parent)
        self.domain = "coding" if domain == "coding" else "general"
        self.tier = xhangge_normalize_tier(tier)
        self.collab_mode = collab_mode or "auto"
        self.project_dir = project_dir
        self.course = course
        self.memory_context = memory_context
        # 挂着的 skill：说明文字进系统提示词，目录对读文件工具只读开放
        self.skill_context = skill_context
        self.skill_dir = skill_dir
        self.trace_store = trace_store
        self.embedder = embedder
        self.run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        self.ctx = None
        self._confirm_lock = None

    # ---------------- snowcoding 进度回写 ----------------
    def _save_outline(self, title, chapters):
        self.db.xhangge_save_course_outline(self.session_id, title, chapters)
        self.course_updated.emit()

    def _set_chapter(self, index):
        ok = self.db.xhangge_set_course_chapter(self.session_id, index)
        if ok:
            self.course_updated.emit()
        return ok

    # ---------------- 注入给上下文的回调 ----------------
    def _llm_factory(self, temperature=0, streaming=False):
        from services import xhangge_llm_router

        return xhangge_llm_router.xhangge_get_llm(
            self.db, streaming=streaming, fresh=True, temperature=temperature)

    def _work_dir(self):
        if self.domain == "coding":
            return (self.project_dir or "").strip() or None
        return (self.settings.get("agent_work_dir", "") or "").strip() or None

    def _tools_factory(self, domain, tool_names=None):
        """按领域造工具，再按名字筛（None=全部，[]=不要工具）。"""
        read_dirs = [self.skill_dir] if self.skill_dir else None
        if domain == "coding":
            from snowcoding.tools.builder import xhangge_build_coding_tools

            tools = xhangge_build_coding_tools(
                self.settings, self.project_dir, self._xhangge_report_step,
                self._save_outline, self._set_chapter, extra_read_dirs=read_dirs)
        else:
            from services.xhangge_agent_service import xhangge_build_tools

            tools = xhangge_build_tools(
                self.db, self.session_id, self.settings, self._xhangge_report_step,
                extra_read_dirs=read_dirs)
        if tool_names is None:
            return tools
        wanted = set(tool_names)
        return [t for t in tools if t.name in wanted]

    def _hitl_names(self):
        if self.domain == "coding":
            from snowcoding.tools.builder import XHANGGE_SNOWCODING_HITL_TOOLS

            return set(XHANGGE_SNOWCODING_HITL_TOOLS)
        from config import xhangge_settings as xhangge_config

        return set(xhangge_config.XHANGGE_HITL_TOOLS)

    def _blocking_confirm(self, label, target, preview):
        """在线程池里阻塞等待界面确认（复用父类的 _hitl_event 装置）。"""
        if self._stop_requested:
            return False
        self._hitl_event.clear()
        self._hitl_answer = None
        self.hitl_requested.emit(label, label, target, preview)
        self._hitl_event.wait()
        if self._stop_requested:
            return False
        approve, _message = self._hitl_answer or (False, "")
        return bool(approve)

    async def _confirm(self, label, target, preview=""):
        """串行化的异步确认：同一时刻只弹一个窗；等待放在线程池里，不卡住其他并行步骤。"""
        if self._confirm_lock is None:
            self._confirm_lock = asyncio.Lock()
        async with self._confirm_lock:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self._blocking_confirm, label, target, preview)

    # ---------------- 构造上下文 ----------------
    def _build_ctx(self):
        goal = self.api_messages[-1].get("content", "") if self.api_messages else ""
        history = [dict(m) for m in self.api_messages[:-1]] if self.api_messages else []
        local_model = True
        try:
            local_model = self.db.xhangge_get_active_model_config() is None
        except Exception:
            pass
        from config import xhangge_settings as xhangge_config

        store = self.trace_store
        if store is None:
            try:
                store = self.trace_store = XhanggeTraceStore()
            except Exception:
                store = None   # 轨迹库打不开也照常跑，只是不落库
        ctx = XhanggeRunContext(
            db=self.db,
            session_id=self.session_id,
            settings=self.settings,
            goal=goal,
            run_id=self.run_id,
            domain=self.domain,
            tier=self.tier,
            collab_mode=self.collab_mode,
            history=history,
            work_dir=self._work_dir(),
            course=self.course,
            memory_context=self.memory_context,
            skill_context=self.skill_context,
        )
        ctx.emit_text = self.chunk_received.emit
        ctx.report_step = self._xhangge_report_step
        ctx.emit_plan = self.plan_updated.emit
        ctx.emit_run_info = self.run_info.emit
        ctx.confirm = self._confirm
        ctx.is_cancelled = lambda: bool(self._stop_requested)
        ctx.llm_factory = self._llm_factory
        ctx.tools_factory = self._tools_factory
        ctx.hitl_tool_names = self._hitl_names()
        ctx.llm_semaphore = asyncio.Semaphore(
            1 if local_model else max(1, int(xhangge_config.XHANGGE_PARALLEL_LIMIT)))
        ctx.trace = XhanggeTraceRecorder(store, self.run_id, on_event=self.trace_event.emit)
        ctx.state = XhanggeAgentStateTracker(goal, self.tier, self.domain, ctx.work_dir)
        if self.embedder is not None:
            ctx.extra["embedder"] = self.embedder
        return ctx, store

    async def _call_optional(self, ctx, module_name, func_name, *args, **kwargs):
        """调同事模块里的函数；模块/函数不存在时抛 ImportError（由调用方决定怎么降级）。"""
        module, err = _xhangge_import(module_name)
        if module is None:
            raise ImportError(f"{module_name} 不可用：{err}")
        func = getattr(module, func_name, None)
        if func is None:
            raise ImportError(f"{module_name}.{func_name} 不存在")
        return await _xhangge_maybe_await(func(*args, **kwargs))

    async def _record_failure(self, ctx, scene, error):
        """记失败教训（所有档位）；reflection 模块不可用就算了。"""
        try:
            await self._call_optional(ctx, "agent_runtime.reflection",
                                      "xhangge_record_failure_lesson", ctx, scene, str(error))
        except Exception:
            pass

    async def _dispatch(self, ctx, route):
        """按路由分派；返回 (最终文本, 是否已经流出过)。"""
        from agent_runtime.runner import xhangge_run_agent

        primary = route.agents[0] if route.agents else (
            "coding" if self.domain == "coding" else "general")
        try:
            if route.multi_agent:
                text = await self._call_optional(
                    ctx, "agent_runtime.orchestrator", "xhangge_run_multi_agent", ctx, route)
                return str(text or ""), False
            if route.execution == "workflow" and route.workflow:
                text = await self._call_optional(
                    ctx, "agent_runtime.workflows", "xhangge_run_workflow", ctx, route.workflow)
                return str(text or ""), False
            if route.execution in ("plan_execute", "hybrid"):
                text = await self._call_optional(
                    ctx, "agent_runtime.planning", "xhangge_plan_and_execute", ctx,
                    reflection=route.reflection, agents=route.agents)
                return str(text or ""), False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if ctx.is_cancelled():
                return "", False
            kind = "导入失败" if isinstance(e, ImportError) else "运行出错"
            ctx.event("error", where=f"dispatch:{route.execution}",
                      message=f"{kind}，降级为 react 单 agent 喵：{type(e).__name__}: {e}")
            if not isinstance(e, ImportError):
                await self._record_failure(ctx, f"dispatch:{route.execution}", e)
            try:
                self._xhangge_report_step("fallback", f"{route.execution} 模式{kind}，改用单 agent 喵")
            except Exception:
                pass
            ctx.state.set_mode("react", False, "linear")
        text = await xhangge_run_agent(ctx, primary, ctx.goal, stream=True)
        return text, True

    # ---------------- 线程主体（覆盖父类） ----------------
    async def _xhangge_run_agent(self):
        ctx, store = self._build_ctx()
        self.ctx = ctx
        route = None
        answer = ""
        status = "error"
        if store is not None:
            try:
                store.start_run(self.run_id, self.session_id, ctx.goal, self.domain, self.tier)
            except Exception:
                pass
        ctx.event("run_start", goal=ctx.goal, domain=self.domain, tier=self.tier,
                  collab_mode=self.collab_mode)
        try:
            # 1. 经验教训（reflection 模块可选）
            try:
                lessons = await self._call_optional(
                    ctx, "agent_runtime.reflection", "xhangge_lessons_context", ctx, ctx.goal)
                if lessons:
                    ctx.extra["lessons"] = str(lessons)
            except Exception:
                pass

            # 2. 路由（自身已做全面降级；这里再兜一层）
            #    挂着 skill 时不走路由：skill 自己规定了做事步骤（比如"先跑 3 条，等用户确认"），
            #    交给单 agent 照着说明一步步做，别让规划器或预设流程把步骤拆乱
            if self.skill_context:
                route = XhanggeRoutePlan(
                    execution="react", agents=["coding" if self.domain == "coding" else "general"],
                    tier=self.tier, reason="挂着 skill，单 agent 按 skill 说明执行喵", source="skill")
                ctx.event("route", layer="final", **route.to_dict())
            else:
                try:
                    from agent_runtime.router import xhangge_route

                    route = await xhangge_route(ctx, embedder=self.embedder)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    ctx.event("error", where="router", message=f"路由失败，走 react 喵：{e}")
                    route = XhanggeRoutePlan(
                        execution="react",
                        agents=["coding" if self.domain == "coding" else "general"],
                        tier=self.tier, reason="路由失败兜底喵", source="default")
            ctx.route = route
            ctx.state.set_mode(route.execution, route.multi_agent, route.collab_mode)
            self.run_info.emit({
                "run_id": self.run_id, "tier": route.tier, "domain": self.domain,
                "execution": route.execution, "multi_agent": route.multi_agent,
                "collab_mode": route.collab_mode, "agents": list(route.agents),
                "workflow": route.workflow, "reason": route.reason, "source": route.source,
            })

            # 3. max 档：并发安全
            if route.tier == "max":
                try:
                    ctx.safety = await self._call_optional(
                        ctx, "agent_runtime.safety_bridge", "xhangge_make_safety", ctx)
                except Exception as e:
                    ctx.event("error", where="safety", message=f"并发安全未启用喵：{e}")

            # 4. 分派
            answer, already_streamed = await self._dispatch(ctx, route)
            if answer and not already_streamed:
                self.chunk_received.emit(answer)
            status = "cancelled" if ctx.is_cancelled() else "done"
        except asyncio.CancelledError:
            status = "cancelled"
            self._finish(store, ctx, status, answer, route)
            raise
        except Exception as e:
            status = "error"
            ctx.event("error", where="worker", message=f"{type(e).__name__}: {e}")
            await self._record_failure(ctx, "worker", e)
            self._finish(store, ctx, status, answer, route)
            raise   # 交给父类 run() 翻译成 stream_error
        self._finish(store, ctx, status, answer, route)
        self.stream_finished.emit(answer)

    def _finish(self, store, ctx, status, answer, route):
        ctx.event("run_end", status=status, answer_preview=(answer or "")[:400])
        if store is None:
            return
        try:
            store.finish_run(self.run_id, status, (answer or "")[:2000],
                             route.to_dict() if route is not None else None)
        except Exception:
            pass
