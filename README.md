# snowcat · XH雪花喵学习助手 v1.0

snowcat（XH雪花喵学习助手）是一款运行在自己电脑上的 AI 学习助手。可爱的猫娘「雪花喵」snowcat 可以陪你聊天答疑，还能自己动手查资料、翻你的自定义知识库、整理学习文档、还有帮你写文件和跑代码。

所有数据默认只保存在本机sqlite，不需要登录，也不会自动上传云端。

作者：xhangge 💖

## v1.0 都有什么

v1.0 是一次大升级！一共五大模块：

### 1. 💬 普通聊天 + 三种学习模式

- 云端api自己配即可喵！本地 Ollama 跑 `qwen2.5:7b` 或其它本地，回答逐字打出（打字机效果），等待时不卡界面。
- 三种学习模式（左侧边栏最下方切换）：
  - **简单说**：最简单最直白最一针见血的说明白。
  - **仔细说**：给你往死里掰开揉碎了讲并且扩展的讲
  - **教XX~**：固定三段——先最通俗易懂最直白的讲，再上专业术语的讲，最后给 3 个延伸问题给你扩展。
- 多会话管理：新建 / 切换 / 重命名 / 删除

### 2. 📖 学习文档 Skill（把聊天变成复习资料）

- 输入框上方点「📖 学习文档喵」，或者消息里直接说「生成学习文档」「浅浅学喵」。
- 四种产物：
  - 📄 普通学习文档（结构化的 md）
  - 🌸 浅浅学喵：10–20 题问答集
  - 📖 中中学喵：20–30 题
  - 🎓 重重学喵：30–50 题
- 只整理「聊过的内容」，不凭空编造；之前生成过的旧资料不会被打包抄进新文档。
- 每份资料下方有「💾 导出喵」按钮，一键存成 `.md` 文件（选目录 → 可爱进度条 → 导出成功喵）。

#### 🧩 「/」调用 Skill（内置 + 外部目录）

- 输入框开头打 `/`：弹出最常用的 3 个 skill；接着打前缀，显示所有前缀匹配项（最多 8 条，不分大小写，中文别名也能匹配）。↑↓ 选择，回车或 Tab 补全，Esc 收起；提示框开着时回车只补全、不发送。
- 内置 skill 一直都在：
  - 学习文档 4 档：`/doc`（`/学习文档`）、`/qa-shallow`（`/浅浅学喵`）、`/qa-medium`（`/中中学喵`）、`/qa-deep`（`/重重学喵`）。和 📖 按钮一样一次性生成，命令后面写的话当补充要求。
  - snowcoding 的 13 个技术栈脚手架：`/python-basics`、`/java-basics` 等。
- 外部 skill：在「⚙️ 设置 → 🧩 Skill 喵」添加目录（默认一个都没有）。目录下一层的每个子文件夹放一个 `SKILL.md`，开头用 YAML 写 `name` 和 `description`（多行、嵌套写法都认），`.` 开头的隐藏文件夹不扫。
- 同名规则：内置优先，其次按设置页里目录的顺序，靠上的生效；被盖住的在设置页标灰。
- 调用学习文档以外的 skill 后，工具条出现「🧩 名字 ✕」标签：这份说明挂在本会话上，后面每条消息都带着，切换模式也不掉；点 ✕ 卸下，用 `/` 调别的 skill 就替换。挂着 skill 时不认「生成文档」这类关键词。
- 只发 `/名字` 不带内容，雪花喵会直接按 skill 说明开场（通常先问它需要的输入）。
- 聊天模式：skill 正文接在系统提示词后面（最多 30000 字）。模型读不了文件、跑不了脚本，遇到这类步骤会提醒你切到 Agent。
- Agent / snowcoding 模式：挂着 skill 时固定由单 agent 按说明执行（不走路由和规划）。读文件工具能读当前挂着的 skill 目录（只读，写不进去）；脚本用绝对路径在工作目录里跑，每次照样弹窗确认。脚本跑起来后往哪写文件由脚本自己决定，点同意前请看清命令。
- 提示框按调用次数排序（次数一样看最近使用时间），只有真正发出一条 `/名字` 才记一次。

### 3. 📚 知识库 RAG（让雪花喵翻你的私人文档）

