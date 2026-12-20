# 声笺代码地图

先按故障发生的位置选择入口。同一段声音经过“已采集、已保存、已加入草稿、已送达、可清理”五个独立检查点。某一步成功，只证明该步完成。下文的插件文件均相对 `plugins/voice-notes/`，测试文件均在 `tests/`。

## 按入口定位

| 现象 | 先读哪里 | 最小复测 |
| --- | --- | --- |
| 侧栏可用，输入框没有绿键 | `desktop/menu.py` 的 `create_launcher` 在安装时嵌入界面源码。检查个人图标、嵌入版本、`desktop/launch.py` 的 `check_package` 与 `transform`、`desktop/voice.js` 的 `useVoiceLocal` 和 `anchor`。本机新对话或已有主对话可挂载，先用 `verify quick` 查桥接 | `test_desktop_install.py`、`test_desktop_inline.cjs` |
| 续聊时右键菜单或计时不见，输入框却多出滚动条 | 检查 `desktop/voice.js` 的 `place`、`conceal`、`anchor`。宿主布局可能对固定定位建立新的包含块。已验证的桌面构建用手动弹出层，仍保留原编辑器的事件和焦点边界。不要把菜单复制到其他对话 | `test_desktop_inline.cjs` 中两个 `transformed scroll container` 用例，再用隔离桌面复查续聊 |
| 能录，停止后没有附件或无法回车 | `desktop/voice.js` 的 `save`、`append`、`guard` 及 `desktop/transport.js` 的 `call`、`checkFile`。区分存盘失败、准备失败、编辑器拒收 | `test_local_voice.cjs`、`test_desktop_inline.cjs` |
| 侧栏入口缺失、首条草稿或后续对话异常 | `plugin.json`、`mcp.json`、`server.py` 的 `TOOLS`、`panel`、`call` 及 `ui/panel.js` | `test_plugin.py`、`test_global_inventory.py`、`test_start.cjs`、`test_panel.cjs` |
| 发送后只有文件名，模型没听见 | 先分辨原生音频和面板引用，再核对模型音频能力及 `skills/voice-prompts/SKILL.md`。原声已到就不重复调用工具 | `test_native_audio.py`、`test_first_message.py`、`test_voice_transport.py` |

## 首轮可录，第二轮没有绿键

- 先复现首轮发送与同一草稿追加第二段的区别。首轮用 `inHome`，作用域为 `new/home`，DOM 标记为 `home`。续聊经 `BRIDGE` 检查本机会话所属主机、实际执行主机和管理器，`inThread` 通过后，`composerRoot` 还要求 `local/main`、当前路由与会话编号一致、最近的 DOM 根标记为 `thread`。挂载和开始录音必须共用这一判断。
- `snapshot` 按值冻结会话编号和草稿代次。即使宿主沿用原编辑器和作用域对象，切换也会中止采集、试听与待找回操作。不能用上一轮的授权响应或保存结果改动本轮。生成中的最后一颗按钮可能是「停止」，由宿主的本地化标签区分。
- 首先执行 `python3 -IB maintain.py verify quick`。浏览器模拟见 `verify desktop`。传输可在源码根目录单跑 `python3 -IB tests/test_native_audio.py . --case followup`，核验首轮、续录、重开后再录、文字续聊及原声字节顺序。真实客户端要另在隔离桌面验收。

## 草稿与并发

- **按住与松开**　桌面 `press` 保存当时的录音对象，`changed` 同时核对按钮、阶段、录音和草稿。面板 `intent` 和 `currentIntent` 用 `sequence` 标识本次录音，并在放入草稿前核对队列。按下取消时遇到首帧，松开只能取消同一段。改动前后复测 `test_desktop_inline.cjs`、`test_races.cjs` 和 `test_start.cjs`。
- **面板提示**　`setPhase('idle')` 会重新检查尚未确认的提示词和附件。移除失败时在切回空闲状态后再报告错误，保留确认操作。删除本机文件无法证明宿主拒收了附件。用「重新核对草稿」重新读取宿主状态，不要根据本机列表推测。

