"""回归：并行改代码绝不能把外层仓库的改动提交进去（真实踩过的坑）。

场景：工作区目录本身不是仓库、但位于另一个 git 仓库内部时，git 会向上找到外层仓库，
`git add -A && git commit` 就会把外层仓库的全部改动提交掉。
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_runtime.safety_bridge import _xhangge_git_commit
from agent_safety import XhanggeWorkspaceManager

_GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0")


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(cwd), capture_output=True, text=True, env=_GIT_ENV, check=False,
    )


class GitIsolationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.outer = Path(self._tmp.name) / "outer repo"
        self.outer.mkdir()
        _git(self.outer, "init", "-q")
        (self.outer / "keep.txt").write_text("v1\n", encoding="utf-8")
        _git(self.outer, "add", "-A")
        _git(self.outer, "commit", "-q", "-m", "base")
        # 外层仓库有未提交改动 + 一个普通子目录（不是仓库）
        (self.outer / "keep.txt").write_text("v2 未提交\n", encoding="utf-8")
        self.inner = self.outer / "project"
        self.inner.mkdir()
        (self.inner / "a.py").write_text("print(1)\n", encoding="utf-8")
        self.head = _git(self.outer, "rev-parse", "HEAD").stdout.strip()

    def tearDown(self):
        self._tmp.cleanup()

    def test_commit_refuses_non_toplevel_directory(self):
        self.assertFalse(_xhangge_git_commit(self.inner, "snowcat test"))
        self.assertEqual(_git(self.outer, "rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertIn("keep.txt", _git(self.outer, "status", "--short").stdout)

    def test_subdirectory_of_other_repo_is_not_treated_as_repo(self):
        wm = XhanggeWorkspaceManager(self.inner)
        self.assertFalse(wm.is_git_repo())
        self.assertTrue(wm.ensure_repo(ask_human=lambda question: True))
        # 在子目录里新建了独立仓库；外层仓库的 HEAD 与未提交改动原样不动
        self.assertTrue((self.inner / ".git").exists())
        self.assertEqual(_git(self.outer, "rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertIn("keep.txt", _git(self.outer, "status", "--short").stdout)

    def test_commit_works_in_real_toplevel(self):
        wm = XhanggeWorkspaceManager(self.inner)
        self.assertTrue(wm.ensure_repo(ask_human=lambda question: True))
        (self.inner / "b.py").write_text("print(2)\n", encoding="utf-8")
        self.assertTrue(_xhangge_git_commit(self.inner, "snowcat test"))
        self.assertIn("b.py", _git(self.inner, "show", "--stat", "HEAD").stdout)


if __name__ == "__main__":
    unittest.main()
