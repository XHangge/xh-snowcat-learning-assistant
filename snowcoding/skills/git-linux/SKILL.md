---
name: git-linux
description: Git 与 Linux/Shell 教学脚手架（版本控制、常用命令、Shell 脚本），命令行可运行
---

# Git 与 Linux/Shell 脚手架

## 适用
Git（仓库/提交/分支/合并/回退/远程/冲突解决）、Linux 常用命令（文件/权限/进程/管道/重定向）、Shell 脚本（变量/条件/循环/函数、文本处理 grep/sed/awk 入门）。

## 项目骨架
```
chapterXX/
├── practice.sh     # 练习脚本（挖空）
└── check.sh        # 自测：运行后断言输出/文件状态
```
- 可运行性检查：`bash practice.sh`、`bash check.sh`（macOS/Linux 自带 bash/zsh）。
- Git 练习在章节目录内 `git init` 的临时仓库里做，不影响外部仓库。

## 注释与教学规范
- 命令讲"它做什么、常用参数、危险参数（如 `rm -rf`、`git reset --hard`）要点名提醒"。
- 练习：给脚本骨架挖空关键命令/管道；check.sh 用 `[ ... ]` 测试 + 退出码断言。

## 常见坑
- `git reset --hard`/`git push -f` 不可逆；分离 HEAD；合并冲突不会解。
- Shell 变量加引号防词分割、`$?` 退出码、权限位含义。
- 危险命令在本教学里一律需用户确认后才执行。
