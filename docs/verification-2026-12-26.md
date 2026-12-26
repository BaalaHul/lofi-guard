# 2026-12-26 实测记录

## 环境

- Windows 11 家庭版，版本 10.0.26300。
- 微信输入法 3.0.4.27（`C:\Program Files\Tencent\WeType\3.0.4.27`），语音快捷键为**右 Alt**。
- 轻音乐源：Rainmeter 桌面组件调用的 `LofiPlayer.exe`（不是 QQ 音乐）。
  测试时 `player.state = playing|1|2|2|...|muted=0`。
- 测试输出：默认播放设备，无耳机；`LofiPlayer.exe` 同时有一个 Active 播放会话和一个 Inactive 会话。

## 1. 未运行守护时的对照

在临时记事本/WinForms 文本框中触发右 Alt 语音输入，用 20ms 轮询的探针记录会话：

| 时间（约，Asia/Shanghai） | 事件 |
| --- | --- |
| 18:45:09.400 | 探针看到 `wetype_update.exe` 采集会话变为 Active（右 Alt 按下） |
| 18:45:09.505 | 微信输入法把 LofiPlayer 的活动播放会话设为 `mute=1`（采集 Active 后约 105ms） |
| 18:45:11.995 | 探针看到采集会话变为 Inactive（松开右 Alt） |
| 18:45:12.746 | 微信输入法把 LofiPlayer 恢复为 `mute=0`（采集结束约 0.75s 后） |

对照表明：问题不是 LofiPlayer 自己暂停，而是微信输入法对**其它音频会话**静音。

同时反查微信输入法二进制字符串（`wetype_update.exe`）：

- `WasapiVoicePlaybackController::Acquire` / `EnumerateAndIntervene`
- `SetMute failed: pid={}, hr=0x{:08X}` / `Intervene ok: pid={}, was_muted={}, hr=0x{:08X}`
- `Restore: pid={}, was_muted={}, hr=0x{:08X}`
- `playbackIntervention acquired` / `playbackIntervention released`

这些字符串与上述时间线一致：它按进程会话调用 `SetMute`，然后恢复。

## 2. 守护运行（headless）+ 第二路测试音频

为验证“其它音乐源仍会被微信输入法拦截”，测试期间同时用独立进程播放一段 330Hz、低音量循环测试音
（`python.exe` 的播放会话）。守护仅保护 `LofiPlayer.exe`。

守护日志（节选）：

```text
18:50:45,247 INFO LofiGuard 1.0.0 启动（headless）：保护 LofiPlayer.exe，录音进程 wetype_update.exe，轮询 20 ms
18:50:48,339 INFO 检测到微信输入法开始录音
18:50:48,408 INFO 已解除微信输入法对 LofiPlayer.exe 的静音（pid=24676，本轮第 63 ms），轻音乐继续播放
18:50:50,938 INFO 检测到微信输入法结束录音（本轮保持播放 1 次，涉及 1 个会话）
18:50:55,726 INFO 检测到微信输入法开始录音
18:50:55,824 INFO 已解除微信输入法对 LofiPlayer.exe 的静音（pid=24676，本轮第 78 ms），轻音乐继续播放
18:50:57,864 INFO 检测到微信输入法结束录音（本轮保持播放 1 次，涉及 1 个会话）
```

独立探针日志（节选，按时间排序）：

```text
18:50:46.722  python.exe 测试音会话 Active mute=0
18:50:48.318  CAPTURE wetype_state=1
18:50:48.446  python.exe 测试音会话 mute=1      <-- 微信输入法静音另一路音源，守护不碰
18:50:50.925  CAPTURE wetype_state=0
18:50:51.655  python.exe 测试音会话 mute=0      <-- 录音结束约 0.73s 后由微信输入法恢复
18:50:55.693  CAPTURE wetype_state=1（探针关闭临时窗口时附带触发第二轮）
18:50:55.816  LofiPlayer.exe mute=1
18:50:55.867  LofiPlayer.exe mute=0             <-- 约 51ms 后被守护解除
```

第一轮中，探针没有捕捉到 LofiPlayer 变成 `mute=1`：因为守护在它变为静音后的同一/下一个 20ms 轮询里就已解除，
说明解除动作快到低于探针采样间隔。守护日志独立记录了两次解除（第 63ms、第 78ms）。

## 3. 托盘版实测

通过 `start_lofi_guard.vbs` 启动托盘版后，用同样的右 Alt 探针触发：

