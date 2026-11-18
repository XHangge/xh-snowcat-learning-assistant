# Author: xhangge
"""agent_safety 单元测试：租约/代次/心跳、检查点与幂等、重试梯度、文件锁、worktree 与集成。

全部在临时目录里跑，时间用注入的假时钟；git 只通过 -c 传身份，
并用 GIT_CONFIG_GLOBAL/GIT_CONFIG_NOSYSTEM 隔离用户的全局配置，不修改任何 git 配置。
"""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_safety import (XhanggeFileLockManager, XhanggeIntegrator, XhanggeRetryPolicy,
                          XhanggeSafetyCoordinator, XhanggeUncertainOpError,
                          XhanggeWorkspaceManager, xhangge_heartbeat_interval, xhangge_op_id)

_IDENT = ("snowcat-test", "snowcat-test@example.com")


class XhanggeFakeClock:
    """可手动拨动的假时钟。"""

    def __init__(self, start=1_000_000.0):
        self.t = float(start)
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self.t

    def advance(self, seconds):
        with self._lock:
            self.t += seconds


class _XhanggeSimulatedCrash(BaseException):
    """模拟进程在工具执行中途被杀（BaseException 不会被当成普通失败记 failed）。"""


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.clock = XhanggeFakeClock()
        self.coord = XhanggeSafetyCoordinator(self.tmp / "safety.db", now=self.clock)

    def tearDown(self):
        self.coord.close()
        self._tmp.cleanup()

    def kinds(self, task_id):
        return [e["kind"] for e in self.coord.events(task_id)]


