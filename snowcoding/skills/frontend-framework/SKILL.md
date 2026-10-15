---
name: frontend-framework
description: 前端框架教学脚手架（React/Vue 组件/状态/props/生命周期/hooks），含最小可运行工程
---

# 前端框架（React / Vue）脚手架

## 适用
组件化思想、props/state、事件、列表渲染、条件渲染、生命周期、React Hooks（useState/useEffect）、Vue 响应式与组合式 API、父子通信、简单路由与请求。

## 项目骨架
优先 Vite 最小工程：
```
chapterXX/
├── package.json      # vite + react 或 vue
├── index.html
└── src/{main.(jsx|js), App.(jsx|vue), components/...}
```
- 可运行性检查：`npm install && npm run dev`（需 Node）。无 Node 时，用单 html + CDN（React/Vue 的 UMD 版 + Babel standalone）让其仍能浏览器直接打开。
- 组件逻辑单元可用 Vitest 自测。

## 注释与教学规范
- 每个 hook/响应式 API 首次出现讲"它解决什么问题、何时重渲染"。
- 练习：给组件骨架，挖空"用 useState 管理计数"、"用 useEffect 拉数据"、"把子组件事件回传父组件"；用 Vitest/简单断言或页面交互自测。

## 练习设计建议
- 状态章：挖空实现受控输入 + 计数器。
- 副作用章：挖空 useEffect 拉列表、清理定时器。
- 通信章：挖空 props 下发 + 事件上抛。

## 常见坑
- React setState 异步、闭包陷阱、依赖数组漏写导致 effect 不更新/死循环。
- Vue ref/reactive 解构丢响应式。
- 无 Node 环境时走 CDN 单文件方案，批改以静态点评为主。
