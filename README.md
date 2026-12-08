# snowcat · XH雪花喵学习助手 v2.0

snowcat（XH雪花喵学习助手）是一款运行在自己电脑上的 AI 学习助手。可爱的猫娘「雪花喵」可以陪你聊天答疑、把聊过的内容整理成学习文档、翻你自己的知识库，也能当 Agent 自己查资料、读写文件、跑命令，还能用 snowcoding 按章节教你写代码。

所有数据默认只保存在本机，不需要登录，也不会自动上传云端。

作者：xhangge 💖

## v2.0 都有什么

v2.0 在 v1.0 的聊天、学习文档、知识库、Agent、多模型五项能力上，重点补了四块：**记忆系统、Agent 运行时、上下文管理、并发安全**，并把知识库检索升级成真实的混合检索 + 精排。

### 1. 💬 聊天 + 三种学习模式

- 本地 Ollama 或在线 API 都行，回答逐字打出（打字机效果），等待时不卡界面。
- 三种学习模式（左侧边栏最下方切换）：
  - **简单说**：最简单、最直白、一针见血。
  - **仔细说**：掰开揉碎讲并做扩展。
  - **教XX~**：固定三段——先通俗讲，再上专业术语，最后给 3 个延伸问题。
- 多会话管理：新建 / 切换 / 重命名 / 删除；每个会话独立记住自己的模式、记忆开关、档位和知识库绑定。

### 2. 💻 snowcoding（实践式编程教学）

- 工具条点「💻 snowcoding 喵」，选一个项目目录作为“练习工作区”。
- 它会先问你想学什么；方向太宽就先给技术栈地图帮你缩小，范围明确后生成分章大纲，逐章教学。
- 每章流程：通俗讲解 + 专业定义 → 答疑 → 在项目目录生成**挖空练习**（题目注释、代码骨架、一键可跑的自测、注释里的答案）→ 你写完后读你的代码批改（可经你同意后真编译/跑测试）→ 讲透问题 → 下一章。
- 内置 13 个技术栈脚手架：Java 基础、Spring、前端、React/Vue、Python 基础、Python 数据分析、Agent 开发、数据结构与算法、数据库 SQL、C/C++、Go、计算机基础、Git/Linux。按需加载，不占提示词。
- 沙箱内**写文件自动放行**（首次选目录即授权），删文件和跑命令仍然每次都弹窗确认。
- 章节学完会安排 1 / 2 / 4 / 7 / 15 天的复习提醒。

### 3. 📖 学习文档 Skill 与「/」调用

- 点「📖 学习文档喵」或说「生成学习文档」「浅浅学喵」，把**聊过的内容**整理成资料：普通文档 / 浅浅学（10–20 题）/ 中中学（20–30 题）/ 重重学（30–50 题）。
- 只整理聊过的内容，不凭空编造；之前生成的旧资料不会被抄进新文档。产物下方有「💾 导出喵」一键存 `.md`。
- 输入框打 `/` 可调用 skill：内置学习文档 4 档与 snowcoding 的 13 个脚手架；也可以在「⚙️ 设置 → 🧩 Skill 喵」添加外部目录，每个子文件夹放一个 `SKILL.md`（YAML 写 `name` / `description`）。
- 同名规则：内置优先，其次按目录顺序。调用后工具条出现「🧩 名字 ✕」标签，说明挂在本会话上，点 ✕ 卸下。

### 4. 📚 知识库 RAG（真实混合检索）

- 标题栏 📚 打开知识库窗口：建库（最多 10 个）、导入 pdf / txt / md / docx；单库 30MB，每会话最多绑 3 个库。
- 检索链路：文档解析 → 语义切块 → 本地 `bge-m3` 向量化 → ChromaDB 存储 → **向量召回 + BM25 关键词召回** → RRF 融合取 top30 → **bge-reranker 精排 top10** → 拼入提示词回答。
- BM25 用 `jieba` 分词 + `rank_bm25`，不是自写近似；向量检索走 Chroma 自己的查询。
- 「⚙️ 设置 → 🧩 高级喵」可配在线 rerank（接口根地址 / Key / 模型名）。没配或调用失败时**自动降级为本地重排**，召回仍是真实向量 + BM25，不会退回“只能关键词搜”。
- 检索只查当前会话绑定的库，不同会话互不串数据。

### 5. 🤖 Agent（自己动手干活）

- 点「🤖 Agent 喵」进入（需先在设置里选工作目录）。
- 七个通用工具：联网搜索、查知识库、读文件、写文件、删文件、跑命令、经验笔记；snowcoding 另有教学工具集。
- **三道防线**：
  1. 所有文件操作锁在工作目录内，`../` 和软链接都会 `resolve()` 后校验，越界直接拒；
  2. 命令有关机级黑名单 + 超时掐断 + 输出截断；
  3. 写文件 / 删文件 / 跑命令前**弹窗确认**，不同意就放弃，模型会如实汇报。