class LeaseTests(_Base):
    def test_generation_monotonic(self):
        gens = []
        for owner in ("a", "b", "a"):
            lease = self.coord.acquire("t1", "s1", 10, owner=owner)
            gens.append(lease.generation)
            self.assertTrue(self.coord.release(lease))
        lease = self.coord.acquire("t1", "s1", 10, owner="c")
        self.clock.advance(lease.ttl + 1)
        gens.append(self.coord.acquire("t1", "s1", 10, owner="d").generation)
        self.assertEqual(gens, [1, 2, 3, 5])
        # 不同步骤的代次互相独立
        self.assertEqual(self.coord.acquire("t1", "s2", 10, owner="a").generation, 1)

    def test_cannot_take_over_unexpired(self):
        a = self.coord.acquire("t1", "s1", 100, owner="a")
        self.assertEqual((a.interval, a.ttl), (10.0, 30.0))
        self.clock.advance(29)
        self.assertIsNone(self.coord.acquire("t1", "s1", 100, owner="b"))
        self.assertIsNone(self.coord.acquire("t1", "s1", 100, owner="a"))   # 本人也不能重复获取
        self.assertIn("acquire_denied", self.kinds("t1"))

    def test_takeover_after_expiry_and_stale_commit_rejected(self):
        a = self.coord.acquire("t1", "s1", 100, owner="a")
        self.clock.advance(31)
        b = self.coord.acquire("t1", "s1", 100, owner="b")
        self.assertIsNotNone(b)
        self.assertEqual(b.generation, a.generation + 1)
        self.assertTrue(b.takeover)
        self.assertFalse(self.coord.heartbeat(a))               # 旧代次续不了租
        self.assertTrue(self.coord.commit_result(b, {"by": "b"}))
        self.assertFalse(self.coord.commit_result(a, {"by": "a"}))  # 旧代次恢复后提交被拒
        self.assertEqual(self.coord.get_result("t1", "s1"), (2, {"by": "b"}))
        kinds = self.kinds("t1")
        for k in ("acquire", "takeover", "commit", "commit_rejected", "renew_failed"):
            self.assertIn(k, kinds)
        takeover = [e for e in self.coord.events("t1") if e["kind"] == "takeover"][0]
        self.assertEqual(takeover["detail"]["previous_owner"], "a")

    def test_stale_commit_before_new_commit_also_rejected(self):
        a = self.coord.acquire("t1", "s1", 0, owner="a")
        self.clock.advance(a.ttl + 0.5)
        self.coord.acquire("t1", "s1", 0, owner="b")
        self.assertFalse(self.coord.commit_result(a, "old"))
        self.assertIsNone(self.coord.get_result("t1", "s1"))

    def test_heartbeat_renews(self):
        a = self.coord.acquire("t1", "s1", 100, owner="a")     # ttl 30
        self.clock.advance(20)
        self.assertTrue(self.coord.heartbeat(a))
        self.assertEqual(a.expires_at, self.clock() + 30)
        self.clock.advance(20)                                   # 距首次获取 40 秒 > 原 ttl
        self.assertIsNone(self.coord.acquire("t1", "s1", 100, owner="b"))
        self.clock.advance(11)                                   # 距上次续租 31 秒 → 过期
        self.assertFalse(self.coord.heartbeat(a))
        self.assertIsNotNone(self.coord.acquire("t1", "s1", 100, owner="b"))

    def test_two_heartbeat_failures_trigger_suspect_without_retry(self):
        a = self.coord.acquire("t1", "s1", 100, owner="a")
        self.clock.advance(a.ttl + 1)            # 让续租必然失败
        calls, fired = [], threading.Event()

        def on_lost(reason):
            calls.append(reason)
            fired.set()

        hb = self.coord.start_heartbeat(a, on_lost=on_lost, interval=0.01)
        self.assertTrue(fired.wait(5))
        hb.join(2)
        self.assertFalse(hb.is_alive())          # 判定疑似断连后线程停止
        self.assertEqual(calls, ["suspect"])
        self.assertEqual(hb.failures, 2)
        self.assertTrue(hb.lost)
        kinds = self.kinds("t1")
        self.assertEqual(kinds.count("renew_failed"), 2)
        self.assertEqual(kinds.count("suspect"), 1)
        # 不直接重试：没有任何新的获取/接管发生，代次仍是 1
        self.assertNotIn("takeover", kinds)
        self.assertEqual(kinds.count("acquire"), 1)
        self.assertEqual(self.coord.acquire("t1", "s1", 100, owner="b").generation, 2)

    def test_background_heartbeat_keeps_lease_alive(self):
        a = self.coord.acquire("t1", "s1", 100, owner="a")
        lost = []
        hb = self.coord.start_heartbeat(a, on_lost=lost.append, interval=0.01)
        try:
            for _ in range(5):
                self.clock.advance(20)           # 每次都小于 ttl，心跳应及时续上
                before = a.expires_at
                for _ in range(500):
                    if a.expires_at != before:
                        break
                    threading.Event().wait(0.005)
                self.assertIsNone(self.coord.acquire("t1", "s1", 100, owner="b"))
        finally:
            hb.stop()
        self.assertFalse(hb.is_alive())
        self.assertEqual(lost, [])

    def test_dynamic_interval(self):
        self.assertEqual(xhangge_heartbeat_interval(0), (2.0, 6.0))
        self.assertEqual(xhangge_heartbeat_interval(5), (2.0, 6.0))
        self.assertEqual(xhangge_heartbeat_interval(50), (5.0, 15.0))
        self.assertEqual(xhangge_heartbeat_interval(300), (30.0, 90.0))
        self.assertEqual(xhangge_heartbeat_interval(10_000), (30.0, 90.0))
        self.assertEqual(xhangge_heartbeat_interval("bad"), (2.0, 6.0))
        lease = self.coord.acquire("t1", "s1", 120, owner="a")
        self.assertEqual((lease.interval, lease.ttl), (12.0, 36.0))

    def test_concurrent_acquire_only_one_wins(self):
        results, barrier = [], threading.Barrier(8)

        def worker(i):
            barrier.wait()
            results.append(self.coord.acquire("t1", "race", 10, owner=f"w{i}"))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        winners = [r for r in results if r is not None]
        self.assertEqual(len(results), 8)
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].generation, 1)