- **输入框**　`desktop/launch.py` 的 `BRIDGE` 提供编辑器、文件和当前草稿的版本号，不提供发送函数。`desktop/voice.js` 每个编辑器独立维护 `idle → opening → live → saving → idle`。可重试错误进入 `recover`，沿用原编号。已有 `t.saved` 时跳过再次保存。切换页面、目标、编辑器或草稿版本后，旧异步结果不能改动新草稿。保留 `sameDraft`、`same`、`ready`、`check` 和找回窗口的 `assertCurrent`。
- **加入附件**　`voice_save` 存盘，`voice_prepare` 核对，`append` 按路径去重并回查附件，再按需补一次 `PROMPT`，最后恢复焦点。显示序号不承担文件身份。修改默认文案时一并核对 `defaults`、`promptIssue`、`blockedPrompt` 和手动编辑后的行为。`guard` 阻止未就绪时误发，保留中文输入法、换行和原听写按钮的边界。不得排队代发。
- **面板**　`ui/panel.js` 的 `fresh` 来自全局入口，`openFresh` 按队列顺序整批准备，再经 `ui/message` 写入新草稿。已有对话使用 `sync` 更新上下文，`insertPrompt` 预填文字，能力不足时改为显式放入。两种草稿都用 `send: false`。保留 `changed` 的版本检查，用户移除的附件不应被迟到的响应还原。结果为 `uncertain` 时先核对输入框，避免重复写入。
- **跨窗口测试**　用 `test_races.cjs` 检查面板通知乱序，`test_clip_labels.cjs` 检查引用，`test_start.py` 检查整批准备、失败回滚与首次认领，`test_shared_drafts.py` 分别检查两个窗口重用普通或完整录音。标错模式要在更改保留标记前拒绝，第一条消息发送成功不能清除第二份草稿仍需使用的文件。

1.7.1 还要检查跨重挂载的长按、中文输入法组合、附件迟到和两个入口同时追加提示。界面不自动删改文字。重复的未引用默认提示需要用户核对。两个入口分别编号，单靠可见状态无法证明彼此间的录入顺序。只有本次直录的提示能确认对应写入。如果输入框未收到面板路径且文字未变，也无法识别面板独立重排。核对 `tests/test_desktop_inline.cjs` 和 `tests/test_races.cjs` 里的跨草稿用例。

## 完整录音

- 默认关闭。主输入框在 `desktop/voice.js` 的窗口内存中保存选择，侧栏和对话面板在各自的 `ui/panel.js` 中保存。开关只响应真实交互，切换不会开麦。每段开始时固定模式，声纹录入始终独立。完整模式请求关闭浏览器的降噪、回声消除和自动增益。设备或系统仍可能处理声音。见 `test_capture.cjs`、`test_desktop_inline.cjs` 和 `test_panel.cjs`。
- 完整录音先查本机服务能力。仅应用端可在 `voice_save` 或 `voice_reuse` 显式传入 `full: true`。普通模式省略该字段。保存时仍核对声纹版本以防并发变更。完整模式不把采样发给比对器，直接把 16 kHz 单声道 PCM 交给 Opus 编码一次。通用模式、24 kbps VBR、20 ms 帧，停顿也编码（DTX 关闭）。56 个预览柱只读采样，全部为零时提醒补录，保留原文件。见 `test_voice_core.py` 和 `verify speaker`。
- 普通和完整录音的基础索引分别为 v1、v2。1.7 开始，新写入的预选、预约和待认领索引为 v3、v4。旧版看不到这些受保护的记录。完整录音使用单独的重试摘要和 `full: true`，要求 `rawMs == ms` 且 `filter` 为空。准备草稿时 `fullClips` 必须按顺序逐项匹配本次准备的完整片段。重试、找回和混合发送保留原模式，无法确认时不自动改用另一模式。见 `test_local_voice.cjs`、`test_start.py`、`test_start.cjs`、`test_races.cjs`。更改声纹后重试需重新核对，完整模式没有恢复过去已裁掉声音的能力。
- 声音完整性的验证分三步。先核对交给编码器的每个字节，再检查实际解码采样数和短词的有效电平，最后验证回环接收端拿到的文件散列。不要用相同文件大小或一次复述代替这些检查。新版提示还需兼容旧草稿，避免在同一轮中重复添加。历史轮可能随续聊一同发送。

