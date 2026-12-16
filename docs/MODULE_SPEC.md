# 模块化扩展接入规范 (MODULE_SPEC)

个人工作台主干采用「**主壳（Host Shell）+ 可插拔子模块（Modules）**」架构。任意纯前端工具或独立后端服务，无需修改主工作台源码即可接入并支持跨端访问。

---

## 一、统一视觉 Token（浅色清新紫粉系）

开发新的纯前端模块时，推荐使用以下 CSS 变量与主工作台保持一致的视觉体验：

```css
:root {
  color-scheme: light;
  --bg: #f5f4fa;
  --bg2: #fbfaff;
  --panel: #ffffff;
  --panel2: #f8f6fd;
  --panel3: #f0edf8;
  --line: #e5e1ef;
  --line2: #cfc8e0;
  --text: #2a2340;
  --dim: #655c7a;
  --dim2: #8a819c;
  --pink: #e0447d;
  --pink2: #f0397f;
  --purple: #7a56cf;
  --violet: #6a4ae8;
  --grad: linear-gradient(135deg, #f0397f, #6a4ae8);
  --green: #159464;
  --amber: #b8791a;
  --red: #d94353;
  --shadow: 0 8px 26px rgba(72, 52, 120, .10);
  --r: 14px;
}
```

---

## 二、两种即插即用接入方式

### 方式 1：纯前端静态模块（零配置自动发现）

1. 在 `modules/` 下新建子目录，例如 `modules/my-tool/`。
2. 放入入口文件 `index.html`。
3. 可选放入 `module.json` 指定展示信息（支持图标 `pulse` / `sync` / `sparkles` / `grid` / `globe`）：
   ```json
   {
     "name": "我的工具",
     "subtitle": "一句话功能描述",
     "icon": "grid"
   }
   ```
4. 刷新主工作台页面，侧边栏「工具」区自动识别出现；执行 `--deploy-cloud` 时会一并同步到云端，主力 PC 关机也能跨端使用。

### 方式 2：本地独立后端服务（Python / Node / .NET / Go 等）

复制根目录 `modules.example.json` 为 `modules.local.json`，在 `modules` 数组中添加配置：

```json
{
  "id": "my-service",
  "name": "本地服务工具",
  "subtitle": "独立后端 · 代理接入",
  "icon": "sync",
  "type": "local-service",
  "target": "http://127.0.0.1:9000",
  "healthPath": "/api/health",
  "startCmd": "python",
  "startArgs": ["server.py"],
  "startCwd": "D:\\path\\to\\my-service",
  "autoStart": false,
  "injectTheme": true,
  "enabled": true,
  "remotePolicy": "full",
  "remoteBlockPaths": ["/api/exit"]
}
```

- `injectTheme`: 设为 `true` 时，代理层会自动为子工作台注入统一紫粉主题样式。
- `autoStart`: 设为 `true` 时，主工作台启动时会在后台静默拉起该子服务。
- `remotePolicy`: `full`（外网隧道允许完整读写）或 `readonly`（外网仅允许 `GET`）。
- `remoteBlockPaths`: 外网隧道禁止调用的敏感路径黑名单（例如关闭本地进程的 `/api/exit`）。
