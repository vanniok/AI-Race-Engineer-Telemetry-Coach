# Racing Coach

## 最新版本 · Racing Coach 3.0

适用于 Windows 上的 Assetto Corsa。3.0 增加单人初级的首次过线、撞墙安抚与脱困提醒，以及支持历史圈和 CSV 基准的进阶复盘。离线 AI 多车电台和同场对手复盘继续提供。游戏内字幕、碰撞识别和多车电台需兼容的 Custom Shaders Patch（CSP）。

**[开始使用 3.0](v3.0/README.md)** · [3.0 源码](v3.0/) · [v3.0.0 Release](https://github.com/vanniok/AI-Race-Engineer-Telemetry-Coach/releases/tag/v3.0.0)

## Racing Coach 2.0

适用于 Windows 上的 Assetto Corsa。支持单人教练、离线 AI 多车竞赛电台，以及玩家与同场对手的圈速复盘。多车模式需要安装并启用 Custom Shaders Patch（CSP）。

**[开始使用 2.0](v2.0/README.md)** · [2.0 源码](v2.0/)

## Racing Coach 1.0

Windows 本地赛车遥测教练，支持 Assetto Corsa 与 iRacing。提供客户档案、有效圈记录、参考圈、刹车提示、赛后复盘、CSV、遥测曲线、Windows SAPI 语音及顶部字幕。

### 运行

在 Windows 安装 Python 3.14，进入本目录执行：

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B desktop_app.py
```

首次安装后可双击 Start_Desktop.cmd。默认游戏为 AC。真实遥测需要在玩家电脑安装并运行对应游戏。声线来自用户有权使用的 Windows SAPI 声音；中文朗读需要可用的中文声线。

公开版不附带、下载或临时注册第三方离线声线适配器、Microsoft Speech SDK、ONNX Runtime DLL 或微软模型，不提供这些模型的导入功能。安装声线请通过合法授权的系统渠道。原本地版与公开版的启动/声线分发范围不同，遥测和刹车业务规则保持一致。

### 测试和构建

双击 Run_Tests.cmd，或运行 `.venv/Scripts/python.exe -B tools/run_tests.py`。测试使用临时副本和合成数据，不读取客户库，不连接游戏、不播放音频；完整结果见 PUBLICATION_CHECK.md。依赖/权限导致的跳过不能视为已实测。

构建：先在本虚拟环境安装 requirements-build.txt，再运行 `.venv/Scripts/python.exe -B tools/build_public.py`。只生成 Windows 系统语音版；依赖许可证随构建收集。此源码交付未重新验收完整 EXE 或真实游戏发声。

### 许可与继续使用

Copyright 2026 vanniok。本项目自有代码采用 [Apache License 2.0](LICENSE)。允许他人使用、修改和商业分发，也不妨碍版权所有者继续修改、组合或商业使用自己拥有版权的代码。Apache 2.0 是非独占许可，不赋予对他人已获授权版本的随意撤销权，也不赋予对他人独立新增代码的所有权。

依赖保留各自许可，见 THIRD_PARTY_NOTICES.md。Apache 2.0 不替代第三方软件、模型、游戏接口、专利和商标的授权。项目未获游戏厂商、微软或 Apache 软件基金会的官方背书。不提供“永不被起诉”或无侵权的保证。
