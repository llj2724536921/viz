# CG·Viz — CodeGraph 知识图谱可视化与项目智能工作台

CG·Viz 是一个本地运行的代码知识图谱可视化中心。它以 CodeGraph 索引为数据底座，把代码结构、调用关系、项目架构、数据模型、Git 历史、AI 注解和学习路径组织成可交互的视图，帮助开发者快速理解一个陌生或复杂的代码库。

后台使用 **Python 标准库** 实现，前端是单页 HTML + 原生 JavaScript，不依赖 npm、Web 框架或第三方 Python 包。

## 功能概览

### 知识图谱

- 按名称 / 文件 / 注释检索函数、方法、类、接口和路由；
- 节点详情：签名、作用、输入参数、返回值、内部变量、依赖、副作用、校验规则、调用者、被调用者和源码；
- 节点知识卡片、浮动 AI 问答、长期记忆和节点引用；
- 子图展开、节点定位、源码弹窗和全屏源码查看。

### 架构概览

- C4 风格组件视图；
- 按技术能力 / 业务边界聚合组件，例如 RAG、Embedding、Agent、知识库、API 接口层、数据访问、前端页面等；
- 前端 / 后端分层展示；
- 真实调用边、外部系统依赖、拖拽平移、滚轮缩放和 SVG / PNG 导出。

### 项目地图

- 目录职责：树状目录、彩色角色标签、阶段说明、文件类型和源码证据；
- 依赖与外部系统、入口、配置开关、中间件；
- 数据模型 ER：实体表头、PK / FK / REF、字段类型、关系基数、画布交互；
- 接口表：方法、路径、处理函数、位置、说明、入参，点击查看完整接口规格；
- API 请求规格：cURL、Headers、Path / Query / Form、Body、示例 JSON、响应示例；
- Git 考古：按标签分组的提交、文件变更和原文/修改后比对；
- 测试即说明书、热点、FAQ 和项目说明书；
- 函数档案：职责、输入输出、实现步骤、调用链、副作用、知识点、AI 解读和一键复制讲解稿。

### 流程图与思维导图

- **项目流程图**：从路由 / 请求入口展开真实调用链，回答“这条请求 / 这个功能端到端怎么跑下来”；
- **项目思维导图**：项目 → 模块 → 文件 → 符号结构树，并叠加符号间调用 / 引用关系，回答“这段代码处在什么关系网中”；
- 点击节点打开知识卡片，可查看详情、影响面、源码、流程图和思维导图；
- 路由节点支持 AI 注解、接口规格和处理函数卡片；
- AI 注解生成步骤说明和知识点，并自动进入知识地图的聚合流程。

### 知识地图

- 知识点节点图，展示先修 / 相关知识关系；
- 概念详情：一句话、为什么、本项目怎么做、常见坑、源码锚点；
- 点击知识点可定位到流程图中的锚点节点；
- AI 注解产生的新知识点会在下次打开知识地图时自动重建聚合。

### 学习中心

- 学习路径按阶段组织，展示总进度、阶段进度、已学 / 掌握状态；
- 阶段折叠展开，路径条目可点击进入学习单元卡；
- 学习单元卡：作用、输入输出、步骤、分支、副作用、关联概念、调用关系、源码证据和练习题；
- 费曼复述、SM-2 复习队列、错题本、代码题库和覆盖率看板。

### 变更账本

- 扫描 Git 工作区 / 提交 / 区间，生成语义变更集；
- 变更单元、调用者、路由、风险分和影响面；
- AI 会话归属、变更时间线、证据链、验证、快照自测和导出说明书。

## 技术栈

- Python 3.9+（当前开发环境为 Python 3.14）；
- 仅使用标准库：`http.server`、`sqlite3`、`ast`、`difflib`、`subprocess` 等；
- 前端：原生 HTML / CSS / JavaScript；
- 关系图：本地 `assets/vis-network.min.js`；
- 数据存储：CodeGraph SQLite + 项目侧车 SQLite；
- AI：可选 DeepSeek / OpenAI 兼容接口。

## 前置条件

1. **Python 3.9+**
2. **CodeGraph CLI**，并确保 `codegraph` 在 `PATH` 中可用：

```bash
codegraph --version
```

CG·Viz 本身不执行索引逻辑；它读取项目根目录下的：

```text
<project>/.codegraph/codegraph.db
```

如果项目还没有索引，添加项目时后台会自动执行：

```bash
codegraph init -y
```

## 快速开始

### Windows

双击：

```text
run_viz.bat
```

### 命令行

```bash
cd d:/codegraph/viz
python server.py
```

浏览器打开：

```text
http://127.0.0.1:8765/
```

首次使用：

1. 在首页输入目标项目的根目录路径；
2. 点击「添加项目」；
3. 等待 CodeGraph 初始化与检索索引完成；
4. 进入项目即可使用知识图谱、项目地图、流程图、知识地图和学习中心。

服务只绑定本机地址 `127.0.0.1:8765`，不会监听外网。

## AI 配置（可选）