1.7.1 的两个采集入口优先用静默输出的音频上下文，旧环境保留通常的输出路径。对照首帧截止时间、录音时钟和收到的采样数，检查取消、晚到的设备与音频处理器是否都已释放。采集不向扬声器播放输入。界面按每段时长向上取整到 100 毫秒后相加来估算音频用量。节省估算用采集时长和保留时长分别计算后相减。

## 默认模式的声音在哪一步丢失

先跑 `python3 -IB maintain.py verify audio`。固定合成用例在 `tests/measure_audio.py`，分别给出正常、轻声和长停顿的 `raw_ms`、`kept_ms`、`decoded_ms`、`bytes`。比较相同输入下的结果。`envelope_r` 是每 20 毫秒有效电平序列在编码前后的相关系数，不能衡量人声筛选、漏字或模型理解能力。

同一脚本的 `--edges` 使用本机 eSpeak NG，在内存中生成两种音色、每种十个短词、八档振幅、四档间隔和两种顺序。只测未开声纹时原始采样被裁剪选区覆盖的程度。用选区覆盖部分的采样平方和除以该词原始采样平方和，重叠留白不重复计数。`head` 与 `tail` 各 640 例，`at_least_98pct` 为该比值至少 98% 的例数，`below_5pct` 为低于 5% 的例数。两者之间还有部分覆盖，不能当作文字识别指标。固定用例每一项都须至少覆盖 98%。任一项不足时，仍会报告两组计数并使 `verify audio` 和 `verify full` 失败。先与[同环境基线](STATUS.md)比较。更换合成器、音色或模型权重后应先重测，不跨环境硬比。

另用 `python3 -IB maintain.py verify speaker` 做可选的声纹体检。只在该命令下，`maintenance/verify.py` 给隔离进程传递固定的 CAM++ 组件子目录。测试 `tests/measure_audio.py --speaker` 只复制 `install_speaker.FILES` 所列模型与运行库，检查普通文件、链接、权限、长度及散列。在全新临时目录内合成参考音并走录入、复核、编码和解码流程。不读取用户声纹，不下载。缺失或变化时返回 `speaker_component_unavailable`。该项独立于 `verify full`。

`extra_ms` 对比“主体句加轻声”与“只说主体句”的成品时长差，单位为毫秒。同音色更正 `own` 要多留 600 至 1,400 毫秒。异声 `other` 和过短的单字 `short` 要有对应过滤证据，时长差绝对值不超过 100 毫秒。少量时差来自结尾落点与拼接，不能单凭时长判定说话人。界面用 `short_ms` 展示短句略过量，右键试听列表中与时长、大小分行呈现。不要累加重叠统计。