- 点标题栏 📚 打开知识库窗口：建库（最多 10 个）、导入文件（拖拽或选文件都行，支持 pdf / txt / md / docx）。
- 单库容量 30MB；每个会话最多绑定 3 个库；绑定后打开「🔍 回答时翻知识库」，提问会自动检索最相关的资料片段再作答。
- 检索用的向量化模型是本地 Ollama 的 `bge-m3`——所以**用知识库时 Ollama 要开着**。
- 删文件按「文件」精确删（只删保存的副本）。

### 4. 🤖 Agent 模式（雪花喵自己动手干活）

- 输入框上方点开「🤖 Agent 喵」胶囊开关进入（每个会话各自记住自己的模式）。
- 七个工具：联网搜索（DuckDuckGo 免费可用，Tavily 可选不过要自己配 apikey）、查知识库、读文件、写文件、删文件、跑命令、经验笔记。
- **三道防线，hitp＆sandbox 机制实现 snowcatharness**：
  1. 所有改文件、跑命令只发生在你在设置里选的「工作目录」里，越界直接拦下；
  2. 命令有关机级黑名单 + 超时掐断；
  3. 写文件 / 删文件 / 跑命令每一次都会**弹窗让你点同意**（不同意就放弃，模型会老实汇报）。
- 干活过程实时显示在「行动卡片」上（🔍 搜索了什么、✏️ 写了什么、⌨️ 跑了什么）。
- 自进化：Agent 觉得有用的经验会记进笔记，下次任务开场自动带上。

### 5. ⚙️ 模型随便换（本地 / 在线二选一）

- **本地**：设置 → 🧠 模型喵 → 选模型 → 没下载的点「⬇️ 一键下载喵」（带可爱进度条）。
- **在线**：填 OpenAI 兼容接口（DeepSeek、通义千问、Moonshot 等都行）→ 点「保存并使用」会**先真实测试一次**，通过才启用——地址打错、Key 不对都不会把你卡死，本地模型继续顶上。
- 本地和在线互斥，切换即时生效，不用重启。
- 设置窗还有：🎨 外观（三套主题即时换肤）、👤 我的信息（昵称 + 上传圆形头像）、🤖 Agent（工作目录、沙箱超时）、🧩 Skill（外部 skill 目录）、🔍 搜索（引擎和 Key）、ℹ️ 关于。

### 界面

- 圆角矩形窗口 + 三套主题（粉色 / 亮色 / 暗色），粉发猫娘形象贯穿全软件（头像、图标、启动画面）。
- 启动时有 splash 画面：猫娘大头像 + 「snowcat～」粉色艺术字。
- 聊天区自动吸底：打开会话停在最新消息，流式输出自动跟随；你往上翻历史时会暂停跟随，不打扰阅读。

## 环境要求

- macOS（Apple Silicon 实测通过，不过版本比较低只能有部分功能）或 Windows
- Python **3.10 或更高**（3.12.7 实测通过；LangGraph 系列要求 ≥3.10）
- Ollama + 两个模型：`qwen2.5:7b`（对话）和 `bge-m3`（知识库向量化）
- 能跑 7B 模型的内存和磁盘

## 安装 Ollama 和模型

### 第一步：安装 Ollama

去 <https://ollama.com/download> 下载对应系统的安装包，按向导装好。

### 第二步：下载两个模型

打开终端运行：

```bash
ollama pull qwen2.5:7b #或者其它也都行
ollama pull bge-m3
```

模型文件比较大（qwen2.5:7b 约 4.7GB），第一次需要等一会。也可以在软件里点「⬇️ 一键下载喵」。

### 第三步：检查

```bash
ollama list
```

列表里出现 `qwen2.5:7b` 和 `bge-m3` 就绪。Ollama 平时在后台常驻；软件提示连不上时可以手动启动：

```bash
ollama serve
```

## 安装项目依赖

先把项目下载到电脑，打开终端进入项目文件夹。

### macOS

```bash
cd /path/to/xh-snowcat-learning-assistant
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

每条命令的作用：

1. `cd`：进入项目文件夹。
2. `python3 -m venv .venv`：创建只属于本项目的 Python 虚拟环境。
3. `source .venv/bin/activate`：激活它。
4. `python -m pip install --upgrade pip`：升级安装工具。
5. `python -m pip install -r requirements.txt`：装齐全部依赖（版本都已锁定）。

### Windows PowerShell

```powershell
cd C:\Users\你的用户名\Desktop\xh-snowcat-learning-assistant
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

