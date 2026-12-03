# Racing Coach 2.0 · Assetto Corsa

Windows 本地赛车语音教练。单人模式支持初级和进阶提醒、刹车指导和个人圈速复盘。离线 AI 多车竞赛提供侧方来车、差距、碰撞、旗语等比赛电台播报，以及玩家和同场对手的圈速归档与曲线对比。

## 从源码启动

使用 Windows x64、64 位 Python 3.14（含 Tk）及 Windows PowerShell。在本目录打开 PowerShell。桌面教练和多车电台各自使用一个虚拟环境。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

python -m venv ".\V2.0_多车独立验证\.venv"
& ".\V2.0_多车独立验证\.venv\Scripts\python.exe" -m pip install -r ".\V2.0_多车独立验证\requirements.txt"

.\Start_Desktop.cmd
```

单人模式使用 Assetto Corsa 共享内存。进入驾驶会话后，勾选「单人模式」，再选「初级提醒」或「进阶提醒」。多车模式使用 CSP。先在自己的游戏中安装并启用兼容的 CSP，再勾选「AI多车竞赛」。程序会定位 AC，并在游戏的 `apps/lua/V2LuaProbe` 目录部署随源码提供的插件。首次部署或更新后，重新进入游戏，选择离线 AI 比赛。如果 Steam 安装位置未被识别，可将环境变量 `V2_AC_ROOT` 设为包含 `acs.exe` 的目录。

在客户中心选择本机可用的 SAPI 声线。多车提示词可在首页「语音提示词修改」中编辑并应用，下次开启电台生效。「恢复默认」使用仓库内的通用中文模板。语音模型、适配器二进制、游戏录音、门店定制文案和客户实跑数据均不随源码发布。首次运行会生成自己的客户数据、比赛记录和日志。

## 开发与验证

桌面入口为 `desktop_app.py`，多车子进程入口为 `V2.0_多车独立验证/viewer_start.py`。修改播报触发条件看 `v2_rules.py`，修改语音队列和字幕时序看 `v2_radio.py`。游戏端采集代码位于 `V2LuaProbe/V2LuaProbe.lua`。三个路径均在多车目录下。

双击 `Run_Tests.cmd` 会分别使用两个环境运行桌面和多车回归，汇总报告位于 `work/ac_regression.json`。要单独运行多车自检，可在仓库根目录执行以下命令。

```powershell
Push-Location ".\V2.0_多车独立验证"
try {
    .\.venv\Scripts\python.exe -B -X utf8 -m unittest 自检 自检_多车规则 自检_后台插件 自检_对手复盘 自检_提示词 自检_圈况
} finally {
    Pop-Location
}
```

本版交付范围为可继续开发的源码。使用个人电脑实跑后，提交改动前请检查 `data/`、`logs/` 和多车目录的 `测试结果/` 均已排除。

项目自有源码沿用 Apache-2.0。侧方判断模块保留原作者的 MIT 许可。[Apache-2.0 全文](LICENSE) · [第三方许可与范围](THIRD_PARTY_NOTICES.md) · [发布核对记录](PUBLICATION_CHECK.md)