```text
18:54:36,579 INFO LofiGuard 1.0.0 启动（tray）：保护 LofiPlayer.exe，录音进程 wetype_update.exe，轮询 20 ms
18:54:58,891 INFO 检测到微信输入法开始录音
18:54:58,997 INFO 已解除微信输入法对 LofiPlayer.exe 的静音（pid=24676，本轮第 93 ms），轻音乐继续播放
18:55:01,505 INFO 检测到微信输入法结束录音（本轮保持播放 1 次，涉及 1 个会话）
18:55:02,929 INFO 检测到微信输入法开始录音
18:55:02,998 INFO 已解除微信输入法对 LofiPlayer.exe 的静音（pid=24676，本轮第 62 ms），轻音乐继续播放
18:55:04,214 INFO 检测到微信输入法结束录音（本轮保持播放 1 次，涉及 1 个会话）
```

探针对应看到：

```text
18:54:58.901  CAPTURE wetype_state=1
18:54:58.990  LofiPlayer.exe state=1 mute=1
18:54:59.045  LofiPlayer.exe state=1 mute=0
18:55:01.500  CAPTURE wetype_state=0
```

托盘的监视线程正常工作；重复执行启动脚本时日志记录“已有 LofiGuard 实例在运行，本次启动忽略”，
进程列表中仍只有一个 `pythonw.exe ... lofi_guard.py --tray`。

## 4. 最终状态

- 录音结束后 `--diagnose` 显示：`LofiPlayer.exe` 有一个 Active 会话且 `mute=0`，`player.state=playing`。
- 托盘进程保持运行，开机自启注册表项指向基础安装的 `pythonw.exe` 与本仓库内的 `lofi_guard.py --tray`
  （本机绝对路径已省略）。
- 当时 16 个单元测试、Ruff 格式化检查与静态检查均通过；v1.0.1 新增多设备测试后共 17 个。

## 5. 补充：耳机场景修复（v1.0.1，21:10–21:18）

### 根因

2026-12-26 晚，用户反馈“使用耳机时失效”。检查时默认设备为：

- 默认播放设备：`耳机 (HUAWEI USB-C HEADSET)`
- 默认采集设备：`麦克风 (HUAWEI USB-C HEADSET)`
- 微信输入法 `wetype_update.exe` 的采集会话实际位于：`麦克风阵列 (Realtek(R) Audio)`

旧版 1.0.0 只检查默认麦克风。它看不到微信输入法在 Realtek 麦克风阵列上的 Active 采集会话，
因此语音期间不会解除 LofiPlayer 的静音。播放器的静音本身仍由微信输入法触发，机制与扬声器场景相同。

### 耳机对照（守护已停止）

探针遍历全部活动播放/采集设备，触发右 Alt 约 3 秒：

```text
21:12:40.448  TRIGGER_RALT_DOWN
21:12:40.577  CHANGE dev=耳机 (HUAWEI USB-C HEADSET) pid=24676 LofiPlayer.exe state=1 mute=1
21:12:40.727  CAPTURE wetype=('麦克风阵列 (Realtek(R) Audio)',)
21:12:43.451  TRIGGER_RALT_UP
21:12:43.628  CAPTURE wetype=()
21:12:44.339  CHANGE dev=耳机 (HUAWEI USB-C HEADSET) pid=24676 LofiPlayer.exe state=1 mute=0
```

- 活动采集设备共有三个：立体声混音、Realtek 麦克风阵列、华为耳机麦克风；录音期间只有 Realtek 麦克风阵列上
  的微信输入法会话为 Active。
- 耳机上的 LofiPlayer 会话从 `mute=1` 到 `mute=0` 约 3.76 秒；默认设备的总音量与静音状态没有变化，
  说明不需要调整设备音量。

### 修复后的耳机联调（v1.0.1）

修复：`capture_active()` 遍历所有活动采集端点；`protected_sessions()` 遍历所有活动播放端点；
解除静音日志带设备名；`--diagnose` 同步按设备分组。

测试时同时播放 LofiPlayer 与另一路 330Hz 测试音（`python.exe`），两者都输出到默认的华为耳机。
守护日志（节选）：

```text
21:17:11,160 INFO LofiGuard 1.0.1 启动（headless）：保护 LofiPlayer.exe，录音进程 wetype_update.exe，轮询 20 ms
21:17:15,047 INFO 检测到微信输入法开始录音
21:17:15,050 INFO 已解除微信输入法对 LofiPlayer.exe 的静音（pid=24676，设备=耳机 (HUAWEI USB-C HEADSET)，本轮第 0 ms），轻音乐继续播放
21:17:18,129 INFO 检测到微信输入法结束录音（本轮保持播放 1 次，涉及 1 个会话）
```

