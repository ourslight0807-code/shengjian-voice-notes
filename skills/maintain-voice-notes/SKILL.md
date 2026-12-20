---
name: maintain-voice-notes
description: 维护本机 Codex 的声笺（voice-notes）语音插件。适用于「帮我维护这个语音插件」「录音按钮不见了」「第一轮能录，第二轮用不了」、原声附件、音质、体积、声纹、清理、功能改进和升级适配。普通语音提示按原意执行，试录用 test-voice-notes，其他插件按用户指定的对象处理。
---

# 维护声笺

听完本轮提示再判断意图。用户说「维护这个插件」且明确指向本机录音入口、声笺附件或该技能时，可直接接手，无需项目地址或旧聊天。另指其他插件时按指定对象处理。仅用录音布置任务不触发维护。仅提及或引用模式名称不切换。用户明确要「声笺试录」「试音，只听不执行」或只想测采集时，先读相邻的 `../test-voice-notes/SKILL.md`，不要执行试读内容。

## 从任意本机窗口进入

本文件位于项目的 `skills/maintain-voice-notes/`。核对本窗口列出的技能与个人链接指向同一来源。始终用源码绝对路径，不在当前项目找同名脚本。以下命令在同一个 shell 内执行。

```sh
entry="$HOME/.agents/skills/maintain-voice-notes" &&
test -L "$entry" &&
root="$(realpath -e -- "$entry/../..")" &&
test -f "$root/.agents/plugins/marketplace.json" &&
test -f "$root/AGENTS.md" && cat "$root/AGENTS.md" &&
python3 -IB "$root/maintain.py" doctor
```

- 诊断返回非零时先读 JSON，区分注册源、缓存、个人技能、桌面版本和启动器。缺插件仍可修源码。查看 `maintenance/STATUS.md`、本地 Git 状态和 `maintenance/MAP.md`。已加载的窗口需单独验证。升级和回退见 `maintenance/UPGRADE.md`。
- 链接失效时用 `codex plugin list --marketplace voice-local --json` 找 `voice-notes@voice-local` 的本地 `marketplaceSource.source`。插件卸载后用 `codex plugin marketplace list --json` 找唯一的本地 `voice-local` 项的 `root`。终端缺 codex 时改用 `/usr/lib/chatgpt/resources/codex`。核对注册位置、清单、技能和接手指南，异源不覆盖。来源也丢失时用 `readlink` 找旧位置，按 README 的「跨窗口维护」核对备份。

## 按症状最小复现

下文的 `doctor`、`verify` 子命令以 `python3 -IB "$root/maintain.py"` 为前缀。只要求维护且没报具体问题时，先自检并跑 `verify quick`，按发现的问题深入。

- **第一轮能录，第二轮用不了**。区分同一草稿录第二段和发送后在已有对话再录。用 `verify desktop` 检查新对话、续聊、切换对话和远程禁用。无按钮先查个人启动器与 `desktop/launch.py` 的桥接，再查 `desktop/voice.js` 的挂载条件。能录却无附件则查草稿归属、异步保存与准备。只有文件名时用 `verify transport` 查实际送达。
- **新窗口找不到入口**。在受信任的本机目录用 `doctor --live` 检查 `live.skills`。用 `tests/test_maint_windows.py` 区分技能列出、显式加载和缺插件恢复。技能可见不能保证模型自动选择。
- **听不清、漏字或文件过大**。先跑 `verify audio`。用合成样本分别核对采集、剪切、声纹和编码。分开报告输入、保留、解码时长和字节数。将 `edges` 首尾短词的覆盖结果与 `maintenance/STATUS.md` 的同环境基线比较。覆盖率与音量包络相关性都不能当作字词准确率。不要开麦、录入声纹或查录音库。
- **开了声纹才漏收或要求声纹体检**。可另跑 `verify speaker`。它只复制经散列验证的本机模型与运行库到临时目录，用合成语音核对本人、异声和短句。没有组件时告知检查条件，不要代装。这个套件不随 `full` 运行。未开声纹的 `edges` 结果不能代表声纹筛选后的表现。
- **完整录音**。右键绿色麦克风或在面板「声音与清理」单独开启，重开默认关闭。开关只影响之后的录音，暂停声纹筛选，可能保留旁人声音。按 `maintenance/MAP.md` 核对采集选项、服务能力、编码输入、实际解码、找回标记和混合附件。不要把 `verify full`（完整测试套件）和录音模式混淆。

先加回归测试再修复，复测后区分源码、安装和当前窗口。只排查时不要重装。更新交接记录只留工程事实，不写入聊天、音频、转录、声纹或账户信息。
