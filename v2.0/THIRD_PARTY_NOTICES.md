# 第三方代码与依赖

## 随源码一起提供的第三方实现

`V2.0_多车独立验证/spotter_vendor/proximity.lua` 改编自 Deko 的 SpotterEngineer，用于判断车辆是否并排。本版修改了侧向距离范围和已跟踪车辆的保持、再次靠近判定。该文件沿用 MIT。复制或分发该模块时，请随附原作者的版权声明和完整 MIT 许可。其余项目自有代码采用 Apache-2.0。[随附的 MIT 原文](V2.0_多车独立验证/spotter_vendor/LICENSE) · [上游源码](https://github.com/VincentChevalier44/SpotterEngineer/blob/a99878c45ed13fc5352ee51784474e56af240a58/src/proximity.lua) · [同一提交的许可](https://github.com/VincentChevalier44/SpotterEngineer/blob/a99878c45ed13fc5352ee51784474e56af240a58/LICENSE)

## 使用者另行安装的依赖

| 组件 | 用途 | 许可依据 |
| --- | --- | --- |
| Lupa 2.8、Lua、LuaJIT | 在 Python 电台中执行侧方判断。Lupa 的发行包可包含多个 Lua 实现 | MIT 类宽松条款。附有 Lupa、Lua、LuaJIT 的许可文本及上游地址。[多车依赖说明](V2.0_多车独立验证/THIRD_PARTY_NOTICES.md) |
| NumPy、pandas | 圈速数据处理与曲线对比 | 上游主体为 BSD-3-Clause，NumPy 发行包内各组件另有条款。[NumPy](https://github.com/numpy/numpy/blob/main/LICENSE.txt) · [pandas](https://github.com/pandas-dev/pandas/blob/main/LICENSE) |
| comtypes | 在 Windows 上调用 SAPI | MIT。[comtypes](https://github.com/enthought/comtypes) |
| python-dateutil、six、tzdata | 已核对的 Windows 环境里由桌面依赖间接安装 | dateutil 有 BSD/Apache-2.0 条款，six 为 MIT，tzdata 适用 Apache-2.0 及其时区数据说明。[dateutil](https://github.com/dateutil/dateutil) · [six](https://github.com/benjaminp/six) · [tzdata](https://github.com/python/tzdata) |

**源码和 EXE 的许可核查范围不同。** 已核对的 Windows NumPy wheel 在 OpenBLAS DLL 内使用 GCC 运行库，其随包许可列为 `GPL-3.0-or-later WITH GCC-exception-3.1`。这个源码目录仅声明 Python 依赖。以后若把 wheel、运行库或 Python 解释器打进 EXE，需要按实际分发的版本检查许可证、例外及告知义务。原门店使用的 PyInstaller 是另一个带引导程序例外的 GPL 工具。[GCC 运行库例外](https://www.gnu.org/licenses/gcc-exception-3.1.html) · [PyInstaller 许可](https://pyinstaller.org/en/stable/license.html)

## 运行环境

AC 共享内存和 CSP Lua 插件接口由使用者安装的游戏和 CSP 提供。语音由 Windows 已安装且使用者有权使用的声线提供，多车通过 PowerShell 调用 System.Speech。游戏、CSP、微软语音模型和第三方适配器的权利分别由其权利人授予。此源码包仅提供项目一侧的接口实现。
