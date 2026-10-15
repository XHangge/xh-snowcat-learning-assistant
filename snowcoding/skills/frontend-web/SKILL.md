---
name: frontend-web
description: 前端基础教学脚手架（HTML/CSS/JS、DOM、事件、fetch），纯静态零依赖浏览器可运行
---

# 前端基础（HTML/CSS/JS）脚手架

## 适用
HTML 结构与语义标签、CSS 盒模型/布局（flex/grid）/选择器、JavaScript 基础（变量/函数/对象/数组/闭包/异步 Promise/async-await）、DOM 操作、事件、fetch 请求、localStorage。

## 项目骨架（纯静态，双击即可运行）
```
chapterXX/
├── index.html     # 挂载点 + <script src="main.js"> + <link rel="stylesheet" href="style.css">
├── style.css
└── main.js        # 练习主体
```
- 可运行性检查：浏览器直接打开 `index.html`；需要本地服务器时 `python3 -m http.server`。
- 纯 JS 逻辑题可用 Node 跑：`node main.js`（含 `console.assert` 自测）。

## 注释与教学规范
- JS 用 `//` 讲"这行在干什么、为什么"，异步处用注释讲执行顺序。
- 练习：给出 HTML 骨架 + JS 骨架，挖空"实现某个函数/绑定事件/渲染列表"；底部用 `console.assert(实际 === 期望, "提示")` 做自测，或在页面上渲染结果供肉眼验证。
- 答案写在注释里。

## 练习设计建议
- JS 基础章：纯函数题（数组去重、防抖），`node main.js` 断言。
- DOM 章：挖空"点击按钮把输入渲染成列表项"。
- 异步章：挖空用 fetch + async/await 取数据并渲染，讲 loading/错误处理。

## 常见坑
- `==` vs `===`、`var/let/const` 作用域、this 指向、异步里拿不到同步返回值。
- 直接 open 文件时 fetch 跨域/file 协议限制——用本地 http server。
