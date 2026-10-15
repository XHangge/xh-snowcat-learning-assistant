---
name: cpp
description: C/C++ 教学脚手架（指针/内存/引用/类/模板/STL/RAII），单文件可编译运行
---

# C/C++ 脚手架

## 适用
C/C++ 基础与进阶：变量/指针/引用、数组与字符串、动态内存（new/delete、malloc/free）、函数与传参、结构体/类、构造析构、运算符重载、继承多态、模板、STL（vector/map/string/algorithm）、RAII 与智能指针入门。

## 项目骨架（单文件）
```
chapterXX/
└── main.cpp     # 含 main() + 断言式自测
```
- 可运行性检查：`g++ -std=c++17 main.cpp -o main && ./main`（需 g++/clang++）。C 用 `gcc`。
- 自测用 `<cassert>` 的 `assert` 或打印期望/实际。

## 注释与教学规范
- 指针/内存处务必注释"谁分配谁释放、生命周期多长"。
- 练习：给函数/类骨架，挖空核心实现；`main` 里多组 `assert` 覆盖边界（空指针、越界、0 长度）。

## 常见坑
- 悬垂指针/内存泄漏/重复释放、未初始化变量、数组越界 UB。
- 值传递 vs 引用/指针传递；深浅拷贝（Rule of Three/Five）。
- 没装编译器时批改降级为静态点评。