- 干活过程实时显示在行动卡片上（搜了什么、写了什么、跑了什么）。

### 6. 🧠 Agent 运行时（档位 / 路由 / 规划 / 轨迹）

- 工具条可选档位上限：
  - **low**：单 agent，ReAct 或固定 workflow，最省最稳；
  - **high**：+ 先规划再执行（DAG 并发）、动态重规划，复杂任务可多 agent；
  - **max**：+ 关键步骤自我评估、多 agent 协作与并发安全机制。
- 路由三层递进：规则 → `bge-m3` 向量匹配 → 模型判断；简单任务始终单 agent，不为了“显得高级”硬拆。
- 内置 7 个固定 workflow：写作、生成问答题、编程学习、日常学科辅导、论文研读、考试复习与错题本、资料调研报告。
- 多 agent 支持线性传递、并行汇总、动态派发三种协作；high / max 建议配在线模型（本地 7B 跑结构化规划不稳）。
- 每条 Agent 回答下面有**可折叠的执行轨迹卡片**；「🧾 轨迹」可按会话 / agent / 工具 / 事件类型 / 错误筛选、全文搜索并导出 JSON；「🗂 后台」查看后台任务与当前计划。
- 失败会总结成“经验教训”存入记忆，下次类似任务自动参考。

### 7. 🧠 记忆系统（四层）

- **短期记忆**：每轮后台整理为当前目标 / 已确认的事实 / 待确认的事实；模型只输出变更，本地做确定性合并，模型漏写不会导致旧事实被误删。
- **长期记忆**：`~/.xh_snowcat/memory_chroma/`，每个会话一个独立集合（情景 / 语义 / 程序），每 6 轮、话题切换、上下文到 75%、切换或关闭会话时保存；用知识图谱三元组关联。
- **实体记忆**：`~/.xh_snowcat/entity_memory.db`，只收用户原话中逐字出现的信息；出现 2 次或明确声明才确认，冲突不覆盖；值用 Fernet 加密，密钥在 macOS 钥匙串，文件权限 600。可在「🗂 管理记忆喵」查看、修改、删除。
- **两个开关**：设置里的总开关关闭后完全不写不读；聊天栏「🧠 记忆喵」（按会话）只控制回答前要不要检索注入，关着时后台仍会记录。
- 每条提问先过门控（规则优先、模型兜底），不是每句话都去翻记忆。

### 8. 🧩 上下文管理

- 五种状态栏，可在「⚙️ 设置 → 🧩 高级喵」独立开关：时间戳、工具调用计数、TODO 列表、四层详细错误（类型 / 参数 / 栈 / 修复建议）、系统状态（时间 / 目录 / OS / Shell / Python）。
- 五层压缩：大工具结果转存磁盘只看预览 → 旧工具结果清理 → API 层预留 → 归档摘要 → 全量压缩（连续失败熔断）。
- 每轮变化的动态内容放在消息尾部而不是系统提示词，保护 KV 前缀缓存。
- 工具条右侧显示上下文用量；到 75% 自动在后台压缩上下文并整理长期记忆。

### 9. ⚙️ 模型随便换与界面

- **本地**：设置 → 🧠 模型喵 → 选模型 → 没下载的点「⬇️ 一键下载喵」。
- **在线**：填 OpenAI 兼容接口（DeepSeek、通义千问、Moonshot 等）→「保存并使用」会**先真实测试一次**，通过才启用；失败不会卡死，本地模型继续顶上。
- 本地和在线互斥，切换即时生效，不用重启。
- 三套主题（粉色 / 亮色 / 暗色）即时换肤；圆角窗口、启动 splash、聊天区自动吸底。

## 环境要求

- macOS（Apple Silicon 实测通过）或 Windows
- Python **3.10 或更高**（3.12.7 实测通过）
- Ollama + 两个模型：`qwen2.5:7b`（对话）和 `bge-m3`（知识库与记忆向量化）
- 能跑 7B 模型的内存和磁盘

## 安装 Ollama 和模型

### 第一步：安装 Ollama

去 <https://ollama.com/download> 下载安装包，按向导装好。

### 第二步：下载两个模型

```bash
ollama pull qwen2.5:7b
ollama pull bge-m3
```

模型较大（qwen2.5:7b 约 4.7GB），第一次需要等一会。也可以在软件里点「⬇️ 一键下载喵」。

### 第三步：检查

```bash
ollama list
```

列表里出现 `qwen2.5:7b` 和 `bge-m3` 就绪。Ollama 平时后台常驻；连不上时手动启动：

