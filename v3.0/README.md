# Racing Coach 3.0 · Assetto Corsa

Windows 本地赛车语音教练。单人初级支持踏板练习、起步、换挡、首次过线、出界及撞墙脱困。单人进阶支持弯前刹车提醒、历史圈和 CSV 基准、弯段分析与复盘。离线 AI 多车提供侧方、车距、旗语、碰撞和逐圈归档。

## 从源码启动

使用 Windows x64、64 位 Python 3.14（含 Tk）和 Windows PowerShell。在本目录打开 PowerShell，分别准备桌面和多车依赖。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
python -m venv '.\V2.0_多车独立验证\.venv'
& '.\V2.0_多车独立验证\.venv\Scripts\python.exe' -m pip install -r '.\V2.0_多车独立验证\requirements.txt'
.\Start_Desktop.cmd
~~~

首页展开「单人模式」后选择初级或进阶。「进阶复盘」在进阶提醒下方。语音使用本机 Windows SAPI 声线，可在客户中心选择可用声音。首次使用会在本地写入数据和日志。

单人遥测通过原版 AC 共享内存读取。游戏内字幕、单人碰撞计数和 AI 多车电台需要安装并启用提供相应接口的 CSP。程序尝试定位 AC 并部署随包的 Lua 探针。首次部署或更新后重新进入 AC。Steam 路径未识别时，可将环境变量 `V2_AC_ROOT` 设为含有 `acs.exe` 的目录。

## 测试与许可

双击 `Run_Tests.cmd` 可运行宿主、合并集成与多车三套回归，报告放在 `work/ac_regression.json`。`--suite desktop`、`--suite integration` 或 `--suite radio` 可单跑一套。环境支持原生 Tk 时可将 `ADVANCED_TK_TEST` 置为 `1`，复验桌面控件和复盘窗口。公开回归使用合成夹具，原实跑数据留在私有验收目录。

项目自有源码沿用公开 2.0 的 Apache-2.0 发布方式。openASC 和 SpotterEngineer 的改编代码保留各自的 MIT 许可和署名。游戏、CSP 和系统语音由使用者已有的运行环境提供。[Apache-2.0](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.md) · [发布核对](PUBLICATION_CHECK.md)
