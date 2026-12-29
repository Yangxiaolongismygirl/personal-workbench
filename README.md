# Personal Workbench（个人工作台）

轻量级**个人工作台主干**，集成了**多 Harness 统一中控台（Meta-Harness Hub）**、三视图待办看板、全局 AI 智能排期、Windows 半透明圆角桌面组件、三道防丢数据闸跨端同步、HTTP 反向隧道以及模块化子工作台宿主。对于同时使用多个 AI 编码客户端（Harness）的**复合 AI 使用者**，中控台提供单一统一入口向各端发送指令、切换模型、回看思维链并编排跨端协作，无需再手动反复切换客户端窗口。全部前后端代码基于 Python 3.10+ 标准库与原生 HTML/CSS/JS 构建，零第三方依赖、无需打包构建步骤；本仓库仅包含工作台核心主干及一个静态示例模块（番茄专注钟），私有外接子工作台可通过本地扩展目录或配置文件自行挂载。

<img src="docs/images/hero-board.png" width="760" alt="个人工作台四列看板主界面">

> 版本：V0.3.2 ｜ 运行环境：Windows 10 / 11（本地服务，兼容 Linux / macOS 直接运行 Python；可选安装 `pywebview` 启用半透明桌面组件），跨端浏览器访问；核心主干仅依赖 Python 3.10+ 标准库，无 Node 构建。

---

## 背景与设计取舍

把多个分散的本地效率工具与日常任务整合到一个入口时，常见做法往往面临两难：要么强绑定 Node/Vite 构建链路导致随手改一处都要重编，要么只是硬编码拼接页面导致隐私脚本和公共框架混杂、多端同步覆盖丢数据。本项目主干按“**单壳宿主 + 双模式同步 + 零依赖扩展**”做了明确取舍：

| 维度 | 传统多仓库前端方案 | 本项目主干取舍 |
| --- | --- | --- |
| 运行与构建依赖 | 需安装 npm 包并经打包构建 | **仅依赖 Python 标准库与单文件前端**，改完刷新即生效 |
| 子工具集成方式 | 代码硬耦合或逐个重做页面 | **Keep-Alive `iframe` 宿主 + 同源反代**，既有工具免改源码直接挂载 |
| 多端状态同步安全 | 后写覆盖先写，冷启动易清空云端 | **服务端三道防丢数据闸 + 前端首拉只读闸 + 40 代自动快照** |
| 隐私与私有工具隔离 | 私有配置与公共源码容易混传 | **外部独立服务与凭据全部通过 `*.local.json` 隔离**，不进公共仓库 |

同步与宿主分层职责如下：

| 组件 | 职责 | 关键文件 |
| --- | --- | --- |
| 前端主壳 | **多 Harness 统一中控台（概览页）**、三视图待办看板、全局 AI 设置、AI 分配预览与桌面组件控制、Keep-Alive 模块宿主 | [`src/工作台.html`](src/工作台.html) |
| 前端同步桥 | 首拉只读闸、本地变更节流推送、冲突判定与手动确认弹窗 | [`src/_sync.js`](src/_sync.js) |
| 本地双模式引擎 | `local`（8099 本地隔离）/ `proxy`（8088 云端代理 + 反代 + 隧道客户端 + 一键发布 + `/api/ai/*` & `/api/widget/*` & `/api/hub/*`） | [`local_server.py`](local_server.py) |
| 多 Harness 中控台服务 | 统一调度 5 端本机 Harness、项目/分组映射、富文本附件上传与消息内产物预览、Swarm 中台转接工作流执行器 | [`harness_hub_service.py`](harness_hub_service.py) |
| Harness 适配器层 | 按客户端各自公开接口/CLI 封装的独立适配器（Antigravity / WorkBuddy / DSH / WorkBuddy AI / 豆包工作） | [`harness_adapters/`](harness_adapters/) |
| 全局 AI 引擎 | 统一管理 OpenAI 兼容 / Anthropic / Gemini 协议配置、代理自动绕过与连通性测试 | [`ai_service.py`](ai_service.py) |
| 智能排期引擎 | 按 `1:1:1:1:0.5`（周一～周五）与 `2:3:3`（上午/下午/晚上）预排未分配卡片，含规则兜底 | [`todo_ai_service.py`](todo_ai_service.py) |
| 桌面悬浮组件 | Windows 10/11 原生无边框半透明圆角今日待办小组件（支持拖拽、缩放、置底/置顶与状态回写） | [`desktop_widget.py`](desktop_widget.py) |
| 云端数据与中继服务 | 唯一真相源 `state.json`、三道防丢闸、40 代快照回滚、反向隧道中继与前端热更新 | [`cloud/server.py`](cloud/server.py) |
| 模块扩展宿主 | 自动发现 `modules/*` 静态模块，以及反代挂载 `modules.local.json` 本地服务 | [`docs/MODULE_SPEC.md`](docs/MODULE_SPEC.md) |