如果 PowerShell 提示不允许执行脚本，先对当前用户执行一次：

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

## 运行软件

### macOS（独立应用，推荐）

`dist/snowcat.app` 是为 Apple Silicon macOS 构建的自包含应用：运行时不需要预装 Python，也不依赖源码目录或 `.venv`。把整个 `snowcat.app` 拖到“应用程序”即可启动。

首次打开若 macOS 提示无法验证开发者，可在 Finder 中右键应用选择“打开”，确认后即可；当前构建使用本地 ad-hoc 签名，未使用 Apple Developer ID 公证。

应用仍需要单独安装并启动 Ollama；模型不会打进应用包。程序数据保存在 `~/.xh_snowcat/`，不会写入只读的 `.app` 内部。

开发模式仍可使用项目内的 `snowcat.app` 启动器或命令行：

```bash
cd /path/to/xh-snowcat-learning-assistant
.venv/bin/python main.py
```

### Windows PowerShell

```powershell
python main.py
```

（没激活虚拟环境时用 `.venv\Scripts\python.exe main.py`）

## 运行成功的表现

1. 先看到启动画面：悬浮的猫娘大头像 + 「snowcat～」粉色艺术字；
2. 出现「支持 xhangge 请帮忙点个 star 喵」弹窗；
3. 圆角的主窗口出现（默认粉色主题）；
4. 输入「什么是光合作用？」按 Enter，雪花喵开始逐字回答。

Ollama 没开也不会崩溃，会有友好的提示弹窗告诉你怎么办。

## 快速上手

1. **聊天**：随便问，左侧边栏换学习模式试试三种讲法。
2. **学习文档**：聊两轮后点「📖 学习文档喵」→ 浅浅学喵，得到一份问答集，点「💾 导出喵」存成文件。
3. **知识库**：点 📚 → 新建库 → 拖一个 pdf/txt 进去 → 绑定到当前会话 → 打勾「回答时翻知识库」→ 问文件里的内容。
4. **Agent**：⚙️ 设置 → 🤖 Agent 喵 → 选一个工作目录（建议建个空文件夹）→ 聊天区点开「🤖 Agent 喵」→ 说「在工作目录里创建一个学习计划.txt」→ 确认弹窗点同意/拒绝都试试。
5. **换模型**：⚙️ 设置 → 🧠 模型喵 → 一键下载别的本地模型，或填在线 API。

## 项目结构说明

```text
xh-snowcat-learning-assistant/
├── main.py                       # 程序入口（splash → 主窗口 → 启动检查；--selftest 自检）
├── requirements.txt              # 依赖清单（版本锁定）
├── snowcat.spec                  # PyInstaller 打包配置（Apple Silicon 独立 .app）
├── assets/                       # 图标、光标、猫娘素材
├── config/                       # 配置层：全局参数 + 全部提示词
│   ├── xhangge_settings.py       #   路径、上限、默认值、上下文/RAG 开关
│   └── xhangge_prompts.py        #   人设、学习模式、技能、Agent、RAG 模板
├── models/                       # 数据层：SQLite + 数据结构（含 snowcoding 课程表）
├── services/                     # 服务层：聊天/模型路由/Ollama/技能/知识库/Agent
│   ├── xhangge_skill_registry.py #   「/」skill 清单（内置 + 外部目录、同名覆盖、排序）
│   ├── xhangge_kb_service.py     #   知识库（解析/切块/混合检索/rerank）
│   └── xhangge_agent_service.py  #   Agent（工具、围栏、HITL）
├── agent_context/                # Agent 上下文管理（独立包）
│   ├── status.py                 #   五状态栏：时间戳/工具计数/TODO/详细错误/系统状态
│   ├── compaction.py             #   五层压缩：预算/噪声/API预留/归档摘要/全量压缩+熔断
│   └── builder.py                #   按设置开关组装 middleware
├── snowcoding/                   # 实践式代码教学模式（独立包）
│   ├── agents/  tools/  skills/  #   教学 agent / 工具 / 13 个技术栈脚手架
│   └── state.py  prompts.py      #   课程状态机 / 教学提示词
├── memory/                       # 记忆系统：短期 / 长期（每会话独立向量库）/ 知识图谱 / 加密实体记忆 / 整理
├── agent_runtime/                # Agent 运行时：档位、混合路由、领域 agent、7 个 workflow、
│                                 #   plan-and-execute、reflection、多 agent 编排、Agent State、执行轨迹
├── agent_safety/                 # max 档并发安全：租约/代次/心跳、检查点/幂等、worktree、文件锁、集成者
├── gui/                          # 界面层：只负责显示和转发事件（设置窗共九页）
├── tests/                        # 平台单元测试
└── tools/                        # 开发工具：构建、自检、回归、RAG 评测
```

