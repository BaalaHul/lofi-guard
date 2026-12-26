# LofiGuard

> 在语音输入录音时，让你选定的 Windows 音频程序继续播放。当前针对 **微信输入法（WeType）+ LofiPlayer**，并已支持扬声器与耳机。

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

**简体中文** | [English summary](#english-summary)

LofiGuard 是一个源码公开的 Windows 托盘小工具：按住微信输入法语音快捷键（如右 Alt）说话时，后台受保护的播放器
（默认 `LofiPlayer.exe`）可以继续播放轻音乐；与此同时，微信输入法仍会照常静音 QQ 音乐、网页视频等其它音频源。

- **只放行你选定的进程**，不是取消所有音频避让。
- 不修改微信输入法，不注入进程，不模拟按键，不访问网络，也不读取或录制麦克风内容。
- 不使用虚拟声卡、驱动或音频路由；只调用 Windows WASAPI 的 `ISimpleAudioVolume::SetMute`，解除受保护音频会话的静音。

> 非腾讯/微信官方项目，与微信输入法、QQ 音乐等官方产品无关。

## 为什么需要它

实测微信输入法 3.0.4.27 的 `wetype_update.exe`：开始语音录音时，它会枚举默认播放设备上的**其它音频会话**，
逐个调用 `ISimpleAudioVolume::SetMute(TRUE)` 静音；录音结束后再恢复。听感上像是音乐被“暂停”了，
实际发生的是会话静音。

两个容易踩的坑：

1. **耳机场景**：插上带麦耳机后，系统默认麦克风会变成耳机自带麦克风，但微信输入法可能仍从另一个麦克风采集
   （本机为 Realtek 麦克风阵列）。只检查默认麦克风会误判为“没有在录音”，从而漏掉解除静音。LofiGuard 1.0.1
   起遍历**所有活动采集设备**与**所有活动播放设备**。
2. **尊重用户意图**：用户在播放器里主动静音或暂停时，不应被守护反向恢复。LofiGuard 读取 LofiPlayer 写出的
   `player.state`，只在 `state == playing/loading` 且 `muted == 0` 时才保护。

截至 2026-12-26 的检索，没有找到可直接使用的同类 Windows 工具。相关的公开项目包括
[wetype-voice-tip](https://github.com/SDS-CC/wetype-voice-tip)（监听同一微信输入法麦克风状态以播放录音提示音）、
[doubao-audio-duck](https://github.com/leotpp/doubao-audio-duck)（macOS 上在语音输入时静音系统输出）和
[vowen-volume-ducker](https://github.com/HuraGood/vowen-volume-ducker)（在听写时自动压低系统音量）。
LofiGuard 解决的是相反方向的问题：**保留某个指定播放器的声音，同时让输入法继续压住其它来源。**

## 工作原理

每 20ms 一轮：

1. 遍历所有活动采集设备，检查是否存在 `wetype_update.exe` 的 Active 录音会话；
2. 遍历所有活动播放设备，收集受保护进程的音频会话；
3. 只有在“正在录音” + “会话正在播放却被静音” + “LofiPlayer 自己表示正在播放且未被用户静音”同时成立时，
   才只对该会话调用 `SetMute(FALSE)`；
4. 其它进程的会话完全不读写：微信输入法怎么静音、怎么恢复，一切照旧。

如果读不到 `player.state`，会采用保守回退：只有本轮录音中曾确认处于“播放且未静音”的会话才会被恢复，
避免把用户手动的静音当成微信输入法造成的静音。

## 已验证范围

- Windows 11 家庭版（10.0.26300）
- 微信输入法 3.0.4.27，Windows，右 Alt 语音快捷键
- 输出设备：Realtek 扬声器、HUAWEI USB-C HEADSET 耳机（含耳机麦克风与 Realtek 麦克风阵列的组合）
- 受保护播放器：`LofiPlayer.exe`（本地 Rainmeter 组件；读取其 `player.state`）

实测摘要：

| 场景 | 结果 |
| --- | --- |
| 扬声器，未启动守护，右 Alt 录音约 3 秒 | LofiPlayer 会话被微信输入法静音约 3.2 秒 |
| 扬声器，守护 + 另一路测试音频 | LofiPlayer 约 63–78ms 恢复；测试音频仍被静音，结束后约 0.73s 恢复 |
| 耳机，旧版 1.0.0 | 失效：默认麦克风是耳机麦克风，而微信输入法实际从 Realtek 麦克风阵列采集，旧版漏检 |
| 耳机，1.0.1，守护 + 另一路测试音频 | 从 Realtek 麦克风阵列识别到录音并解除耳机上 LofiPlayer 静音；测试音频仍被静音，结束后约 0.74s 恢复 |
| 耳机，1.0.1 托盘版 | 实测静音窗口约 168ms，随后音乐继续；托盘进程保持运行 |

完整时间线、日志节选与对照实验见 [验证记录](docs/verification-2026-12-26.md)。

## 安装

要求：

- Windows 10/11
- Python 3.11（64 位）
- 微信输入法，且已启用语音输入
- 可选：LofiPlayer 或你要保护的其他播放器

```powershell
git clone https://github.com/BaalaHul/lofi-guard.git
cd lofi-guard
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

如果只需运行，安装 `requirements.txt` 即可；`requirements-dev.txt` 额外包含 Ruff。

## 使用

### 托盘运行

```powershell
.\.venv\Scripts\python.exe .\lofi_guard.py --tray
```

或者双击 [start_lofi_guard.vbs](start_lofi_guard.vbs) 无控制台启动（脚本会通过 Windows 注册表/常见安装位置寻找
基础 Python 3.11 的 `pythonw.exe`；找不到时请用命令行方式）。

> 本项目优先用**基础 Python**（不是 `.venv` 里的解释器）启动托盘与开机自启，脚本会自动把
> `.venv\Lib\site-packages` 加入导入路径。这样在部分 Windows 安全策略下也能写入开机自启注册表；在普通环境里，
> 直接用 `.venv` 的 python/py 运行也可以。

托盘菜单：

- **保护已开启 / 保护已暂停**：临时停用/恢复保护
- **开机自启**：读写 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\LofiGuard`
- 状态行：等待录音 / 微信输入法正在录音等
- 打开日志、打开项目文件夹、退出

提示：托盘图标可能在右下角“显示隐藏的图标（^）”中。

### 命令行

```powershell
python .\lofi_guard.py --diagnose           # 按设备列出麦克风与播放会话；不做任何修改
python .\lofi_guard.py --install-autostart  # 写入开机自启
python .\lofi_guard.py --uninstall-autostart
python .\lofi_guard.py --no-tray            # 在当前终端前台运行，Ctrl+C 退出
```

`--no-tray --run-seconds 20` 适合定时排障。日志位于 `logs/lofi_guard.log`（UTF-8，512KB 轮转，保留 2 个备份）。

### 开发和测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\ruff.exe check lofi_guard.py tests
.\.venv\Scripts\ruff.exe format --check lofi_guard.py tests
```

当前有 17 个使用假音频后端的状态机测试，不需要真实声卡或麦克风。

## 配置

编辑项目根目录的 `config.json`，保存后重启托盘程序生效：

```json
{
  "protected_processes": ["LofiPlayer.exe"],
  "state_file": "player.state",
  "voice_process": "wetype_update.exe",
  "poll_interval_ms": 20
}
```

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `protected_processes` | `["LofiPlayer.exe"]` | 要保护的播放器进程名（必须含 `.exe`）。若把 `QQMusic.exe` 等也加进来，它们在录音时也会一起被放行，就不再是“只保护轻音乐”。支持多个进程名，但只在 LofiPlayer 上做过真实验证。 |
| `state_file` | `player.state` | 播放器状态文件，位于其 exe 同目录（相对路径）。用于判断用户是否手动静音/暂停；缺失时采用保守回退。 |
| `voice_process` | `wetype_update.exe` | 触发录音的输入法采集进程名。为其它输入法适配时首先改这里，但不同输入法的静音机制可能不同，见“路线图”。 |
| `poll_interval_ms` | `20` | 轮询间隔，10–1000ms。越短静音窗口越小，CPU 占用略增。 |

配置写坏时，程序会记录错误并使用内置默认值，不会覆盖你的文件。

## 排查

1. 查看 `logs/lofi_guard.log`：正常应出现“启动（tray）”“检测到微信输入法开始录音”“已解除…静音（…设备=…）”。
2. 播放器正在播放时按住语音快捷键，再运行 `python .\lofi_guard.py --diagnose`：
   输出会按播放设备分组，并列出所有活动麦克风上的微信输入法采集会话。耳机场景应看到
   `wetype_update.exe` 在它实际使用的麦克风上 Active，同时受保护播放器在耳机上 Active 且 `mute=0`。
3. 确认 `config.json` 中的进程名与任务管理器“详细信息”里的名称一致。
4. 只运行一个实例；重复启动会记录“已有 LofiGuard 实例在运行，本次启动忽略”。
5. 若托盘图标不显示，检查“显示隐藏的图标”；进程是 `pythonw.exe`，命令行含 `lofi_guard.py --tray`。
6. 若菜单里的“开机自启”写入失败，用基础 Python 运行 `python .\lofi_guard.py --install-autostart`，错误详情在日志里。

## 已知限制

- 依赖微信输入法当前“按音频会话 SetMute”的实现。若以后版本改为真正的媒体暂停、独占音频或其它机制，本工具不会生效。
  本次只验证了 3.0.4.27。
- 解除静音前有一个很短的静音窗口：扬声器场景约 50–100ms；耳机场景中微信输入法有时先静音、稍后建立采集会话，
  最坏约 0.2 秒。不是“零采样中断”的驱动级方案。
- 只处理音频会话静音，不改变播放列表、进度、音量，也不预读音频。
- 未在其它输入法、其它播放器、蓝牙耳机、HDMI 输出、独占模式或录音中途热插拔等情况下系统验证。
- 目前没有安装包或签名二进制，只有源码和 Python 依赖。
- 若在录音中手动点静音，守护会尊重 `player.state` 并不再解除；但微信输入法结束时可能按它开始时记录的状态恢复，
  这是微信输入法自身的行为。

## 路线图

- [ ] **其它输入法**：自动发现正在采集麦克风的输入法进程及其静音策略，而不是只依赖 `voice_process` 配置
- [ ] **任意程序**：不依赖播放器状态文件的通用保护配置；记住录音开始前的静音/播放状态以判断用户意图
- [ ] 托盘里选择“要保护的播放器”和当前输入法，而不是手改 JSON
- [ ] 在蓝牙、USB-C、HDMI 等更多设备上做自动化验证；支持设备热插拔
- [ ] 打包成单文件 exe / 安装器，提供签名发布
- [ ] 更完整的英文文档

欢迎通过 Issue 或 PR 一起推进这些方向。

## 贡献

1. Fork 并创建分支（例如 `feat/ime-autodetect`）。
2. 保持改动聚焦，并补充/更新 `tests/test_guard.py`。
3. 提交前运行 `ruff format`、`ruff check` 和单元测试。
4. 在 PR 里说明验证过的 Windows 版本、输入法版本、播放器和音频设备。

## 参考与致谢

- [SDS-CC/wetype-voice-tip](https://github.com/SDS-CC/wetype-voice-tip)：用 WASAPI 枚举微信输入法麦克风会话的先行项目
- [leotpp/doubao-audio-duck](https://github.com/leotpp/doubao-audio-duck)：macOS 上的语音输入音频避让
- [HuraGood/vowen-volume-ducker](https://github.com/HuraGood/vowen-volume-ducker)：Windows 听写压低系统音量
- [Microsoft Learn: ISimpleAudioVolume::SetMute](https://learn.microsoft.com/windows/win32/api/audioclient/nf-audioclient-isimpleaudiovolume-setmute)
- [pycaw](https://github.com/AndreMiras/pycaw)、[comtypes](https://github.com/enthought/comtypes)、[pystray](https://github.com/moses-palmer/pystray)

## License

本项目采用 **MIT + NO CLAUDE License（MITNC-1.0）**，许可证全文见 [LICENSE](LICENSE)。

- 对 **Anthropic, PBC 及其关联方、代表其行事的个人/代理、以及其运营的爬虫、训练/评估管线、模型与产品
  （包括 Claude、Claude Code、ClaudeBot 等）** 不授予任何权利；其他个人和机构仍按 MIT 式宽松条款使用、修改和分发。
- 这是 **source-available** 许可证，**不是 OSI 认可的开源许可证**，因此 GitHub 可能将其显示为 `Other`。
- 许可证文本取自 [the-shop/mitnc](https://github.com/the-shop/mitnc) 的 MITNC-1.0 冻结版本
  （提交 [`c60939f`](https://github.com/the-shop/mitnc/commit/c60939f)），并按官方说明把版权行替换为
  `LofiGuard contributors`。上游目前另有 MITNC-1.1（No Capture），本项目未采用。
- 以上不构成法律意见；如有商业合规需求，请咨询专业律师。

## English summary

**LofiGuard** is a small open-source Windows tray utility that keeps a selected audio application playing while a
voice input method (currently WeType / WeChat Input Method) is capturing the microphone and muting other apps.
Instead of disabling audio ducking globally, it monitors audio sessions directly through WASAPI, detects WeType's
capture session on **any active microphone**, and calls `SetMute(FALSE)` only on sessions owned by the protected
process (default: `LofiPlayer.exe`). All other applications remain muted by WeType as usual.

- Tested on Windows 11 with WeType 3.0.4.27, speakers and a USB-C headset (headset + Realtek microphone array).
- No hooks, no injected code, no virtual audio driver, no microphone recording, no network access.
- 17 unit tests with a fake audio backend; full timeline in [docs/verification-2026-12-26.md](docs/verification-2026-12-26.md).
- Roadmap: other input methods, generic protected applications, tray-based app picker, packaging.
- Contributions and reproducible bug reports are welcome. Released under the MIT + NO CLAUDE License
  (MITNC-1.0), a source-available license that excludes Anthropic, PBC and its affiliates; it is not an
  OSI-approved open-source license.