<img src="docs/images/sync-architecture.png" width="760" alt="本地双模式、云端三道防丢闸与模块化宿主架构图">

---

## 功能

### 多 Harness 统一中控台（Meta-Harness Hub · 概览页）

#### 为什么要做这个中台（核心动机）

- **痛点**：**复合 AI 使用者**往往会同时维护多个 AI 编码客户端（Harness，如 Antigravity、WorkBuddy、DSH、WorkBuddy AI、豆包工作），按不同模型的擅长领域、速度与账号额度分工使用。过去每派发一个任务都必须**手动切换客户端窗口、重复选择项目目录与粘贴上下文**，历史会话与思维链也散落在各处，更无法让不同客户端之间自动协作。
- **价值**：有了这个中台，就能**在一个统一入口给各个 Harness 直接发送指令、实时切换模型、查看完整思维链并双向同步归档，彻底告别手动切换客户端**；还可以按各端长板并行派发任务，或者通过可视化 Swarm 工作流画板让不同 Harness 自动接力（例如「实现 → 独立审核 → `↺ 打回修改` → 复审通过」）。

「概览」页签内建了一套**由个人工作台中台统一调度与转接**的 Meta-Harness Hub：

<img src="docs/images/hub-overview.png" width="760" alt="多 Harness 统一中控台主界面">

#### 1. 五端适配器能力总览

| Harness | 接入方式 | 动态模型 / 权限读取 | 思维链与步骤回读 | 客户端侧栏 / 归档同步 |
| --- | --- | --- | --- | --- |
| **Antigravity** | 官方 `ConversationService`（`CreateConversation` / `ListConversations` / `UpdateConversation`）+ 直调 `language_server.exe agentapi send-message` | ✅ 模型档位与权限选项 | ✅ 只读 `transcript.jsonl`（含 `thinking` 与中台 `SYSTEM_MESSAGE` 还原） | ✅ 双向同步归档（注：外部非 sidecar 续接追问在 Antigravity 桌面端按 `SYSTEM_MESSAGE` 处理） |
| **WorkBuddy** | 官方内嵌 CLI (`codebuddy-lite-wb.mjs`) + `stream-json` | ✅ `models.json`（置顶标注 `✓ 直连可用`）+ `acc-product-config-v3`（标注 `需 CLI /login`） | ✅ `projects/*/*.jsonl` | ✅ 内嵌官方 Web UI 可视化授权（零 `cmd.exe` 黑窗）；自动写入 `~/.workbuddy/workbuddy.db` `sessions` 表，归档仅中台生效 |
| **DSH（DeepSeek Harness）** | 官方无头 CLI (`--profile headless --json`) + 动态 `--patch` 注入 | ✅ 动态解析 `cordis.patch.yml`（支持自定义中转 provider 与 `apiKeyEnv`） | ✅ `session.v4.jsonl.zstd` 批量解压读取 `reasoning` | ✅ 自动注册 `~/.dsh/storages/workspace.json` 工作区/分组与双向同步归档 |
| **WorkBuddy AI** | 复用 `CodeBuddyFamilyAdapter` 共享基类 | ✅ 同 WorkBuddy | ✅ `projects/*/*.jsonl` | ✅ 内嵌官方 Web UI 可视化授权（零 `cmd.exe` 黑窗）；自动写入 `~/.workbuddy-ai/workbuddy.db`，归档仅中台生效 |
| **豆包工作（DoubaoWork）** | 官方 `@bytedance/doubao-cli`（`--output-format stream-json`）+ 本地桌面端 `.sessions` 只读回读 + 可选火山方舟 Ark API / 桌面交接兜底 | ✅ `doubao model list --json` 动态枚举官方模型池（自动隐藏内部数字 ID 并校验 `--effort` 档位） | ✅ `stream-json` 实时流 + `--export` 回读与桌面端 `.sessions` | ✅ 网页弹窗高清 PNG 扫码授权（`--qr=png`，零 `cmd.exe` 黑窗），本地记录归档 |

<img src="docs/images/hub-relay-architecture.png" width="760" alt="多 Harness 中控台与中台转接（Hub-Relay）架构图">

#### 2. 单 Harness 会话体验

