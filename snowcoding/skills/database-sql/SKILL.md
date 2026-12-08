---
name: database-sql
description: 数据库与 SQL 教学脚手架（建表/增删改查/联表/聚合/索引/事务），SQLite 零依赖可运行
---

# 数据库与 SQL 脚手架

## 适用
关系模型、DDL（建表/约束）、DML（增删改查）、WHERE/ORDER BY/LIMIT、聚合与 GROUP BY/HAVING、多表 JOIN、子查询、索引与执行计划入门、事务与 ACID、范式入门。

## 项目骨架（SQLite，零安装）
```
chapterXX/
├── schema.sql     # 建表 + 初始化数据
└── exercise.sql   # 练习要写的查询（挖空）
```
或用 Python 驱动自测：
```
chapterXX/run.py   # 用标准库 sqlite3 建库、执行并断言结果
```
- 可运行性检查：`python3 run.py`（Python 自带 sqlite3，无需装任何东西）。

## 注释与教学规范
- 每个 SQL 子句讲"它在结果集上做了什么"，JOIN 讲清连接条件与行数变化。
- 练习：给 schema + 题目注释，挖空 SELECT/JOIN/GROUP BY；用 Python 执行后 `assert` 结果行数/值。

## 练习设计建议
- 查询章：挖空多条件过滤 + 排序分页。
- 聚合章：挖空"每类的平均/计数" + HAVING 过滤。
- JOIN 章：挖空内连接/左连接并解释差异。

## 常见坑
- GROUP BY 与 SELECT 列不一致、NULL 参与比较/聚合、JOIN 漏条件变笛卡尔积。
- 索引不是越多越好；事务未提交导致看不到更改。