分层规矩：`gui` 只显示和转发；AI 逻辑在 `services` / `agent_context` / `snowcoding`；数据在 `models`；参数和提示词在 `config`。

### 知识库检索流程（真实 RAG）

文档切块后用 bge-m3 向量化存入 ChromaDB；提问时 Chroma 向量召回 + jieba 分词的 rank_bm25 稀疏召回，RRF 融合取 top30，交给在线 rerank 模型（bge-reranker，在「⚙️ 设置 → 🧩 高级喵」配置）精排出 top10，直接拼入提示词回答。未配置 rerank 时退回本地重排，召回仍是真实向量与 BM25。

### Agent 上下文管理

五种状态栏和五层压缩都能在「🧩 高级喵」页独立开关。时间戳与系统状态写在用户消息里而非系统提示词；第 3 层「API 层微压缩」依赖服务端上下文编辑，当前的 Ollama / OpenAI 兼容模型不支持，默认关闭，开启时使用本地等效清理。

### 记忆系统

- 聊天栏「🧠 记忆喵」开关（按会话保存）：开着时每条提问先判断要不要翻记忆，需要才把相关记忆作为紧邻本轮问题的一条消息带给模型；关着时不读记忆，但后台仍会记录。「⚙️ 设置 → 🧠 记忆喵」的总开关关闭后完全不写不读。
- 短期记忆：每轮后台整理为当前目标、已确认的事实、待确认的事实。
- 长期记忆：`~/.xh_snowcat/memory_chroma/`，每个会话一个独立集合（情景 / 语义 / 程序记忆），每 6 轮、话题切换、上下文到 75%、切换或关闭会话时自动保存；记忆间用知识图谱三元组关联。经验教训跨会话共享（入库前去标识）。
- 实体记忆：`~/.xh_snowcat/entity_memory.db`，只收用户原话中逐字出现的信息，出现 2 次或明确声明才确认，冲突不覆盖；值加密存储，密钥在 macOS 钥匙串，文件权限 600。可在记忆页「🗂 管理记忆喵」查看、修改、删除。
- 上下文用量显示在工具条右侧，达到 75% 自动在后台压缩上下文并整理长期记忆；每次任务后轻量去重，每天或每周深度整理。

### Agent 档位与多 agent

- 工具条可选档位上限 low / high / max 与协作模式（自动 / 线性 / 并行 / 动态派发）。路由先用规则，再用向量匹配，最后让模型判断；简单任务始终单 agent。
- low：ReAct 或 7 个固定 workflow（写作、问答题、编程学习、日常学习、论文研读、考试复习与错题本、资料调研）；high：+ plan-and-execute（DAG 并发、动态重规划）、部分多 agent；max：+ 关键步骤评估重做、多 agent 与并发安全（租约、检查点、git worktree 隔离、集成者合并）。high / max 建议使用在线模型。
- 失败会总结成经验教训存入记忆，下次类似任务自动参考。
- 每条 Agent 回答下面有可折叠的执行轨迹卡片；「🧾 轨迹」可按会话、agent、工具、事件类型和错误筛选搜索并导出 JSON；「🗂 后台」查看后台任务与当前计划。

## 数据保存位置

