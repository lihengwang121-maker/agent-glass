# 汪汪工作台（AgentGlass）

一款运行在 Windows 10/11 上的桌面透明悬浮工作台（WebView2 + 纯 Python 后台），用于一站式查看：

- **本机 AI 用量 & 半年热力图**：自动读取本机 Codex（含 `.jsonl.zst` 压缩与归档）、WorkBuddy、ZCode、OpenCode、DeepSeek Harness、Antigravity（反重力）的 Token 消耗，支持按 Agent / 按模型切换与 26 周用量热力图。
- **订阅额度与 API 余额**：GPT / Codex、OpenCode Go、Antigravity（`agy /usage`）、DeepSeek API 余额，支持低额度预警。
- **多台 SSH 仿真服务器状态与占用识别**：延迟、CPU/内存、在线状态，自动识别远程仿真进程是自己占用还是他人占用。
- **本机临时文件与浏览器缓存清理**：预览后二次确认清理，内置安全路径白名单。

> 所有账号密钥均以 Windows DPAPI 加密保存在本机 `%LOCALAPPDATA%\QuotaGlass`，不会上传到任何第三方服务器。

---

## 一、直接运行（免配置）

1. 解压 `AgentGlass-win64.zip`，把 `AgentGlass.exe` 放到任意目录双击即可使用。
2. 需要系统已安装 Microsoft Edge WebView2 Runtime（Windows 11 默认自带，Windows 10 若缺失可从微软官网下载 Evergreen Runtime）。
3. 可在界面右上角 **设置** 中配置：透明度、深浅主题、毛玻璃质感、开机自启、API 密钥；在 SSH 卡片里添加自己的服务器与“我的关键词”。
4. 关闭窗口默认最小化到托盘；右键托盘图标可退出，或在命令行执行 `AgentGlass.exe --quit`。

> 首次运行时，未签名的 PyInstaller 单文件程序可能被 Windows Defender 提示拦截，可选择“仍要运行”，或按下方步骤从源码自行构建。

---

## 二、二次开发与自行打包

> **如果你用 AI 编程助手（Codex / Claude Code / Antigravity / Cursor 等）来部署或二次开发**：直接把解压后的源码目录交给你的 Agent，并让它按根目录的 [AGENTS.md](AGENTS.md) 执行即可，里面写好了完整的环境搭建、个性化配置、PyInstaller 打包避坑、健康自检和桌面拉起命令。

### 环境要求
- Windows 10 / 11（64 位）
- Python **3.12**（建议勾选 Add Python to PATH）

### 一键脚本（推荐）

| 脚本 | 作用 |
|---|---|
| `dev_setup.bat` | 创建 `.venv` 虚拟环境并安装 `requirements-web.txt`（网络慢时提示清华源命令） |
| `dev_run.bat` | 从源码直接启动工作台（修改前端/后端后重启即可看效果） |
| `dev_test.bat` | 运行全部单元测试（约 1 秒） |
| `build_exe.bat` | 用 PyInstaller 打包成单文件 `dist\AgentGlass.exe`，复制到任意位置即可部署 |

### 命令行方式（PowerShell）

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-web.txt

# 开发启动
.\.venv\Scripts\python.exe -X utf8 web_dashboard.py

# 运行单元测试
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_*.py"

# 打包单文件 EXE
.\.venv\Scripts\python.exe -X utf8 -m PyInstaller --noconfirm AgentGlass.spec

# 打包后健康自检（隔离预览模式，不影响正式配置）
.\dist\AgentGlass.exe --preview --web-health "$env:TEMP\agentglass_health.json"
```

---

## 三、核心目录结构（二次开发速查）

| 文件 / 目录 | 职责 |
|---|---|
| `web_assets/index.html`、`app.js`、`style.css` | WebView2 前端界面（纯原生 HTML/CSS/JS，无前端构建步骤） |
| `web_dashboard.py` | 桌面主入口、pywebview 桥接（严格命令白名单）、偏好持久化、自启 |
| `web_native.py` | Win32 原生能力：托盘图标、毛玻璃（Acrylic/Mica）、拖动/缩放、多屏 DPI |
| `web_rpc.py`、`web_backend.py` | 主窗与后台采集进程之间的私有继承管道（JSON 帧通信） |
| `headless_backend.py` | 后台采集调度、快照拼装、低额度预警、SSH 多服务器协调 |
| `token_stats.py`、`*_stats.py`、`heatmap_cache.py` | 各 AI 工具本机 Token 增量解析与 26 周热力图缓存 |
| `monitor.py`、`antigravity_quota.py` | 订阅额度、DeepSeek 余额、Antigravity ConPTY 额度读取 |
| `ssh_status_tray.py`、`collector.py`、`session_probe.py`、`server_profiles.py` | SSH 持久探针、资源流采集与多服务器配置管理 |
| `server_occupancy.py` | 远程仿真进程占用识别（可在界面“我的路径关键词”自定义匹配词） |
| `cache_cleanup.py`、`script_cleanup.py` | Temp 与未运行浏览器缓存扫描和清理 |
| `AgentGlass.spec` | PyInstaller 打包配置 |
| `tests/` | 纯 Python 单元测试（122 项，零 PySide6 依赖） |

---

## 四、给朋友的小提示

- **数据存放位置**：你的个人配置、SSH 列表、热力图缓存都会自动生成在 `%LOCALAPPDATA%\QuotaGlass`，与源码目录完全隔离。
- **服务器占用识别**：若使用 SSH 服务器占用检测，可在编辑服务器时于“我的路径关键词”里填入你自己的目录名或用户名缩写（如 `alice`）。