1. **没开始或突然停止**　桌面走 `desktop/capture.js` 和 `desktop/audio-processor.js`，面板在 `ui/panel.js` 另有采集逻辑。分别检查设备授权、音频上下文、工作线程和备用处理器、最后一帧时间、隐藏与释放。只有首帧入缓冲后才显示计时。等待设备 6 秒后，只在权限已授予且再等 10 秒仍无设备时提示超时。权限弹窗可以继续等待。迟到的权限结果也要关闭轨道。停止时立即释放设备，按同一消息端口的先后顺序收完已排队的数据，等不到回执时提示末尾风险。普通中断可能保存已收到的部分并提示用户，声纹参考音不能作为普通附件重试。复测 `test_capture.cjs` 及两个界面。
2. **短词、词头或词尾丢失**　`speech.process` 输入为 16 kHz 单声道 S16LE。`voice_vad.segments` 给出以采样点计的左闭右开区间，空列表代表没有检测到人声，异常代表检测失败。检查 `_detect_with` 对最前面 512 毫秒内轻声的复核。尾部用 `_quiet_tail` 对最后约两秒内、有停顿和初始证据的轻声做独立复核，需通过显著性与电平变化检查。补检看 `_recover`。用 `_quiet_candidates` 在不同噪声底和停顿长度上寻找语音起伏，`_confirmed` 对同一原声用两档目标增益与错开的帧位置复核，两档都限制在 64 倍以内，交集至少 96 毫秒。普通裁剪可借用两侧最多各 80 毫秒上下文，映射时丢弃。复用同一模型会话，独立初始化循环状态。合成前缀不能写入成品，不能扩张已选说话人范围。先测 `test_voice_vad.py`，再检查 `speech._trim_ranges` 的留白排序、合并及 `speech.trim` 的拼接和淡化。声纹筛选后不再向两侧补原声，以免带回已排除的声音。
3. **只在开声纹时漏收**　`speaker/voiceprint.py` 的 `match`、`boundary` 与 `foreign_edge` 检查最短语音、滑窗、阈值与边界。录入时用 `purpose="enroll"` 跳过补检。匹配时 `purpose="match"` 会标注新补检区间的序号。通过 `--recovered` 传递，严格核对其与区间顺序一致。新片段最长一个 1.8 秒窗口，单独用原始采样复核，余弦相似度至少 0.70。超过 750 毫秒时由 `recovery_probes` 用均匀分布的 550 毫秒子窗口覆盖首尾和中间，每个都要达到原匹配阈值加 0.07。不能跟相邻片段合并凑时长。对照 `short_ms`、`removed_ms`、`uncertain_ms`，三者可能重叠，不能相加推算丢字数。保存时核对录制开始时的声纹版本，原生准备时再次匹配 `profile_hash`。设置变更或组件异常时禁止静默退回未筛选音频。复测 `test_speaker.py` 和 `test_voice_core.py`。
4. **失真、文件太大或时长异常**　检查 `speech.denoise` 的本机滤波、10 毫秒分帧和尾帧补齐。滤波器不可用或超时时只回退到已筛选的样本。再查 `speech._boost` 的独立轻声增益（只在连续 80 毫秒低峰值且低均方根电平处切换，通常上限 4 倍。峰值 17 至 499、最长 2 秒并通过 `voice_dynamics` 的极轻片段上限 16 倍，目标峰值不超过 2,000）和 `speech.encode` 的一次 Opus 编码。分别核对输入时长、保留时长和实际解码时长。码率影响体积，裁剪影响时长。识别准确度还要单独对照用户确认的原句，不能从音量推断。

普通模式在已有主语音时，还会在低频干扰中检查候选短词，并把短词检测网格错开 5 毫秒复核。复核只增加选区，不会用滤波副本替换录音。检查 `_hum_corrections`、`_fresh_hum_words`、`_recover` 与 `tests/test_voice_vad.py`。这些额外步骤会延长处理时间。声纹匹配、录入和完整录音不走这两项补检。

## 原音、归属与清理

- `server.call` 区分面板操作和模型工具。保存、试听、列举、删除、声纹操作都留在应用侧。`storage.opened` 对共有根目录加锁，`Store` 校验文件身份和内容哈希。相同来源可重试，不能收编同名外部文件。移出草稿与删除原音是不同操作。
- `handoff.prepare` 只释放本次选定的全局录音。`landing` 缺失代表尚未准备，空串代表待认领，对话哈希代表已归属。首次有效的 `voice_listen` 在锁内核验文件后提交归属和轮次。仅通过原生附件发送的录音可一直保持待认领。通过输入框找回会置 `keep`，避免早结束的其他草稿删掉仍需要的文件。
- `hooks/hooks.json` 只在 `SessionEnd` 触发 `cleanup.py`。先查信任状态、主会话结束条件和保留标记。工具路径核对轮次、用户请求、音频哈希、后续回答和成功结束。原生路径还依赖 `desktop/transport.js` 的音频模型目录与 `native_receipt.py` 的路径顺序、模型、历史来源及回答证据。缺少目录时仍可加入草稿，但不能据此清理。CLI 0.177.4 在续聊时可能省略当轮的 `thread_settings_applied`，此时保留该轮本地副本。不沿用上轮设置做删除证明。缺失轮次起点的复用引用也会撤销对应的早期清理许可。
- 读回执期间放开录音库的锁。删除前重新加锁，在同一把锁内核对两个目录的认领记录、复用时间、历史文件与音频。不得在最后清点与删除之间释放锁。目录和同内容索引的文件状态也用于识别同步软件引入的变化。外部程序不遵守声笺的锁，恢复数据前应暂停同步。遇到中断、证据不足或时间预算耗尽时保留文件。用隔离夹具复测 `test_cleanup.py`、`test_native_cleanup.py`、`test_voice_edges.py`、`test_shared_drafts.py` 和 `test_voice_privacy.py`。不要拿真实会话手工跑删除钩子。