```bash
ollama serve
```

## 安装项目依赖

### macOS

```bash
cd /path/to/xh-snowcat-learning-assistant
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### Windows PowerShell

```powershell
cd C:\Users\你的用户名\Desktop\xh-snowcat-learning-assistant
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

如果 PowerShell 不允许执行脚本：

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

## 运行软件

### macOS（独立应用，推荐）

`dist/snowcat.app` 是为 Apple Silicon macOS 构建的自包含应用，运行时不需要预装 Python，也不依赖源码目录或 `.venv`。把整个 `snowcat.app` 拖到“应用程序”即可启动。

首次打开若提示无法验证开发者，在 Finder 右键选择“打开”即可；当前构建使用本地 ad-hoc 签名，未做 Apple Developer ID 公证。

应用仍需单独安装并启动 Ollama；模型不会打进应用包。数据保存在 `~/.xh_snowcat/`，不会写入只读的 `.app` 内部。

开发模式：

```bash
.venv/bin/python main.py
```

### Windows PowerShell

```powershell
python main.py
```

## 快速上手

1. **聊天**：随便问，左侧边栏换学习模式试试三种讲法。
2. **学习文档**：聊两轮后点「📖 学习文档喵」→ 浅浅学喵，导出成 `.md`。
3. **知识库**：📚 → 新建库 → 拖入 pdf/txt → 绑定当前会话 → 打开「回答时翻知识库」→ 问文件里的内容。
4. **Agent**：⚙️ → 🤖 Agent 喵 → 选一个空文件夹当工作目录 → 点开「🤖 Agent 喵」→ 说「创建一个学习计划.txt」→ 试试同意和拒绝确认弹窗。
5. **编程教学**：点「💻 snowcoding 喵」→ 选项目目录 → 说「想学 Python 基础」。
6. **记忆**：打开聊天栏「🧠 记忆喵」，聊几轮后问「你还记得我叫什么吗？」。

## 项目结构

```text
xh-snowcat-learning-assistant/
├── main.py                       # 程序入口（splash → 主窗口；--selftest 自检）
├── requirements.txt              # 依赖清单（版本锁定）
├── snowcat.spec                  # PyInstaller 打包配置（Apple Silicon 独立 .app）
├── assets/                       # 图标、光标、猫娘素材、tiktoken 编码表
├── config/                       # 配置层：全局参数 + 全部提示词
├── models/                       # 数据层：SQLite + 数据结构（含 snowcoding 课程表）
├── services/                     # 服务层：聊天 / 模型路由 / 技能 / 知识库 / Agent / 后台调度
├── agent_context/                # 上下文管理：五状态栏 + 五层压缩
├── memory/                       # 记忆：短期 / 长期 / 图谱 / 加密实体 / 整理 / 门控
├── agent_runtime/                # 运行时：档位 / 路由 / 领域 agent / workflow /
│                                 #   plan-and-execute / reflection / 多 agent / 轨迹
├── agent_safety/                 # 并发安全：租约 / 代次 / 心跳 / 检查点 / worktree / 集成
├── snowcoding/                   # 编程教学：教学 agent / 工具 / 13 个技术栈脚手架
├── gui/                          # 界面层：只显示和转发事件
├── tests/                        # 单元测试
└── tools/                        # 开发工具：打包、自检、回归
```

分层规矩：`gui` 只显示和转发；AI 逻辑在 `services` / `agent_context` / `memory` / `agent_runtime` / `agent_safety` / `snowcoding`；数据在 `models`；参数和提示词在 `config`。

## 关键设计说明

### 知识库检索（真实 RAG）

文档切块后用 `bge-m3` 向量化存入 ChromaDB；提问时向量召回 + `jieba` + `rank_bm25` 稀疏召回，RRF 融合取 top30，再由在线 `bge-reranker` 精排 top10，直接拼入提示词。未配置 rerank 时退回本地重排，召回仍是真实向量与 BM25。

### 上下文管理

五种状态栏和五层压缩都能在「🧩 高级喵」独立开关。时间戳与系统状态写在用户消息里而非系统提示词；第 3 层「API 层微压缩」依赖服务端上下文编辑，当前模型栈不支持，默认关闭，开启时使用本地等效清理。

### 记忆

短期记忆“模型出增量、代码做合并”；长期记忆按会话物理隔离；实体记忆只收原话、逐字校验、确认门槛、冲突不覆盖并加密。经验教训跨会话共享（入库前去标识）。

### 并发安全（max 档）

多 agent 并发时用租约 + 单调递增执行代次（fencing）+ 动态心跳；旧代次提交会被拒绝，避免旧结果覆盖新结果。检查点 + 幂等键支持断点接管；并发改代码用 git worktree 隔离，普通文件乐观锁，唯一 integrator 按依赖顺序合并。

