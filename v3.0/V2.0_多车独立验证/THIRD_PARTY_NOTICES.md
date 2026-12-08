# 多车电台第三方组件

项目自有代码的授权见[根目录 Apache License 2.0](../LICENSE)。下列组件适用各自的许可证。

| 组件 | 本目录如何使用 | 来源和许可证 |
| --- | --- | --- |
| SpotterEngineer 的 `proximity.lua` | 随源码提供并排检测模块。本项目修改了横向距离和持续并排的阈值，并增加车辆离开后再次靠近的提示。原作者为 Deko。 | [上游版本 a99878c](https://github.com/VincentChevalier44/SpotterEngineer/tree/a99878c45ed13fc5352ee51784474e56af240a58) · [随附 MIT 许可](spotter_vendor/LICENSE) |
| Lupa 2.8 | Python 调用 Lua 使用的依赖，由开发者按 `requirements.txt` 安装。 | [发行页](https://pypi.org/project/lupa/2.8/) · [许可原文](LICENSES/Lupa-2.8-LICENSE.txt) |
| Lua、LuaJIT | Lupa 的发行包可包含多种 Lua 运行时。部分测试使用 LuaJIT 2.1。 | [Lua 许可](LICENSES/Lua-LICENSE.txt) · [LuaJIT 及其所含代码的许可](LICENSES/LuaJIT-COPYRIGHT.txt) |

电台通过 Windows PowerShell、System.Speech 和 WinMM 使用设备上可用的声音。`V2LuaProbe` 在用户安装的 Assetto Corsa 和 Custom Shaders Patch 中通过本机接口读取遥测。安装游戏、CSP 和语音资源需遵循相应提供方的条款。
