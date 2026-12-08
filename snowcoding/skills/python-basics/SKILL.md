---
name: python-basics
description: Python 基础教学脚手架（语法/数据结构/函数/OOP/文件/异常/模块），标准库零依赖可运行
---

# Python 基础脚手架

## 适用
变量与类型、字符串、列表/元组/字典/集合、分支与循环、函数与参数、推导式、OOP（类/继承/魔术方法）、异常、文件读写、模块与包、常用标准库（collections/itertools/datetime/json/re）。

## 项目骨架（单文件，标准库优先）
```
chapterXX/
└── exercise.py     # 含函数骨架 + if __name__ == "__main__" 自测
```
- 可运行性检查：`python3 exercise.py`（优先只用标准库，避免装包）。
- 需要单测时用内置 `unittest` 或文件底部 `assert`。

## 注释与教学规范
- 用 `#` 讲"这行做什么、为什么这样写"，函数用 docstring 说明入参/返回。
- 练习：给函数签名 + docstring + `# TODO` 挖空函数体；底部 `if __name__ == "__main__":` 里写 `assert` 自测，覆盖正常与边界输入。
- 答案写在模块末尾的注释块。

## 练习设计建议
- 数据结构章：词频统计、分组、去重保序。
- 函数章：默认参数陷阱、*args/**kwargs、闭包。
- OOP 章：实现一个带 `__repr__`/`__eq__` 的小类并断言。

## 常见坑
- 可变默认参数（`def f(x=[])`）、浅拷贝 vs 深拷贝、整数/浮点、编码。
- Python2/3 差异一律按 Python3 讲。