## 数据保存位置

程序自动创建 `~/.xh_snowcat/`（Windows 在 `C:\Users\你的用户名\.xh_snowcat\`）：

| 文件 / 目录 | 内容 |
|---|---|
| `xhangge_chat.db` | 会话、消息、知识库档案、模型配置、skill 使用次数 |
| `memory.db` | 短期记忆、知识图谱三元组、归档摘要、整理状态 |
| `memory_chroma/` | 长期记忆向量（每会话一个集合） |
| `entity_memory.db` | 跨会话实体记忆（值加密） |
| `agent_trace.db` | 执行轨迹 / 思维链 |
| `agent_safety.db` | 租约、检查点、幂等日志 |
| `xhangge_settings.json` | 主题、模式、工作目录、外部 skill 目录等设置 |
| `xhangge_chroma/` | 知识库向量（ChromaDB） |
| `xhangge_kb_files/` | 导入文件的副本（删知识库只删这里的副本） |
| `xhangge_agent_notes.md` | Agent 的自进化经验笔记 |
| `xhangge_user_avatar.png` | 你上传的圆形头像 |

这些只在本机。删除会丢对应数据，请先备份。

## 打包与测试

macOS（原生 Apple Silicon Python 3.12）：

```bash
.venv/bin/python tools/build_macos.py
```

脚本依次检查依赖、运行 PyInstaller、验证签名并执行冻结应用自检；成功后交付 `dist/snowcat.app`（约 378MB）。应用包含 Python、Qt 与运行依赖，但不包含 Ollama 和模型。

回归检查：

```bash
.venv/bin/python -m unittest discover -s tests -v
QT_QPA_PLATFORM=offscreen .venv/bin/python main.py --selftest --selftest-output build/selftest-source.json
./dist/snowcat.app/Contents/MacOS/snowcat --selftest --selftest-ollama --selftest-output build/selftest-app.json
```

自检使用临时数据库、设置与知识库，不修改已有聊天记录；不使用用户密钥发起付费请求。

Windows 用户可以用：

```powershell
pyinstaller --noconfirm --windowed --name snowcat --add-data "assets;assets" main.py
```

## 常见问题

### 1. 提示无法连接 Ollama

```bash
ollama serve
ollama list
```

没有模型就点设置里的「⬇️ 一键部署喵」，或 `ollama pull qwen2.5:7b`。用知识库和记忆还需要 `bge-m3`。

### 2. 在线 API 保存不上

「保存并使用」会先真实测试。常见原因：接口地址少了 `/v1`（DeepSeek 是 `https://api.deepseek.com/v1`）、模型名打错（`deepseek-chat`）、Key 不对或没额度。测试不过不会启用，本地模型继续可用。

### 3. 知识库检索不准

- 确认已把库绑定到当前会话，并打开「回答时翻知识库」。
- 默认是「向量 + BM25 + RRF 融合 + 重排」；想更准可在「🧩 高级喵」配在线 rerank。
- 文档修改后建议删掉重导，切块会按句子边界重新计算。

### 4. high / max 档效果不好

这两档要做路由、规划和自我评估，本地 7B 输出结构化 JSON 不稳定，建议配在线 API；low 档对本地模型更友好。

### 5. Agent 说「用户还没选工作目录」

这是安全设计：改文件、跑命令必须先在「⚙️ 设置 → 🤖 Agent 喵」选工作目录，Agent 只能动这个目录里的东西。

### 6. 记忆里没记住我的信息

实体记忆只收你**原话里逐字出现**的信息，且需要出现 2 次或明确说「记住 / 我叫」才确认。也可以在「🗂 管理记忆喵」手动补。

### 7. 第一次回答慢 / 导入慢

首次运行要把模型加载进内存；知识库导入要切块并逐批向量化，大文件等一会儿正常。

### 8. 找不到 PySide6

确认在项目目录、用的是虚拟环境的 Python，然后：

```bash
python -m pip install -r requirements.txt
```

## 已知限制

- macOS 独立应用只在 Apple Silicon 上实测，未声明 Intel 或旧系统兼容。
- high / max 档依赖在线模型的结构化输出能力。
- 在线 rerank 需要自行配置服务；未配置时使用本地重排。
- 上下文用量是基于 `cl100k` 的估算，中文会有偏差，界面显示“≈”。
- 实体记忆首次生成密钥时，密钥会作为命令参数在进程列表短暂可见。

## 开源协议

本项目使用 MIT License。可自由使用、修改和再发布，请保留原作者的版权声明。

## 作者

Made by xhangge 💖

觉得雪花喵可爱的话，去 GitHub 仓库点一颗小星星喵 🌟