程序自动创建 `~/.xh_snowcat/`（Windows 在 `C:\Users\你的用户名\.xh_snowcat\`）：

| 文件 / 目录 | 内容 |
|---|---|
| `xhangge_chat.db` | 会话、消息、知识库档案、模型配置、「/」skill 使用次数 |
| `xhangge_settings.json` | 主题、模式、工作目录、外部 skill 目录等设置 |
| `xhangge_chroma/` | 知识库向量（ChromaDB） |
| `xhangge_kb_files/` | 导入文件的**副本**（删知识库只删这里的副本） |
| `xhangge_agent_notes.md` | Agent 的自进化经验笔记 |
| `xhangge_user_avatar.png` | 你上传的圆形头像 |

这些只在本机。删除它们会丢对应数据，请先备份重要内容。

## 打包成桌面程序

macOS（原生 Apple Silicon Python 3.12，进入项目目录并安装 `requirements.txt` 后）：

```bash
.venv/bin/python tools/build_macos.py
```

脚本依次检查依赖、运行 PyInstaller、验证签名并执行冻结应用自检；成功后交付 `dist/snowcat.app`（约 335MB）。目标为当前 Apple Silicon / macOS 15.6 设备，尚未声明 Intel 或旧版系统兼容。应用包含 Python、Qt 及业务运行依赖，但不包含 Ollama 和模型。

回归检查：

```bash
.venv/bin/python -m unittest discover -s tests -v
QT_QPA_PLATFORM=offscreen .venv/bin/python main.py --selftest --selftest-output build/selftest-source.json
# 需要本机已运行 Ollama，并已安装 qwen2.5:7b 与 bge-m3
./dist/snowcat.app/Contents/MacOS/snowcat --selftest --selftest-ollama --selftest-output build/selftest-app.json
```

自检使用临时数据库、设置与知识库，不修改已有聊天记录。在线 API 需要用户自己的可用配置；自检不使用用户密钥发起付费请求。

Windows 用户可以用：

```powershell
pyinstaller --noconfirm --windowed --name snowcat --add-data "assets;assets" main.py
```

注意：打包产物仍需要用户自己安装 Ollama 和模型，模型不会打进安装包。

## 常见问题

### 1. 提示无法连接 Ollama

```bash
ollama serve
ollama list
```

没有模型就点设置里的「⬇️ 一键部署喵」，或在终端 `ollama pull qwen2.5:7b`。用知识库还需要 `bge-m3`。手动装 Ollama：Windows 在 cmd 运行 `irm https://ollama.com/install.ps1 | iex`，macOS 用 `brew install ollama`。

### 2. 在线 API 保存不上

「保存并使用」会先真实测试，失败会列出常见原因：

1. 接口地址少了结尾的 `/v1`（DeepSeek 应填 `https://api.deepseek.com/v1`）；
2. 模型名打错（DeepSeek 是 `deepseek-chat`）；
3. Key 不对或没额度。

测试不过就不会启用，本地模型继续可用，聊天不会被卡死。

### 3. 知识库检索不准 / 回答不好

- 确保已经「📎 绑定会话」把库绑到了当前会话，并在「当前会话喵」卡片打开了「🔍 回答时翻知识库」。
- 检索默认走「向量召回 + BM25 关键词 + RRF 融合 + 本地大模型重排」；想换更准的交叉编码器重排，改 `config/xhangge_settings.py` 里的 `XHANGGE_RERANK_MODE`。
- 导入新文档会自动按句子边界切块（不再硬切句子），如果之前导入过，删掉重导一次更准。

### 4. Agent 说「用户还没选工作目录」

这是安全设计：改文件、跑命令必须先在 ⚙️ 设置 → 🤖 Agent 喵 里选一个工作目录（建议专门建一个空文件夹），Agent 只能动这个目录里的东西。

### 5. 找不到 PySide6

确认在项目目录里、用的是虚拟环境的 Python，然后重装依赖：

```bash
python -m pip install -r requirements.txt
```

### 6. 双击源码文件打不开

不要双击 `.py` 文件。macOS 双击项目里的 `snowcat.app`，或按「运行软件」一节的命令行方式启动，报错信息才看得见。

### 7. 第一次回答慢 / 知识库导入慢

首次运行 Ollama 要把模型加载进内存；知识库导入要把文档切块并向量化（本地 bge-m3 逐批跑），大文件等一会儿是正常的。Ollama 和模型状态只在启动时、切换模型时各探测一次，设置窗直接读缓存，不会每次打开都卡一下。

## 开源协议

本项目使用 MIT License。你可以自由使用、修改和再发布，但请保留原作者的版权声明。

## 作者

Made by xhangge 💖

觉得雪花喵可爱的话，去 GitHub 仓库点一颗小星星喵 🌟
