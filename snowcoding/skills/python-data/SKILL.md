---
name: python-data
description: Python 数据分析教学脚手架（numpy/pandas/matplotlib 清洗/聚合/可视化），含可运行小数据集
---

# Python 数据分析脚手架

## 适用
numpy 数组与向量化、pandas（Series/DataFrame、读写 csv、筛选/分组聚合/合并/透视、缺失值处理）、matplotlib 基础绘图、简单统计与特征工程入门。

## 项目骨架
```
chapterXX/
├── data.csv          # 内置的小样本数据（教学现造，几十行即可）
└── analysis.py       # 练习主体，含自测
```
- 依赖：`pip install numpy pandas matplotlib`。若环境没装，先用 `python3 -c "import pandas"` 探测，缺失则提示安装或降级为纯 Python 版小题。
- 可运行性检查：`python3 analysis.py`；绘图题用 `plt.savefig("out.png")` 产出文件而非弹窗（无显示环境也能跑）。

## 注释与教学规范
- 每个 pandas 操作讲"它等价于 SQL/Excel 的什么动作"。
- 练习：给出读 data.csv 的骨架，挖空"按某列分组求均值"、"过滤 + 新增列"、"处理缺失值"；底部用 `assert df.shape == (...)` 或对聚合结果断言自测。

## 练习设计建议
- 清洗章：挖空去重、填充缺失、类型转换。
- 聚合章：挖空 groupby + agg，断言某组的统计值。
- 可视化章：挖空画柱状/折线并 savefig，肉眼或断言文件存在。

## 常见坑
- SettingWithCopyWarning（视图 vs 副本）、链式索引、`inplace` 误用。
- 向量化优于 for 循环；中文绘图字体缺失用英文标签或指定字体。