不配置 AI 也能使用图谱、项目地图、Git 考古、学习路径等静态能力；配置后才可使用 AI 解读、过程注解、路由规格增强和代码问答。

### 方式一：`config.json`

在 CG·Viz 根目录创建 `config.json`（已被 `.gitignore` 忽略）：

```json
{
  "api_key": "sk-...",
  "base_url": "https://api.deepseek.com",
  "model": "deepseek-chat"
}
```

### 方式二：环境变量

```bash
set CODEGRAPH_VIZ_API_KEY=sk-...
set CODEGRAPH_VIZ_BASE_URL=https://api.deepseek.com
set CODEGRAPH_VIZ_MODEL=deepseek-chat
```

### 方式三：复用 Claude Code 配置

如果 `~/.claude/settings.json` 中存在：

```json
{
  "envdeepseek": {
    "ANTHROPIC_AUTH_TOKEN": "sk-...",
    "ANTHROPIC_BASE_URL": "https://api.deepseek.com"
  }
}
```

CG·Viz 会尝试复用该 Token。

> AI 调用只在用户显式点击「生成解读」「生成注解」「代码问答」等操作时发生。源码片段会发送到所配置的模型服务，请自行确认数据合规性。

## 数据与隐私

- 服务仅监听 `127.0.0.1`；
- 不加载远程 CDN，`vis-network` 为本地资源；
- 项目登记、侧车索引、AI 缓存、学习记录和变更账本保存在本地 `data/`；
- `.gitignore` 已排除：
  - `config.json`
  - `data/projects.json`
  - `data/*.idx.sqlite*`
  - `data/hooks/`
  - `server*.log`
- Git 考古、变更账本、影响面和学习复习均基于本地数据完成。

## 核心目录

```text
.
├─ server.py            # HTTP 服务、API 路由、后台任务
├─ store.py             # 项目注册表与侧车 SQLite 路径
├─ index.html           # 单页前端（图谱、项目地图、知识地图、学习中心等）
├─ search.py            # 中文检索索引与查询
├─ graph.py             # 主图谱 / 子图数据
├─ detail.py            # 节点深度解析
├─ flow.py              # 路由识别、流程图、思维导图、接口规格
├─ topics.py            # 架构、ER、配置、中间件、Git 考古、FAQ、说明书
├─ inventory.py         # 目录职责、依赖、入口、测试、热点
├─ concepts.py          # 知识注解聚合、知识点图
├─ learning.py          # 学习路径、阶段、复习
├─ learn_units.py       # 学习单元卡
├─ learn_bank.py        # 单元级代码题库
├─ learn_session.py     # 练习会话、错题本、SM-2
├─ changeledger.py      # 语义变更账本
├─ semdiff.py           # 语义 diff
├─ agents.py            # Claude / Codex / Cursor 会话适配
├─ sessionlog.py        # AI 会话归属
├─ llm.py               # DeepSeek 调用与缓存
├─ assets/              # 本地前端依赖
├─ tests/               # 单元测试
└─ data/                # 本地运行数据（不提交）
```

## 运行测试

```bash
python -m unittest discover -v
```

测试覆盖：

- CodeGraph 节点与路由解析；
- FastAPI / Flask / Django / Express / Spring 路由与中间件识别；
- ER 模型解析；
- 架构语义组件；
- 学习路径、题库和复习；
- 变更账本、AI 会话归属与验证；
- API 接口契约。

## 常见问题

### 页面空白 / 数据加载失败

1. 确认 `python server.py` 正在运行；
2. 按 `Ctrl+F5` 强制刷新；
3. 查看终端中的 `[http]` 和错误日志；
4. 确认项目存在 `.codegraph/codegraph.db` 且 `codegraph` 在 `PATH` 中。

### 添加项目后一直处于初始化 / 索引中

- 检查 CodeGraph CLI 是否可用；
- 查看后端终端输出；
- 同步 / 重新索引可在顶栏「工具」菜单中执行。

### AI 功能不可用

- 顶栏 LLM 状态显示未配置时，检查 `config.json`、环境变量或 `~/.claude/settings.json`；
- 点击 LLM 状态徽标执行连接检查；
- 不同网络环境下模型服务可能超时，重试或更换 Base URL。

### 接口表中处理函数显示未解析

- 先执行「同步索引」或「重新索引」；
- 部分动态路由 / 装饰器写法无法静态定位，可在接口规格弹窗中查看源码证据。

## 限制

- 分析基于静态代码与 CodeGraph 调用边，不覆盖运行时动态分发、跨服务调用和消息驱动链路；
- 大图有节点上限，超出后会截断；
- AI 输出为辅助理解，仍应以源码和测试为准；
- 本项目定位为本地开发辅助工具，不是生产级多用户服务。

## 贡献

1. Fork 仓库；
2. 新建分支；
3. 修改后运行 `python -m unittest discover -v`；
4. 提交 Pull Request。

## License

当前仓库未附带 License 文件；如需开源分发，请先补充明确的许可证。
