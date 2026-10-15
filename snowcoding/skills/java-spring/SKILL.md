---
name: java-spring
description: Spring / Spring Boot 教学脚手架（IoC/DI、Bean、MVC、REST、数据访问），含最小可运行工程约定
---

# Spring / Spring Boot 脚手架

## 适用
Spring 核心（IoC 容器、依赖注入、Bean 生命周期、AOP 入门）、Spring Boot 自动配置、Spring MVC（Controller/RequestMapping/参数绑定）、REST API、Spring Data JPA 基础、配置文件与 profile。

## 项目骨架（Maven 最小工程）
```
chapterXX/
├── pom.xml                 # 依赖 spring-boot-starter-web (+ data-jpa / h2 视章节)
└── src/main/java/com/snowcat/demo/
    ├── DemoApplication.java        # @SpringBootApplication + main
    ├── controller/HelloController.java
    └── service/...                 # 讲 DI 时用
```
- 入口：`@SpringBootApplication` 类的 `main` 调 `SpringApplication.run(...)`。
- 可运行性检查：`mvn -q spring-boot:run`（需 Maven + JDK17+）；或 `mvn test` 跑单测。
- 教概念但不想起 web 容器时，用纯 `ApplicationContext` + `@Configuration` 的 main 演示 IoC/DI 更轻。

## 注释与教学规范
- 每个注解（`@Component/@Autowired/@RestController/@GetMapping`）第一次出现都用注释讲"它让 Spring 做了什么"。
- 练习：给出 Controller/Service 接口与骨架，挖空"注入依赖"、"实现业务方法"、"写一个 @GetMapping"；用 `@SpringBootTest` + `MockMvc` 或简单单测做自测。
- 答案写在注释块，测试用例可一键 `mvn test`。

## 练习设计建议
- IoC/DI 章：挖空把 `new` 改成构造器注入，验证单例。
- MVC/REST 章：挖空实现 `/api/hello?name=` 返回 JSON，MockMvc 断言。
- JPA 章：挖空 `Repository` 方法命名查询，用 H2 内存库跑通。

## 常见坑
- 包扫描：业务类要在主类所在包或子包下，否则 Bean 扫不到。
- 字段注入 vs 构造器注入（推荐构造器，便于测试）。
- 没装 Maven/JDK 时无法运行——批改降级为静态点评，并提示安装。