class CheckpointIdempotencyTests(_Base):
    def test_checkpoint_resume_after_takeover(self):
        a = self.coord.acquire("t1", "s1", 10, owner="a")
        self.assertIsNone(self.coord.load_checkpoint("t1", "s1"))
        self.assertTrue(self.coord.save_checkpoint(a, {"done_items": 3, "note": "进行中"}))
        self.clock.advance(a.ttl + 1)
        b = self.coord.acquire("t1", "s1", 10, owner="b")
        self.assertTrue(b.takeover)
        self.assertEqual(self.coord.load_checkpoint("t1", "s1"), {"done_items": 3, "note": "进行中"})
        self.assertFalse(self.coord.save_checkpoint(a, {"done_items": 99}))   # 旧代次写不进
        self.assertTrue(self.coord.save_checkpoint(b, {"done_items": 4}))
        self.assertEqual(self.coord.load_checkpoint("t1", "s1"), {"done_items": 4})

    def test_done_result_reused(self):
        calls = []

        def fn():
            calls.append(1)
            return {"written": "a.txt"}

        op = xhangge_op_id("xhangge_write_file", {"path": "a.txt"}, "s1")
        self.assertEqual(self.coord.run_idempotent("t1", "s1", op, fn), {"written": "a.txt"})
        self.assertEqual(self.coord.run_idempotent("t1", "s1", op, fn), {"written": "a.txt"})
        self.assertEqual(len(calls), 1)

    def test_failed_op_is_reexecuted(self):
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("网络抖动")

        with self.assertRaises(RuntimeError):
            self.coord.run_idempotent("t1", "s1", "op", boom)
        self.assertEqual(self.coord.run_idempotent("t1", "s1", "op", lambda: 7), 7)
        self.assertEqual(len(calls), 1)

    def _leave_pending(self, op="op1"):
        """模拟执行中崩溃：留下一条 pending 记录。"""
        def crash():
            raise _XhanggeSimulatedCrash()
        with self.assertRaises(_XhanggeSimulatedCrash):
            self.coord.run_idempotent("t1", "s1", op, crash)
        return op

    def test_pending_verify_true(self):
        op = self._leave_pending()
        fn_calls = []
        res = self.coord.run_idempotent("t1", "s1", op, lambda: fn_calls.append(1),
                                        verify=lambda: True)
        self.assertIsNone(res)
        self.assertEqual(fn_calls, [])
        # 已标 done，之后直接复用
        self.assertIsNone(self.coord.run_idempotent("t1", "s1", op, lambda: fn_calls.append(1)))
        self.assertEqual(fn_calls, [])

    def test_pending_verify_true_with_result(self):
        op = self._leave_pending()
        res = self.coord.run_idempotent("t1", "s1", op, lambda: "rerun",
                                        verify=lambda: (True, {"sha": "abc"}))
        self.assertEqual(res, {"sha": "abc"})
        self.assertEqual(self.coord.run_idempotent("t1", "s1", op, lambda: "rerun"), {"sha": "abc"})

    def test_pending_verify_false_reexecutes(self):
        op = self._leave_pending()
        res = self.coord.run_idempotent("t1", "s1", op, lambda: "rerun", verify=lambda: False)
        self.assertEqual(res, "rerun")
        self.assertIn("op_replay", self.kinds("t1"))

    def test_pending_uncertain_asks_human(self):
        op = self._leave_pending("op_yes")
        questions = []

        def yes(q):
            questions.append(q)
            return True

        res = self.coord.run_idempotent("t1", "s1", op, lambda: "rerun",
                                        verify=lambda: None, ask_human=yes)
        self.assertIsNone(res)
        self.assertEqual(len(questions), 1)
        self.assertIn("s1", questions[0])

        op2 = self._leave_pending("op_no")
        res = self.coord.run_idempotent("t1", "s1", op2, lambda: "rerun",
                                        verify=lambda: None, ask_human=lambda q: False)
        self.assertEqual(res, "rerun")

    def test_pending_uncertain_without_human_raises(self):
        op = self._leave_pending()
        calls = []
        with self.assertRaises(XhanggeUncertainOpError):
            self.coord.run_idempotent("t1", "s1", op, lambda: calls.append(1), verify=lambda: None)
        with self.assertRaises(XhanggeUncertainOpError):          # 没有 verify 也一样
            self.coord.run_idempotent("t1", "s1", op, lambda: calls.append(1))

        def bad_verify():
            raise OSError("查不到")
        with self.assertRaises(XhanggeUncertainOpError):          # verify 出错按不确定
            self.coord.run_idempotent("t1", "s1", op, lambda: calls.append(1), verify=bad_verify)
        self.assertEqual(calls, [])

    def test_op_id_stable(self):
        a = xhangge_op_id("xhangge_write_file", {"path": "a.txt", "content": "你好"}, "s1")
        b = xhangge_op_id("xhangge_write_file", {"content": "你好", "path": "a.txt"}, "s1")
        self.assertEqual(a, b)
        self.assertEqual(len(a), 64)
        self.assertEqual(a, xhangge_op_id("xhangge_write_file", {"content": "你好", "path": "a.txt"}, "s1"))
        self.assertNotEqual(a, xhangge_op_id("xhangge_write_file", {"path": "b.txt", "content": "你好"}, "s1"))
        self.assertNotEqual(a, xhangge_op_id("xhangge_write_file", {"path": "a.txt", "content": "你好"}, "s2"))
        self.assertNotEqual(a, xhangge_op_id("xhangge_delete_file", {"path": "a.txt", "content": "你好"}, "s1"))