独立探针日志（节选）：

```text
21:17:14.510  FG=LofiGuard Probe Target
21:17:14.911  TRIGGER_RALT_DOWN
21:17:15.093  CAPTURE wetype=('麦克风阵列 (Realtek(R) Audio)',)
21:17:15.183  CHANGE dev=耳机 (HUAWEI USB-C HEADSET) pid=32004 python.exe state=1 mute=1
21:17:17.913  TRIGGER_RALT_UP
21:17:18.127  CAPTURE wetype=()
21:17:18.869  CHANGE dev=耳机 (HUAWEI USB-C HEADSET) pid=32004 python.exe state=1 mute=0
```

- 守护从 Realtek 麦克风阵列的采集会话识别到录音（21:17:15,047），在同一轮询内解除耳机上 LofiPlayer 的静音
  （21:17:15,050）。探针的 30ms 采样没有捕捉到 LofiPlayer 的 `mute=1` 中间态，说明它被极快恢复。
- 另一路测试音由微信输入法在 21:17:15.183 静音，持续到采集结束后的 21:17:18.869 才由微信输入法恢复
  （约 0.74 秒），守护没有解除它的静音。

### 最终托盘版实测（v1.0.1，耳机模式）

清理日志、通过 `start_lofi_guard.vbs` 重启托盘后，再次用右 Alt 触发（这次不播放测试音）：

```text
21:19:12.537  TRIGGER_RALT_DOWN
21:19:12.687  CHANGE dev=耳机 (HUAWEI USB-C HEADSET) pid=24676 LofiPlayer.exe state=1 mute=1
21:19:12.777  CAPTURE wetype=('麦克风阵列 (Realtek(R) Audio)',)
21:19:12.855  CHANGE dev=耳机 (HUAWEI USB-C HEADSET) pid=24676 LofiPlayer.exe state=1 mute=0
21:19:15.539  TRIGGER_RALT_UP
21:19:15.747  CAPTURE wetype=()
```

守护日志（节选）：

```text
21:19:02,712 INFO LofiGuard 1.0.1 启动（tray）：保护 LofiPlayer.exe，录音进程 wetype_update.exe，轮询 20 ms
21:19:12,711 INFO 检测到微信输入法开始录音
21:19:12,712 INFO 已解除微信输入法对 LofiPlayer.exe 的静音（pid=24676，设备=耳机 (HUAWEI USB-C HEADSET)，本轮第 0 ms），轻音乐继续播放
21:19:15,733 INFO 检测到微信输入法结束录音（本轮保持播放 1 次，涉及 1 个会话）
```

探针以约 30ms 间隔采样，测得这次静音窗口约 **168ms**（12.687 → 12.855）；守护日志显示它在识别到
采集会话的下一轮询（1ms 内）就执行了解除。托盘进程保持存活。

### 诊断输出节选（耳机为默认设备时）

```text
微信输入法录音中（检查全部活动麦克风）：否
微信输入法采集会话（全部活动麦克风）：
  [麦克风阵列 (Realtek(R) Audio)] pid=1340 state=Inactive
播放会话（全部活动播放设备）：
[扬声器 (Realtek(R) Audio)]
  pid=24676  LofiPlayer.exe  state=Inactive mute=0  <-- 受保护
[耳机 (HUAWEI USB-C HEADSET)]
  pid=24676  LofiPlayer.exe  state=Active   mute=0  <-- 受保护
  [耳机 (HUAWEI USB-C HEADSET)] LofiPlayer.exe (pid=24676)：player.state=playing，用户静音=False
```

### 自动化检查

- 多设备会话单元测试新增，单元测试共 17 项全部通过。
- Ruff 格式化检查与静态检查通过。

## 6. 局限

- 以上为本机、当前版本微信输入法的实测；并非对所有声卡/蓝牙设备或未来微信输入法版本的保证。
- 解除静音前通常存在几十毫秒的极短静音窗口（20ms 轮询 + 枚举开销）；耳机场景下微信输入法有时先静音、
  稍后才建立采集会话，最坏约 0.2 秒。它不是零采样中断。
- 守护不修改微信输入法，也不修改 QQ 音乐等其它应用；它只是不恢复那些应用的会话静音。
- 录音中途热插拔或切换音频设备、独占模式音频等特殊情况未覆盖。