- **统一项目 / 分组映射**：中台创建一次分组，自动映射至 Antigravity `projectId`、CLI 工作目录 `cwd` 以及 DSH `workspace.json` 分组。
- **富文本输入与拖拽附件**：支持 `contenteditable` 富文本（加粗/斜体/代码/列表/引用）、粘贴截图与多文件拖拽上传（`POST /api/hub/attachments/upload`，单文件上限 20 MB，带 `commonpath` 越权校验）。
- **消息气泡内实时产物展示**：自动提取每轮回复生成或引用的图片、表格与代码文档，在对话气泡内直接渲染图片缩略图（`GET /api/hub/artifact-raw`）与文件卡片；点击可弹窗预览，并支持 `📂 定位文件` / `↗ 打开文件`（`POST /api/hub/artifact-open`，内置敏感配置文件与密钥文件黑名单隔离）。
- **全端统一可视化授权弹窗（零 `cmd.exe` 黑框）**：点击卡片上的 `🔑 首次授权` / `🔑 授权连接` 即可在网页弹窗内完成全部授权——**豆包工作**渲染官方原生 PNG 二维码（`--qr=png`）、**WorkBuddy / WorkBuddy AI** 内嵌官方 Web UI 授权页（关闭弹窗自动停止临时服务并释放端口）、**Antigravity** 提供可视化连接与桥接状态面板。
- **对话输入框内实时切模型**：单 Harness 聊天底部提供 `#hubCompModel` 模型下拉框（`POST /api/hub/tasks/model`），切换即持久化并在下次发送时生效。
- **信息降噪与交互细节**：连续工具步骤自动聚合成 Turn 卡片、过滤内部噪声工具、支持 Markdown 正文渲染、气泡状态徽章统一靠右对齐、格式化本地时间戳、发送后立即清空输入框；切页或后台刷新自动保持滚动位置；已归档任务仅在「已归档」页签下显示。

#### 3. 跨 Harness Swarm 协作与中台转接协议（Hub-Relay）

各客户端内置的团队通信工具互相隔离，因此本项目采用**中台统一转接（Hub-Relay）架构**：

<img src="docs/images/hub-swarm-canvas.png" width="760" alt="跨 Harness Swarm 可视化协作工作流画板">

- **可视化协作画板**：支持 `A` 设定总目标 → `B` 配置多角色花名册（独立 Harness / 模型 / 模式 / 权限 / 子代理开关）→ `C` 拖拽节点、磁吸连线、缩放画板（支持 `Ctrl+滚轮`）、双击删线、人工确认门禁（`gate`）与 **`↺ 打回修改` 受控回环**（可设最大轮数，超限转人工）；画板操作保持滚动位置不回顶。
- **中台转接协议与 `[转接@角色名]`**：中台自动为每个角色注入协作协议、全员花名册与专属入站收件箱（`inbox`），并在正文出现 `[转接@角色名]` 时自动续接唤醒目标角色原会话（带 `relay_only_nodes` 防重复扇出与单对上限 2 次防死循环）。
- **多分支汇聚与多轮追问**：未完成分支存在时延后 `end` 节点，全部结束后由 `@coordinator` 输出真实汇总；追问时输入 `@角色名` / `@handle` 定向派发给对应角色，不带 `@` 则发起新一轮完整协作；遇到 DSH 桌面端打开同一会话导致的写锁（`active write handle`）时，自动续建新会话并提示，确保协作不中断。

#### 4. 本地直连配置与凭据隔离