class RetryPolicyTests(unittest.TestCase):
    def test_ladder(self):
        p = XhanggeRetryPolicy()
        self.assertEqual(p.max_attempts, 3)
        self.assertEqual([p.next_action(i, RuntimeError("timeout")) for i in (1, 2, 3)],
                         ["retry", "switch_tool", "switch_agent"])
        self.assertEqual(p.next_action(4, RuntimeError("timeout")), "human")
        self.assertEqual(p.next_action(4, RuntimeError("timeout"), critical=False), "degrade")

    def test_non_retryable_goes_human(self):
        p = XhanggeRetryPolicy()
        self.assertEqual(p.next_action(1, PermissionError("denied"), critical=False), "human")
        self.assertEqual(p.next_action(1, "工具调用被安全拦截"), "human")
        self.assertEqual(p.next_action(1, "Permission denied: /etc"), "human")

    def test_long_ladder(self):
        p = XhanggeRetryPolicy(max_attempts=6)
        self.assertEqual(p.next_action(4), "split")
        self.assertEqual(p.next_action(5, critical=False), "degrade")
        self.assertEqual(p.next_action(5, critical=True), "human")   # 关键步骤不降级
        self.assertEqual(p.next_action(6), "human")
        self.assertEqual(p.next_action(7, critical=False), "degrade")


class FileLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.clock = XhanggeFakeClock()
        self.locks = XhanggeFileLockManager(self.tmp / "locks.db", now=self.clock, max_renew=5)

    def tearDown(self):
        self.locks.db.close_all()
        self._tmp.cleanup()

    def test_optimistic_check(self):
        f = self.tmp / "a.py"
        f.write_text("print(1)\n", encoding="utf-8")
        base = self.locks.file_hash(f)
        self.assertTrue(self.locks.optimistic_check(f, base))
        f.write_text("print(2)\n", encoding="utf-8")
        self.assertFalse(self.locks.optimistic_check(f, base))
        self.assertIsNone(self.locks.file_hash(self.tmp / "missing.py"))
        self.assertTrue(self.locks.optimistic_check(self.tmp / "missing.py", None))

    def test_hot_lock_ttl_renew_limit_and_preempt(self):
        f = self.tmp / "requirements.txt"
        self.assertTrue(self.locks.acquire_hot(f, "a", ttl=60))
        self.assertFalse(self.locks.acquire_hot(f, "b", ttl=60))
        self.assertEqual(self.locks.holder(f), "a")
        for _ in range(5):
            self.clock.advance(30)
            self.assertTrue(self.locks.renew(f, "a", ttl=60))
        self.assertFalse(self.locks.renew(f, "a", ttl=60))        # 第 6 次超过上限
        self.assertFalse(self.locks.renew(f, "b", ttl=60))        # 别人不能续
        self.clock.advance(59)
        self.assertFalse(self.locks.acquire_hot(f, "b", ttl=60))
        self.clock.advance(2)                                      # 过期 → 可被抢占
        self.assertIsNone(self.locks.holder(f))
        self.assertTrue(self.locks.acquire_hot(f, "b", ttl=60))
        self.assertFalse(self.locks.renew(f, "a", ttl=60))
        self.assertFalse(self.locks.release(f, "a"))
        self.assertTrue(self.locks.renew(f, "b", ttl=60))          # 抢占后续期次数重新计
        self.assertTrue(self.locks.release(f, "b"))
        self.assertTrue(self.locks.acquire_hot(f, "a", ttl=60))


