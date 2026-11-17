# 公开源码交付检查 · 2026-11-17

版权署名：vanniok。LICENSE 使用未修改条款的 Apache License 2.0；NOTICE、第三方依赖说明和贡献规则已提供。邮箱不属于必需信息，本次未公开。

## 文件及隐私

- 从白名单选取自有源码、配置模板、维护后的测试及必要工具；没有复制整个原项目。
- 不包含 .venv、Git历史、旧EXE、DLL/PYD、语音模型、适配器注册/补丁脚本、客户数据、设备身份、凭证、日志、内部架构/完整代码快照、聊天记录、门店素材、阿里云项目或历史备份。
- 使用中性欢迎语。检查个人绝对路径、旧公网IP、设备/客户ID、常见令牌和私钥格式，未发现未处理的真实匹配。
- 发现5个凭证样式字符串，均在 tests/test_diagnostics.py 中；经查看是用于验证日志脱敏的人工构造值（password-private、private-password、json-private、unclosed-private、nested-private），不是生产凭证，保留测试用途。
- 无 .git 目录，因此这份导出没有继承原项目Git历史。未来若覆盖旧远程仓库，旧远程历史仍需单独检查，本目录的扫描不能清除远程历史。
- .gitignore 已排除运行数据、导出CSV、模型、二进制、环境和常见密钥文件。上传本目录内容，不要上传其父项目。

## 功能与验证

公开版默认使用 Windows SAPI 系统声音，移除原生语音适配器启动链，禁止离线模型导入；不会自动下载语音资产或注册第三方DLL。仅此公开副本调整；原主程序与 V1.0 基线未改动。

对比原源码AST，行为调整限于 desktop_app.py 的声线导入UI、local_voice_pack.py 的外部模型导入、portable_entry.py 的启动链。欢迎语配置中性化。其余原有应用模块AST及刹车/教练规则JSON保持一致。

完整回归执行962项，无失败、无错误。以下5处跳过不记为通过：

- test_customer_deletion_service.CustomerDeletionServiceTests.test_real_nested_symlink_is_refused_when_windows_allows_creating_it：Windows account cannot create a real symlink; reparse simulation is separately covered
- test_diagnostics.DiagnosticsTests.test_symlink_escape_and_internal_credential_alias_are_rejected：Windows does not permit symlink creation for this account
- test_f14_curves.CurveTests.test_real_tk_customer_history_button_and_hover：requires Windows Tk
- test_lap_records_service.LapRecordServiceTests.test_wrong_customer_binding_and_aliases_are_rejected：This Windows account cannot create directory symlinks
- setUpClass (test_stage1_behavior_equivalence.StageOneBehaviorEquivalenceTests)：Stage-one before-source checkpoint is unavailable.

测试采用合成数据和临时副本，未连接真实游戏、播放音频、登录Garage61或重新构建/验收完整EXE。常规源码启动与冻结入口路由有相应用例；全屏字幕、实车数据与具体声卡仍受目标电脑环境影响。

## 许可范围及限制

Apache 2.0适用于vanniok有权授权的项目自有部分。外部依赖按各自许可证；NumPy附带GCC运行时例外，PyInstaller带引导程序例外，不能把第三方组件改标成项目自有Apache代码。详见THIRD_PARTY_NOTICES.md。

已公开的Apache授权是非独占的，作者仍可使用、修改、组合和商业发布自己的代码。采用他人的新增贡献时仍应遵守其Apache许可和署名，不自动取得他人版权。外部游戏/API、专利、商标及全部历史源码来源未由本次工具审查获得法律保证；本检查不构成“不会被起诉”承诺。