浏览器测试模拟宿主编辑器，传输测试使用隔离的本机服务和模拟模型。它们无法验证升级后真实桌面的位置、实际设备收音或模型听懂了多少。报告时分开标明测试层次和跳过项。

备用面板的浏览器测试失败时先看报告的 `panel`。首击没有到达（`missed_click`）、授权等待或拒绝（`permission`）、已有轨道但录音仍在启动（`starting`）和断流（`interrupted`）需要分别排查。时钟格式异常（`invalid_clock`）先检查界面。预期时长不足（`too_short`）先核对采集与文件的原始时长。类别只提供排查线索，详细日志只在隔离的合成测试里使用。

## 新窗口和维护工具

- **找不到项目**　`skills/maintain-voice-notes/` 负责定位与维护，`skills/test-voice-notes/` 负责试录。检查 `maintenance/links.py` 的用户链接、`maintenance/catalog.py` 的实际来源与可见性。`tests/test_maint_windows.py` 用临时账号测试跨目录发现和首条输入。
- **状态看似正常但运行结果不同**　`maintenance/doctor.py` 对比注册源与插件缓存，`maintenance/desktop_check.py` 对比启动图标、构建和嵌入快照。核对用户实际启动的入口。变更权限或改设置之前先复现。
- **录音听不清**　`maintenance/audio.py` 读取明确指定的单个文件并给出汇总，`maintenance/compare.py` 只比较确认过的两份文本。均无法从成品恢复已剪掉的声音。新功能要用人工生成的数据测试。
- **验证或打包失败**　`maintenance/verify.py` 定义可选套件，使用 `maintenance/bundle.py` 的相同审核清单与指纹。先区分依赖缺失、清单漂移、失败位置和并行改动。`tests/test_maint_release.py` 在空白配置中走安装、备份、复原和撤销。

## 1.7 的草稿与恢复

新对话侧栏用每份草稿自己的 `draftId`，只有相同草稿可直接重试。另一份草稿如需同段，应在原件被认领前明确创建独立副本。保留标记不改变对话归属。整批准备先写入 `.prepare-v1`，在锁内回滚中断操作。维护工具的单条检查遇到待恢复日志会跳过。回归见 `test_start.py`、`test_store17.py`。记录尾部出现新引用、中止、重复来源或不明状态时优先留存。

清除和卸载声纹由面板传入已确认版本，持锁核验。普通模式遇到嘶声且原检测已有弱人声证据时会对未通过的候选再做七点平均复核，只使用检测副本。声纹筛选和完整录音不使用这一步。

1.7.1 在进程内回滚时仅接纳能验证的额外保留标记。重开后如有保留冲突，先按[恢复步骤](UPGRADE.md#准备录音中断后有保留冲突)只读检查，再决定是否线下修复。`handoff.py` 的两个维护选项未注册为模型工具。多条回执复用同一历史序号、迟到错误或来源不明时，清理应多保留文件。

## 重新生成测试音频

从项目根执行 `python3 -IB tests/generate_fixtures.py ../新合成样本`，目标目录需尚不存在。脚本用 eSpeak NG 离线合成两句普通话，固定时长，规范容器时间与轨道编号。用 `maintenance/bundle.py` 的 PINNED 对比散列。版本见生成脚本。不要用真人录音替换。新样本与旧版样本不同，比较算法时两边必须使用相同输入。
