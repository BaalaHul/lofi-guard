# 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号采用语义化版本。

## [1.0.1] - 2026-12-26

### 修复

- **使用耳机时失效**：旧版只检查系统默认麦克风和默认播放设备上的会话。插入带麦耳机后，系统默认麦克风变成
  耳机自带麦克风，而微信输入法仍从另一个麦克风（本机为 Realtek 麦克风阵列）采集，导致检测不到录音、
  不会解除 LofiPlayer 的静音。
- 录音检测改为遍历**所有活动采集设备**，受保护会话枚举改为遍历**所有活动播放设备**，不再依赖默认设备。
- 解除静音的日志现在包含设备名（如 `设备=耳机 (HUAWEI USB-C HEADSET)`），便于确认是哪个输出被保护。
- `--diagnose` 按设备分组显示全部活动播放会话，并列出所有活动麦克风上的微信输入法采集会话。
- 命令行输出统一为 UTF-8，重定向到文件或管道时中文不再乱码。

### 测试

- 新增多设备会话单元测试，单元测试共 17 项；Ruff 格式化与静态检查通过。

### 验证

- 华为 USB-C HEADSET 同时作为默认扬声器和默认麦克风时，微信输入法实际从 Realtek 麦克风阵列采集；
  修复后的守护成功识别录音并解除耳机上 LofiPlayer 的静音，另一路测试音频仍被微信输入法静音并保持到采集结束后约 0.74 秒。

### 许可证与发布

- 项目采用 **MIT + NO CLAUDE License（MITNC-1.0）**（source-available，非 OSI 开源）；许可证文本来自
  [the-shop/mitnc](https://github.com/the-shop/mitnc) 的冻结版本 `c60939f`，版权行替换为 `LofiGuard contributors`。
- 补充公开版 README、GitHub Actions CI 和可自动定位 Python 的 VBS 启动脚本。

## [1.0.0] - 2026-12-26

### 新增

- 每 20ms 轮询默认麦克风与默认播放设备：识别 `wetype_update.exe` 录音会话和 `LofiPlayer.exe` 的播放会话。
- 仅在微信输入法录音期间、且 LofiPlayer 处于播放状态并被微信输入法静音时，只解除 LofiPlayer 会话的静音；
  其他音频源保持由微信输入法静音/恢复。
- 通过 `player.state` 尊重用户主动静音/暂停；状态文件缺失时采用保守回退。
- 系统托盘：暂停/恢复保护、开机自启开关、状态提示、打开日志/项目目录、退出。
- 单实例互斥、日志轮转、`--diagnose`、`--install-autostart`、`--no-tray`、`--run-seconds`。
- 16 个使用假音频后端的状态机单元测试；Ruff 格式化与静态检查配置。
- 无控制台窗口的 `start_lofi_guard.vbs` 启动脚本。

### 验证

- 本机 Windows 11 家庭版 26300、微信输入法 3.0.4.27、LofiPlayer.exe 实测通过（详见 `docs/verification-2026-12-26.md`）。
- 录音时只解除 LofiPlayer 静音；另一路测试音频会话仍由微信输入法静音，并在录音结束后恢复。
- 托盘版在真实右 Alt 语音输入下两次成功处理，解除静音延迟约 62–93ms。

### 注意

- 本机 `.venv` 的解释器写 AppData 和开机自启注册表被拒绝，因此托盘与自启改用系统 Python 3.11 的
  `pythonw.exe` 并复用 `.venv` 依赖；不要用 `.venv\Scripts\pythonw.exe` 启动托盘。