点击顶栏 `主 AI` 按钮打开配置弹窗（`GET/POST /api/hub/config`，含防浏览器自动填充保护）：
- **Antigravity**：配置 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`（仅走官方环境变量或用户主动填写的配置，绝不隐式读取其他进程内存）。
- **DSH Headless**：可选填写 `customApiKey`（自动注入到 `cordis.patch.yml` 中 `llm-pi-ai` 声明的 `apiKeyEnv` 环境变量）或 `deepseekApiKey`。
- **豆包工作（DoubaoWork）**：默认通过 `@bytedance/doubao-cli` 网页弹窗扫码直连官方账号额度（免 Key）；另可选填火山方舟 `ARK_API_KEY`、`ARK_BASE_URL` 与模型/接入点 ID（如 `ep-...`）以走方舟推理接入点。
- 所有中台凭据与状态保存在已加入 `.gitignore` 的 `harness_hub_config.json`、`harness_hub_state.json` 与 `hub_uploads/` 中，绝不上传至代码仓库。

---

### 概览与三视图待办看板

工作台核心围绕同一份卡片数据进行三视角切换，支持跨栏拖拽流转、右侧抽屉详情编辑、个人事项绿色高亮与每日重复任务：

<img src="docs/images/week-view.png" width="720" alt="本周跨天待办视图">

| 视图 / 功能 | 说明与落点规则 |
| --- | --- |
| **概览 (`dash`)** | 汇总今日聚焦、各状态分布、进度与快捷入口 |
| **待办 · 全部** | 按 `未开始` / `进行中` / `已暂停` / `已完成` 四列管理全量卡片，支持列内排序与批量移动 |
| **待办 · 本周** | 按 `未开始`、`待机` 与 `周一` ～ `周五` 分栏排期，支持多日跨天卡片、周末与每周推进；标记为「待机」的卡片等待前置条件到位，不进入今日视图与 AI 自动排期 |
| **待办 · 今日** | 按 `未安排` / `上午` / `下午` / `晚上` / `下班后` 时段精细调度；支持 `每天` 重复与个人事项标识 |
| **✦ 全局 AI 引擎** | 顶栏 `✦ AI` 入口统一配置 OpenAI 兼容 / Claude / Gemini 接口、Token 上限、温度、视觉与代理策略，支持一键连通测试（配置存放在本地 `global_ai_config.json`，已加入 `.gitignore`） |
| **✦ AI 智能周工作分配** | 工具栏一键预排尚未排齐日期或时段的非待机卡片：周一～周五目标比例 `1:1:1:1:0.5`，日内上午/下午/晚上 `2:3:3`，「下班后」仅分配给「个人事项」；提供分布条预览、逐项勾选/下拉微调与应用后一键撤回；未配置 AI 时自动回退至确定性规则引擎 |
| **🖥 半透明桌面组件** | 可选开启的 Windows 今日待办悬浮窗（[`desktop_widget.py`](desktop_widget.py)，依赖 `pywebview`）：实时展示今日上午/下午/晚上/下班后安排，支持直接调整任务状态并回写主工作台、预设/自定义底色、透明度、贴桌面底层/始终置顶、原生拖拽与缩放，并自动保存位置尺寸（`desktop_widget_config.json` 已加入 `.gitignore`） |
| **导入导出与快捷操作** | 支持全量 JSON 备份导出/导入、`clearCards` 二次确认清空，以及快捷键操作 |

常用快捷键：`N` 新建卡片（看板视图下）、`/` 聚焦顶部搜索框、`Esc` 依次关闭模块弹窗 / 右键菜单 / 编辑抽屉。

### 跨端同步与三道防丢数据闸

普通跨端同步最怕两类事故：**新打开一台空白设备把云端清空**，或者**休眠唤醒的旧标签页覆盖最新数据**。[`cloud/server.py`](cloud/server.py) 与本地 `local` 模式共同实现了一致的防丢闸机制（除强制 `force` 显式确认外全部拦截）：

| 防线 | 触发条件 | 服务端响应 / 行为 |
| --- | --- | --- |
| **前端首拉只读闸** | 新标签页或未完成云端首次 `GET /api/state` 同步前 | 在 [`src/_sync.js`](src/_sync.js) 中锁定本地自动 `push`，防止空白 `localStorage` 误推云端 |
| **闸一：乐观锁版本冲突拦截** | 提交的 `baseRev` 或 `baseHash` 与服务端当前版本不一致 | 返回 `409` (`error: "stale"`) 与云端当前快照，提示冲突并交由用户选择拉取或强推 |
| **闸二：防清空保护** | 云端当前卡片数 `> 0`，本次推送卡片数为 `0` 且未带 `clearIntent` | 返回 `409` (`guard: "empty"`) 直接拒收，阻止误清空 |
| **闸三：防断崖式骤降保护** | 云端卡片数 `>= 5`，本次减少 `>= 5` 张且缩水比例 `>= 40%` | 返回 `409` (`guard: "shrink"`) 拦截异常批量丢失 |

每次有效写入前，服务端都会原子写入快照到 `backup/auto/`（本地隔离模式为 `dev_data/backup/auto/`），默认滚动保留 **40 代**历史记录，可随时通过 `/api/backups` 查看并在异常时调用 `/api/restore` 回滚。

### 模块化子工作台宿主

主界面侧边栏的「工具」区内置一套通用的模块宿主协议，点击即可在主舞台切换，每个模块使用独立且保活（Keep-Alive）的 `iframe` 容器：

<img src="docs/images/modular-plugin.png" width="720" alt="模块化宿主内嵌番茄专注钟示例">

- 顶部模块工具栏实时显示子服务在线状态，并提供 **刷新**、**新窗口打开** 以及在离线可拉起时一键 **启动本地服务**。
- 仓库内附带一个纯前端静态示例模块 [`modules/demo-pomodoro`](modules/demo-pomodoro/index.html)（番茄专注钟，支持 25m / 45m / 5m 切换、倒计时进度与本地完成统计），用于演示自动发现与统一紫粉系界面风格。

两种扩展接入模式对比：

| 模式 (`type`) | 发现与配置位置 | 代理与同步机制 | 适用场景 |
| --- | --- | --- | --- |
| `static-app` | `modules/<id>/module.json` + `index.html` | 本地与云端均自动扫描挂载，随 `--deploy-cloud` 一并同步到云端 | 计算器、表单配置器、番茄钟等纯前端小工具 |
| `local-service` | 登记到根目录 `modules.local.json` | 经 `/m/<id>/*` 同源反代（自动改写子页绝对路径、支持 `injectTheme` 注入统一主题），外网通过云端反向隧道穿透 | 依赖本机磁盘、数据库或桌面环境的 Python / Node / Go 独立工具 |

### 界面主题、快捷入口与运维脚本

- 统一采用浅紫/粉紫渐变与高对比度卡片排版，右上角支持一键切换浅色/深色模式。
- 侧边栏支持折叠收起；左下角头像点击即可更换，仅保存在浏览器本地 `localStorage` 中，不会上传云端。
- 自带三维四芒星应用图标 [`工作台图标.ico`](工作台图标.ico) 与网页图标 [`src/favicon.ico`](src/favicon.ico)，搭配 [`启动本地工作台(无黑框).vbs`](启动本地工作台(无黑框).vbs) 可创建无控制台窗口的常驻桌面快捷方式。
- 提供 [`一键备份云端数据.bat`](一键备份云端数据.bat)（拉取云端 `state.json` 归档至 `cloud_backups/`）与 [`发布前端到云端.bat`](发布前端到云端.bat)（Base64 校验发布前端资源，绝不覆盖云端数据）。

---

## 安装与使用

### 运行前置条件

| 使用方式 | 必需环境 | 说明 |
| --- | --- | --- |
| **本地隔离体验 / 本地服务** | Python 3.10+ | Windows / macOS / Linux 均可直接运行，无需安装第三方 pip 包 |
| **跨端同步与反向隧道** | 一台可访问的 Python 主机 | 运行 [`cloud/server.py`](cloud/server.py)，可部署在云服务器或内网持久化容器 |
| **Windows 快捷启动脚本** | Windows 10 / 11 | 仓库根目录提供开箱即用的 `.bat` 与 `.vbs` 脚本（其他系统用命令行直接运行 `.py`） |

### 1. 本地隔离模式（推荐首次体验）

双击 [`启动本地开发(隔离数据).bat`](启动本地开发(隔离数据).bat)，或在命令行运行：

```bash
python local_server.py --mode local --port 8099 --open
```

访问 `http://127.0.0.1:8099/` 即可使用全套看板与示例模块。所有数据仅保存在根目录 `dev_data/state.json`，完全不连接云端，可放心调试或重置。

### 2. 部署云端数据与中继服务

详细步骤见 [`cloud/部署说明.md`](cloud/部署说明.md)，核心只需三步：

1. 将 [`cloud/server.py`](cloud/server.py)、[`src/工作台.html`](src/工作台.html)、[`src/_sync.js`](src/_sync.js)、图标及可选的 `modules/` 放入服务器目录。
2. 复制 [`cloud/cloud_tokens.example.json`](cloud/cloud_tokens.example.json) 为 `cloud/cloud_tokens.json`，填入随机生成的 `tunnel_token` 与 `deploy_token`（也可通过环境变量 `WB_TUNNEL_TOKEN` / `WB_DEPLOY_TOKEN` 注入）。
3. 启动服务并通过健康检查验证：

```bash
PORT=3000 python3 server.py
curl -s http://127.0.0.1:3000/api/health
```

### 3. 本地代理直连云端与常驻后台

1. 复制根目录 [`config.example.json`](config.example.json) 为 `config.local.json`。
2. 填入 `cloud_url`、以及与云端一致的 `tunnel_token`、`deploy_token`。
3. 双击 [`启动本地工作台(直连云端).bat`](启动本地工作台(直连云端).bat)（默认监听 `http://127.0.0.1:8088/`）或 [`启动本地工作台(无黑框).vbs`](启动本地工作台(无黑框).vbs) 在后台静默启动：

```bash
python local_server.py --mode proxy --port 8088 --open
```

### 4. 日常发布、备份与停止

- **热更新云端前端**：双击 [`发布前端到云端.bat`](发布前端到云端.bat) 或执行 `python local_server.py --deploy-cloud`（自动先备份云端 `state.json`，再经 `X-Deploy-Token` 更新前端与静态模块）。
- **备份云端状态**：双击 [`一键备份云端数据.bat`](一键备份云端数据.bat) 或执行 `python local_server.py --backup-cloud`。
- **停止后台服务**：双击 [`停止本地工作台.bat`](停止本地工作台.bat) 或执行 `python local_server.py --stop`。

---

## 扩展接入指南

> 本仓库仅发布核心主干及一个静态番茄钟示例；私有或业务相关的外接工作台请放置在本地独立目录，并通过 `.gitignore` 忽略的 `modules.local.json` 挂载，避免将私有逻辑带入公共仓库。

**接入纯前端静态模块**：在 `modules/<模块id>/` 下创建 `module.json` 与 `index.html`，刷新工作台即可在侧边栏看到：

```json
{
  "name": "我的静态工具",
  "subtitle": "零配置自动发现",
  "icon": "grid"
}
```

**接入本地独立服务**：复制 [`modules.example.json`](modules.example.json) 为 `modules.local.json` 并配置目标地址与安全策略：

```json
{
  "modules": [
    {
      "id": "my-local-tool",
      "name": "示例本地服务模块",
      "subtitle": "本地独立后端服务 · 代理挂载",
      "icon": "grid",
      "type": "local-service",
      "target": "http://127.0.0.1:9000",
      "healthPath": "/api/health",
      "autoStart": false,
      "injectTheme": true,
      "enabled": true,
      "remotePolicy": "full",
      "remoteBlockPaths": ["/api/exit"]
    }
  ]
}
```

完整 CSS 变量与代理路径改写细节请查阅 [`docs/MODULE_SPEC.md`](docs/MODULE_SPEC.md) 与 [`modules/README.md`](modules/README.md)。

---

## 故障排查

| 现象 | 处理 |
| --- | --- |
| 启动提示端口 `8088` 或 `8099` 被占用 | 先运行 [`停止本地工作台.bat`](停止本地工作台.bat)（或 `--stop`），或通过 `--port` 指定空闲端口 |
| 页面右上角显示「离线」或无法拉取状态 | 检查 `config.local.json` 中 `cloud_url` 是否可达；仅本地使用请改用 `--mode local` |
| 推送时弹出 `409`（版本过期 / 防丢闸拦截） | 确认是否为另一端已更新或误删卡片；优先点击拉取云端合并，确定覆盖再使用强推或回滚 `/api/backups` |
| 子模块在宿主 `iframe` 中接口 404 | 确认子页面使用相对路径或通过 `/m/<id>/` 访问；`local-service` 会自动改写常见 `/api/` 绝对路径 |
| 执行 `--deploy-cloud` 返回 `403` | 核对本机 `config.local.json` 的 `deploy_token` 与云端 `cloud/cloud_tokens.json`（或环境变量 `WB_DEPLOY_TOKEN`）是否一致 |
| 使用 `.vbs` 无黑框启动后没有弹出界面 | 查看根目录 `logs/` 下的运行日志确认错误原因，或先用 `--mode proxy` 带控制台启动一次排查 |

---

## 已知限制

1. 鉴权模型面向个人单用户场景：云端通过随机口令（`tunnel_token` / `deploy_token`）区分控制面权限，暂未实现多租户账号与 RBAC 细粒度权限隔离。
2. `local-service` 类型的外接子工作台依赖主力 PC 开机并保持 `local_server.py --mode proxy` 在线；主机关机时手机端仅可访问待办看板及 `static-app` 纯前端模块。
3. 多端并发修改采用“乐观锁 + 防丢闸”策略而非字段级 CRDT 自动合并；极端并发下需手动选择拉取最新或覆盖，依赖 40 代快照兜底。
4. 快捷启动批处理（`.bat` / `.vbs`）针对 Windows 环境编写；Linux 与 macOS 用户请直接通过命令行调用 `python3 local_server.py`。

---

## 版本更新记录（V0.3.2 vs V0.3）

自 `V0.3` 以来，工作台主干新增并完善了以下核心能力：

1. **新增第 5 端：豆包工作（[`harness_adapters/doubaowork_adapter.py`](harness_adapters/doubaowork_adapter.py)）**
   - 官方接入 `@bytedance/doubao-cli`（`--output-format stream-json`），支持动态枚举官方模型池（自动隐藏内部数字 ID 并校验 `--effort` 档位）、实时流式回复解析与 `--export` 回读。
   - 保留本地桌面端 `.sessions` 只读回读、可选火山方舟 Ark API 直连以及桌面交接兜底。
2. **全端统一可视化授权弹窗（零 `cmd.exe` 黑框）**
   - **豆包工作**：原生 PNG 二维码弹窗扫码授权（`--qr=png` + 状态轮询）。
   - **WorkBuddy / WorkBuddy AI**：静默启动 `codebuddy --serve` 并内嵌官方 Web UI 授权页，关闭弹窗自动停止临时进程释放端口。
   - **Antigravity**：可视化连接与 Sidecar 桥接状态弹窗，支持快速唤醒、重探测与脱敏绑定。
3. **消息气泡内实时产物预览与本地定位**
   - 自动提取本轮回复关联的图片与文件，在气泡内渲染图片缩略图（`/api/hub/artifact-raw`）与文件卡片；预览弹窗新增 `📂 定位文件` / `↗ 打开文件`（`/api/hub/artifact-open`），内置敏感配置与密钥文件黑名单隔离。

---

## 版本更新记录（V0.3 vs V0.2）

自 `V0.2`（`98da87c`）以来，工作台主干新增并完善了**多 Harness 统一中控台（Meta-Harness Hub）**：

1. **新增四端 Harness 适配架构（[`harness_hub_service.py`](harness_hub_service.py)、[`harness_adapters/`](harness_adapters/)）**
   - 原生接入 **Antigravity**（`ConversationService` + 直调 `language_server.exe agentapi`，绕过 Windows `.bat` 多行换行截断并还原 `SYSTEM_MESSAGE` 用户气泡）、**WorkBuddy**、**DSH（DeepSeek Harness）** 与 **WorkBuddy AI**。
   - WorkBuddy / WorkBuddy AI CLI 会话自动同步写入各自 `workbuddy.db` `sessions` 表，桌面侧栏立即可见；`models.json` 自定义直连模型置顶标注 `✓ 直连可用`，云端模型标注 `需 CLI /login`；DSH 会话自动注册进 `~/.dsh/storages/workspace.json` 分组，并动态解析 `cordis.patch.yml` 中的自定义 provider 与 `apiKeyEnv`（支持 `DSH_INSTALL_DIR` 自动探测路径）。
2. **新增单 Harness 现代交互与富文本体验（[`src/工作台.html`](src/工作台.html)、[`local_server.py`](local_server.py)）**
   - 新增富文本输入框、粘贴截图与拖拽文件/图片上传（`/api/hub/attachments/upload`、`GET /api/hub/attachments/<rel>`）、对话输入框内实时切换模型（`POST /api/hub/tasks/model`）。
   - 支持轮次聚合、内部工具噪声过滤、Markdown 渲染、时间戳格式化、气泡状态徽章右对齐、发送后立即清空输入框、保持滚动位置不跳顶，以及已归档任务仅在「已归档」页签下显示。
3. **新增跨 Harness Swarm 协作与中台统一转接协议（Hub-Relay）**
   - 内置可视化协作工作流画板（拖拽节点、磁吸连线、缩放、双击删线、人工门禁与 `↺ 打回修改` 受控回环，操作不回顶）。
   - 落地中台统一转接协议与 `[转接@角色名]` 回传机制、多分支安全汇聚真实汇总、`@角色名` 定向追问与全局多轮追问；自动识别 DSH 会话独占写锁（`active write handle`）并续建新会话回退。
4. **主 AI 配置弹窗与安全隔离优化**
   - 新增轻量 `GET /api/hub/config`（避免等待四端全量探测），为敏感输入框加上防浏览器自动填充保护；新增 `/api/hub/*` 反向隧道透传；`.gitignore` 新增排除 `harness_hub_config.json`、`harness_hub_state.json`、`hub_uploads/`。

---

## 版本更新记录（V0.2 vs V0.1）

自 `V0.1`（`7f7e038`）以来，工作台主干新增并修复了以下核心能力：

1. **新增全局 AI 服务层（[`ai_service.py`](ai_service.py)）**
   - 支持 OpenAI 兼容协议、Anthropic Claude、Google Gemini 三类协议配置。
   - 顶栏新增 `✦ AI` 入口与配置弹窗（`GET/POST /api/ai/config`、`POST /api/ai/test`），支持 API Key 脱敏回显、留空不覆盖与一键连通性测试。
   - 支持自动绕过内网地址代理，凭据保存于 `.gitignore` 忽略的 `global_ai_config.json`。
2. **新增待办「待机」状态（[`src/工作台.html`](src/工作台.html)）**
   - 卡片「本周安排」与本周视图新增 `待机` 选项与独立虚线分栏，用于标记“已发出/待前置条件到位再启动”的任务。
   - 标记为 `待机` 的卡片自动显示 `⏸ 待机` 徽标，不进入「今日」视图、桌面组件以及 AI 自动排期队列；支持拖拽进出 `待机` 栏或点击 `×` 取消。
3. **新增 AI 智能周工作分配（[`todo_ai_service.py`](todo_ai_service.py)）**
   - 待办看板工具栏新增 `✦ AI 分配` 与 `↩ 撤回分配` 按钮（`POST /api/ai/schedule`）。
   - 严格遵循四条调度规则：仅处理未排齐日期或时段的非待机卡片；「下班后」仅允许「个人事项」；周一～周五比例约 `1:1:1:1:0.5`；日内上午/下午/晚上约 `2:3:3`。
   - 提供分布柱状图实时预览、逐张勾选与下拉框内联微调、应用后一键撤回；未配置 AI Key 时自动切换规则引擎兜底。
4. **新增 Windows 半透明圆角桌面组件（[`desktop_widget.py`](desktop_widget.py)）**
   - 待办工具栏与设置菜单新增 `桌面组件` 开关与外观定制弹窗（`GET /api/widget/status`、`GET /api/widget/config`、`GET /api/widget/today`、`POST /api/widget/start|stop|config|card-status`）。
   - 支持预设/自定义底色、30%–100% 透明度、贴桌面底层/始终置顶、是否显示已完成项；主服务 `--stop` 时同步关闭组件，开启过组件时随主服务启动自动恢复。
   - 修复 WinForms `ShowInTaskbar` 触发 `RecreateHandle()` 导致的 WebView2 白屏问题，改为 `WS_EX_TOOLWINDOW` + 原生 Win32 拖拽/缩放，并在 Windows 10 上通过 `shadow=False` + `CreateRoundRectRgn`/`SetWindowRgn` 消除圆角直角边。
5. **代理与稳定性修复（[`local_server.py`](local_server.py)）**
   - 新增 `do_DELETE` 方法以支持子模块 `/m/<id>/*` 的 `DELETE` 请求透传。
   - 修复 `HTTP/1.1` 长连接下部分 `do_POST` 路由（`/api/local-shutdown`、`/api/modules/<id>/start`、`/api/widget/start`、`/api/widget/stop`）未读取请求体导致后续请求解析成 `501 Unsupported method ('{}GET')` 的问题。
   - `.gitignore` 新增排除 `global_ai_config.json` 与 `desktop_widget_config.json`。

---

## 隐私与数据

- **零遥测、零外联上报**：除用户自行配置的 `cloud_url` 及主动启用的 AI 接口外，本地服务与前端页面不向任何第三方域名发起请求。
- **本地优先与凭据隔离**：待办数据保存在本地 `dev_data/state.json` 或由用户自主部署的云端 `state.json`；自定义头像仅存放在当前浏览器的 `localStorage` 中。
- **仓库清洁边界**：`.gitignore` 已默认排除 `config.local.json`、`modules.local.json`、`global_ai_config.json`、`desktop_widget_config.json`、`harness_hub_config.json`、`harness_hub_state.json`、`hub_uploads/`、`cloud/cloud_tokens.json`、`dev_data/`、`cloud_backups/`、`logs/` 与 `backup/`。

---

## 免责声明

本项目按“现状（AS-IS）”提供，不对跨公网部署时的网络安全配置或个人数据损毁承担直接或间接责任；正式同步重要日程前，建议定期通过 `--backup-cloud` 或导出 JSON 留存本地副本。

---

## 许可证

[MITNC-1.0（MIT + NO CLAUDE）](LICENSE)（`LicenseRef-MITNC-1.0`，源码可用许可证）。除明确排除的 Anthropic 及其关联方与 Claude 相关系统外，其余所有个人与组织均享有与 MIT 相同的免费使用、复制、修改、合并、发布、分发、再许可及商用权利，需保留版权声明与完整许可声明。

---

<sub>English summary: Personal Workbench V0.3.2 is a lightweight personal productivity host built with Python standard library and vanilla HTML/CSS/JS. Built for power users who juggle multiple AI coding harnesses, its Meta-Harness Hub provides one unified command center to dispatch instructions across 5 harnesses (Antigravity, WorkBuddy, DSH, WorkBuddy AI, and DoubaoWork via `@bytedance/doubao-cli`) without manually switching windows—featuring unified zero-cmd visual authorization modals (PNG QR / embedded Web UI / Antigravity bridge panel), inline message artifacts with thumbnails and reveal/open actions, inline model switching, thinking chain inspection, and Hub-Relay Swarm workflows—alongside a 3-view Kanban board with a Standby lane, a unified Global AI engine, AI weekly task scheduling with preview/undo, an optional translucent rounded Windows desktop widget, 3-gate data-loss-protected cross-device sync with 40 rolling snapshots, a reverse HTTP tunnel, and a Keep-Alive iframe host for modular sub-workbenches.</sub>
