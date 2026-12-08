# 第三方许可

| 组件 | 范围 | 许可及说明 |
| --- | --- | --- |
| openASC 的 asc-acd | `single_coach/ac_car_gears.py` 中的 ACD 文件夹键算法改编 | MIT。核对上游提交 `9d9747b` 时，`asc-acd` 继承 MIT 工作区许可，公开版文件末尾的版权声明和许可条款与上游原文一致。[本版代码](single_coach/ac_car_gears.py) · [上游源码](https://github.com/openASC-project/openASC/blob/9d9747b2e885f8ba776e00bd3ade79bfa243a3d0/crates/asc-acd/src/lib.rs) · [上游许可](https://github.com/openASC-project/openASC/blob/9d9747b2e885f8ba776e00bd3ade79bfa243a3d0/LICENSE) |
| SpotterEngineer | `proximity.lua` 多车并排判断，继承公开 2.0 | MIT，作者 Deko。随附许可与上游固定提交原文一致。[随附许可](V2.0_多车独立验证/spotter_vendor/LICENSE) · [固定提交许可](https://github.com/VincentChevalier44/SpotterEngineer/blob/a99878c45ed13fc5352ee51784474e56af240a58/LICENSE) |
| Lupa、Lua、LuaJIT | Python 多车电台的 Lua 执行依赖，由使用者安装 | MIT 类宽松条款。[许可证与来源](V2.0_多车独立验证/THIRD_PARTY_NOTICES.md) |
| NumPy、pandas、comtypes | 宿主数据运算与 Windows SAPI，由使用者安装 | 顶层项目分别使用 BSD 类宽松条款及 MIT。各者以实际发行包的完整许可为准。[NumPy](https://github.com/numpy/numpy/blob/main/LICENSE.txt) · [pandas](https://github.com/pandas-dev/pandas/blob/main/LICENSE) · [comtypes](https://github.com/enthought/comtypes/blob/main/LICENSE.txt) |

## 进阶复盘绘图

本目录的桌面进阶复盘使用项目的 [原生绘图代码](advanced_review/native_drawing.py)。图形由 Tkinter 的 Canvas 和 PhotoImage 根据遥测动态绘制，Tcl/Tk 由本机 Python 环境提供。复盘绘图源码沿用本项目的 [Apache-2.0 许可](LICENSE)。[Tcl/Tk 许可](https://www.tcl-lang.org/software/tcltk/license.html)

独立进阶模块另有网页绘图，使用 MIT 许可的 Konva 10.0.0。该网页实现及 Konva 库不随本目录分发。独立模块的 `static/vendor` 保留库文件头的署名、内嵌许可和 `KONVA-LICENSE.txt`。单独分发网页实现时须随库保留这些声明。[Konva 10.0.0 发行记录](https://www.npmjs.com/package/konva/v/10.0.0)

Python、Tcl/Tk、Windows SAPI、Assetto Corsa 和 CSP 由本机运行环境提供。目录只含源码、依赖声明、通用配置和对应的许可资料。冻结构建器、依赖二进制、Windows NumPy wheel 内的 GCC 运行库以及第三方语音资产由各自的分发条件约束，独立于本源码目录的检查范围。

本机 PyInstaller 采用 GPL-2.0-or-later 加引导程序例外。Community Hooks 的普通构建 hooks 采用 GPL-2.0-or-later，运行时 hooks 采用 Apache-2.0。Windows NumPy wheel 中随 OpenBLAS 带入的 GCC 运行库标为 GPL-3.0-or-later WITH GCC-exception-3.1。公开源码目录仅声明 NumPy 依赖。这些二进制、构建工具和它们的例外条款应在实际发布 EXE 时按成品核对。[PyInstaller 许可](https://pyinstaller.org/en/stable/license.html) · [GCC 运行库例外](https://www.gnu.org/licenses/gcc-exception-3.1.html)