class _GitBase(unittest.TestCase):
    """临时 git 仓库：tmp/repo，worktree 会落在 tmp/.snowcat_worktrees/。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._tmp.name))
        # 隔离用户全局 / 系统 git 配置（如 commit.gpgsign），只影响本进程环境变量
        self._env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull,
                                            "GIT_CONFIG_NOSYSTEM": "1"})
        self._env.start()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.wm = XhanggeWorkspaceManager(self.repo, git_identity=_IDENT)

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def git(self, *args, cwd=None):
        cmd = ["git", "-c", f"user.name={_IDENT[0]}", "-c", f"user.email={_IDENT[1]}", *args]
        p = subprocess.run(cmd, cwd=str(cwd or self.repo), capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 0, f"{cmd}: {p.stderr}")
        return p.stdout.strip()

    def init_repo(self):
        self.git("init", "-q", "-b", "main")
        (self.repo / "shared.txt").write_text("line1\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")

    def commit_in(self, path, name, content, msg):
        Path(path, name).write_text(content, encoding="utf-8")
        self.git("add", "-A", cwd=path)
        self.git("commit", "-q", "-m", msg, cwd=path)


class WorkspaceIntegratorTests(_GitBase):
    def test_two_worktrees_merged_in_order(self):
        self.init_repo()
        self.assertTrue(self.wm.is_git_repo())
        wt1 = self.wm.create_worktree("task 1", "step-a")
        wt2 = self.wm.create_worktree("task 1", "step-b")
        self.assertIsNotNone(wt1, self.wm.last_error)
        self.assertIsNotNone(wt2, self.wm.last_error)
        (p1, b1, base1), (p2, b2, _) = wt1, wt2
        self.assertEqual(b1, "snowcat/task-1/step-a")
        self.assertEqual(base1, self.git("rev-parse", "HEAD"))
        self.assertEqual(Path(p1).parent, self.tmp / ".snowcat_worktrees")
        self.assertNotEqual(p1, p2)
        self.commit_in(p1, "a.txt", "from a\n", "step a")
        self.commit_in(p2, "b.txt", "from b\n", "step b")
        self.assertFalse((self.repo / "a.txt").exists())        # 隔离：主工作区不受影响

        integ = XhanggeIntegrator(self.repo, self.wm)
        check = ("import pathlib, sys; sys.exit(0 if pathlib.Path('a.txt').exists() "
                 "and pathlib.Path('b.txt').exists() else 1)")
        report = integ.integrate([b1, b2], verify_cmd=[sys.executable, "-c", check])
        self.assertEqual(report["merged"], [b1, b2], report)
        self.assertEqual(report["conflicts"], [])
        self.assertTrue(report["verify_ok"], report["output"])
        merges = self.git("log", "--merges", "--first-parent", "--format=%s").splitlines()
        self.assertEqual(merges, [f"snowcat: 集成 {b2}", f"snowcat: 集成 {b1}"])

        self.assertTrue(self.wm.remove_worktree(p1, b1))
        self.assertTrue(self.wm.remove_worktree(p2, b2))
        self.assertFalse(Path(p1).exists())
        self.assertEqual(self.git("branch", "--list", "snowcat/*"), "")

    def test_existing_branch_is_reused(self):
        self.init_repo()
        p, b, _ = self.wm.create_worktree("t", "s")
        self.commit_in(p, "x.txt", "x\n", "x")
        again = self.wm.create_worktree("t", "s")
        self.assertEqual(again[:2], (p, b))
        self.assertTrue((Path(again[0]) / "x.txt").exists())

    def test_conflict_aborts_and_calls_back(self):
        self.init_repo()
        p1, b1, _ = self.wm.create_worktree("t", "one")
        p2, b2, _ = self.wm.create_worktree("t", "two")
        p3, b3, _ = self.wm.create_worktree("t", "three")
        self.commit_in(p1, "shared.txt", "from one\n", "one")
        self.commit_in(p2, "shared.txt", "from two\n", "two")
        self.commit_in(p3, "c.txt", "three\n", "three")
        seen = []

        def skip(branch, files):
            seen.append((branch, files))
            return "skip"

        report = XhanggeIntegrator(self.repo, self.wm).integrate([b1, b2, b3], on_conflict=skip)
        self.assertEqual(seen, [(b2, ["shared.txt"])])
        self.assertEqual(report["merged"], [b1, b3])
        self.assertEqual(report["skipped"], [b2])
        self.assertEqual(report["conflicts"][0]["files"], ["shared.txt"])
        self.assertIsNone(report["verify_ok"])
        # 已 abort：没有进行中的合并，工作区干净，内容是 one 的版本
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=no"), "")
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
        self.assertEqual((self.repo / "shared.txt").read_text(encoding="utf-8"), "from one\n")

    def test_conflict_stop(self):
        self.init_repo()
        p1, b1, _ = self.wm.create_worktree("t", "one")
        p2, b2, _ = self.wm.create_worktree("t", "two")
        p3, b3, _ = self.wm.create_worktree("t", "three")
        self.commit_in(p1, "shared.txt", "from one\n", "one")
        self.commit_in(p2, "shared.txt", "from two\n", "two")
        self.commit_in(p3, "c.txt", "three\n", "three")
        report = XhanggeIntegrator(self.repo, self.wm).integrate(
            [b1, b2, b3], verify_cmd=[sys.executable, "-c", "pass"],
            on_conflict=lambda b, f: "stop")
        self.assertTrue(report["stopped"])
        self.assertEqual(report["merged"], [b1])
        self.assertIsNone(report["verify_ok"])                # 停止后不跑验收
        self.assertFalse((self.repo / "c.txt").exists())
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=no"), "")

    def test_single_integrator(self):
        self.init_repo()
        integ = XhanggeIntegrator(self.repo, self.wm)
        handle = integ._try_lock()
        self.assertIsNotNone(handle)
        try:
            report = XhanggeIntegrator(self.repo, self.wm).integrate([])
            self.assertTrue(report["busy"])
        finally:
            integ._unlock(handle)
        self.assertFalse(integ.integrate([])["busy"])

    def test_verify_cmd_rejects_shell_string(self):
        self.init_repo()
        report = XhanggeIntegrator(self.repo, self.wm).integrate([], verify_cmd="echo hi; rm -rf /")
        self.assertFalse(report["verify_ok"])

    def test_ensure_repo_refused_returns_false(self):
        (self.repo / "notes.md").write_text("hi\n", encoding="utf-8")
        asked = []
        self.assertFalse(self.wm.is_git_repo())
        self.assertFalse(self.wm.ensure_repo(lambda q: asked.append(q) or False))
        self.assertEqual(len(asked), 1)
        self.assertFalse((self.repo / ".git").exists())
        self.assertFalse(self.wm.ensure_repo(None))            # 没人可问 → 保守退回串行
        self.assertIsNone(self.wm.create_worktree("t", "s"))

    def test_ensure_repo_accepted_initializes(self):
        (self.repo / "notes.md").write_text("hi\n", encoding="utf-8")
        self.assertTrue(self.wm.ensure_repo(lambda q: True))
        self.assertTrue(self.wm.is_git_repo())
        self.assertTrue(self.wm.has_commits())
        self.assertIn("notes.md", self.git("ls-files"))
        self.assertTrue(self.wm.ensure_repo(None))             # 已是仓库，不再询问


if __name__ == "__main__":
    unittest.main()
