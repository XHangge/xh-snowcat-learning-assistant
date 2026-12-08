---
name: golang
description: Go 语言教学脚手架（基础/结构体/接口/goroutine/channel/错误处理），单文件可运行
---

# Go 脚手架

## 适用
Go 基础语法、slice/map、函数与多返回值、结构体与方法、接口、错误处理（error/panic/recover）、并发（goroutine/channel/select/sync）、包与模块。

## 项目骨架（单文件）
```
chapterXX/
├── go.mod        # module chapterxx（go mod init）
└── main.go       # package main + func main + 自测
```
- 可运行性检查：`go run main.go`；单测写 `*_test.go` 用 `go test`（需安装 Go）。
- 简单题也可只用 `main.go` + `if` 断言打印。

## 注释与教学规范
- 讲清"零值、值/指针接收者、接口隐式实现、channel 同步语义"。
- 练习：给函数/接口骨架挖空；并发题用 channel 收集结果并断言。

## 常见坑
- nil map 写入 panic、slice 共享底层数组、goroutine 泄漏、`for range` 变量捕获。
- 错误要显式处理，不要吞掉。没装 Go 时降级静态点评。
