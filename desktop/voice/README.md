# macOS 本地语音

本目录用于 Apple 芯片 Mac 的个人试用构建。主程序和哆啦都附带同一个本地朗读器和中英混合识别库，本地朗读固定为小通。朗读内容经标准输入交给本地子进程，取消试听或打断回复时结束相应进程。预览使用同一个朗读器，选择和试听相互独立。

## 资源和复现

- [MeloTTS 中文](https://huggingface.co/myshell-ai/MeloTTS-Chinese) 为原有默认女声，按 MIT 许可分发。
- [Kokoro 82M](https://huggingface.co/hexgrad/Kokoro-82M) v1.0 提供另外八个中文音色。使用 [sherpa-onnx 音色表](https://k2-fsa.github.io/sherpa/onnx/tts/all/Chinese-English/kokoro-multi-lang-v1_0.html) 中的 ID 45 至 52，按 Apache-2.0 许可分发。
- 新增 [X-ASR 中英混合识别](https://huggingface.co/GilgameshWind/X-ASR-zh-en) 160 ms 流式模型，按 Apache-2.0 许可分发。保留先前的 Vosk 唤醒方案。
- 以上转换模型和本地运行库使用 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 的发布资源，下载版本与 SHA-256 固定在 build_reader.py。程序使用两份发音词典，打包时排除不使用的 espeak-ng-data 目录。

从仓库根目录执行以下命令。输出目录须尚未创建，要求 macOS、Xcode 命令行工具和 Python 3.12 以上。

```sh
uv run python desktop/voice/build_reader.py --cache output/reader-cache --output output/reader-bundle
```

将产物中的 Helpers、Frameworks、Resources 合入两个待签名应用各自的 Contents 目录，按项目流程签名并验签。Reader.m 仅接受原版音色和 45 至 52，拒绝其他编号。以下命令只加载模型，不播放或录音。

```sh
output/reader-bundle/Helpers/OctopReader --inspect
output/reader-bundle/Helpers/OctopReader --inspect --voice 50
```

## 转写策略

在主程序头像菜单「语音设置」或哆啦「功能与设置」中展开「转写与业务词」。个人配置按本应用、当前账号保存在本地，主程序与桌宠分开保存。默认业务增强使用当前专家名、选中连接器的显示名称或桌宠业务板块、常用词和人工补充词进行流式识别。词表先拆成模型已知的词元，未知字词不强行加入。负利润场景会纠正“附利润”和“副利润”，保留独立语义的“福利院”和“负利率”。其他定向纠错采用用户写入的“误听=正确”规则。通用模式不使用业务词或纠错规则。原版模式保留原有唤醒及听写入口。主程序中显式选用的其他语音提供方仍按已有设置工作。

普通听写收到结束事件后，保留相同的麦克风采样率处理末尾缓存，切换会话、账号或专家会中止未完成的输入。语音页保持三个控制按钮。业务词表只用于语音识别和明确的转写纠错，不训练模型，不自动从历史聊天抓取内容。

## 千问实时语音（1225 个人体验版）

仅两个 macOS 试用应用标识注册 octopRealtime。主程序只接受本机已绑定的仪表盘主框架，哆啦只接受包内 web/index.html 主框架。两端共用 QwenRealtime.m 和 VoiceStage/qwen.ts。重新构建时用 build_reader.py 生成新版 libOctopASR.dylib，同时更新两个应用的 Frameworks 后再签名。

在「语音设置 → 连接百炼」填入北京地域业务空间 ID 和该空间的 API Key。两端登录同一本地用户 ID 时使用同一个 Mac 登录钥匙串项目，默认音色为四月。两端共享 56 个经接口核验的内置音色，更新时同步 qwenVoices.ts 与 QwenRealtime.m 中的允许列表。凭据仅由原生代码处理，密钥不会返回网页。管理授权可以更换或移除凭据，点选「小通 · 仅用本地语音」可保留授权但关闭云端通话。选择实时音色后立即写入个人试用目录独立的 .voice 文件，两个应用在下次通话时读取。换音色不重写密钥。试听在 response.create 中显式发送朗读指令，不需要麦克风。

点击「语音对话」即可直接说话，不需要唤醒词。WebSocket 固定使用该业务空间的北京地域入口和 qwen3.8-omni-flash-realtime，输入为 16 kHz，输出为 24 kHz。传输内容包括通话音频、启用的词表，以及工具结果中最多 600 个字符的答复摘录，不主动发送历史聊天。两端都用 semantic_vad_ec 自动响应，闲聊不依赖转写完成，也不逐句进入专家会话。只有千问请求 ask_octop 时才匹配当前轮最终转写，由主程序的小通或哆啦当前专家处理业务及记忆请求。工具输出在原通话中回传，空结果不产生语音。小通复用无项目个人会话的记忆；通话不维护独立长期记忆库。两端根据转写事件的 text 和 stash 更新用户字幕，按音频播放进度显示回答，停止和打断时清理。最后一段语音实际播完后保留两分钟连续对话，沉默超时后自动关闭云端连接。通话页仍打开时，下一句由本地识别显示即时字幕，完成后以文字接续对话，无需口令。等待中的专家任务独立进行，空闲超时后不会向云端传输待机音频，同轮结果仍可恢复朗读。

## 本地声纹识别（只听我的声音）

- 使用开源 [3D-Speaker CAM++](https://github.com/modelscope/3D-Speaker)（`3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`，Apache-2.0）和 [Silero VAD](https://github.com/snakers4/silero-vad)（`silero_vad.onnx`，MIT），复用已内置的 `sherpa-onnx` v2.0.4 运行库，模型位于 `Contents/Resources/SpeakerID/`。
- 通过 `libOctopASR.dylib` 中的 `SpeakerGate.m` 注册 `octopSpeaker`（与 `octopRealtime` 同源限制，由 `OctopQwenAttach` 自动挂载）。在「语音设置 → 只听我的声音」录入 3 句短语后自动开启，两端共用本机 `~/.octop-assistant-trial-1225/speaker-<owner>.json`（权限 `0600`，`O_NOFOLLOW` 校验，原子写入）。
- 仅保存 L2 归一化后的 192 维特征向量，不保存原始录音，不上传声纹。未开启或未录入时保持原样零开销。
- 开启后，先经 Silero VAD 与本地 CAM++（余弦阈值 `0.56`）校验人声再放行：千问实时模式下未通过的语音不会发往百炼，通过后补发前置缓冲与当前句并附带静音收尾；空闲期间仅每 10 秒发送极短全零保活帧。本地与待机模式下同样忽略未通过校验的终稿。多人同时重叠说话时仍可能受影响。

按每次 response.done 所含用量和北京地域公开单价估算两端当月开销。计数文件位于个人试用目录，仅保存累计数值。估算达到 30 元后停止本机千问会话。断线、未返回用量、其他应用使用和免费额度都可能使估算与实际账单不符。正式计费以百炼控制台为准。

- [千问实时协议](https://help.aliyun.com/zh/model-studio/realtime)
- [百炼北京地域授权](https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key)
- [百炼模型价格](https://help.aliyun.com/zh/model-studio/model-pricing)

## 同一次语音通话的短期上下文

- 主程序和哆啦分别在当前 VoiceStage 的内存里持有一份 VoiceContext。自动重连、手动重试、麦克风暂停恢复和待机后再开口都会沿用它。挂断、页面隐藏、切换账号或专家、切换会话和卸载时清空。首次绑定小通语音私聊不算切换会话。
- 仅保留最近 12 轮已完成的问答，共约 4,000 字以内。单条超过 800 字时截取首尾，容量达到上限时先丢弃最早的整轮。转写终稿和成功结束的回答就绪、播放队列清空后才保存，不收录工具参数、原始工具结果、插话打断的半句话或试音。
- 每次建立新连接时，把这些文字作为仅供引用的历史资料放入千问的 session.update。旧请求不会作为当前输入触发工具，也不会重放音频；重连前仍在处理的专家结果按原恢复机制交付。自动重连不会把通话记录另存到磁盘或写入长期记忆。千问按实际输入计量这部分上下文。

## 断线恢复与诊断

- 通话中，传输中断、连接或响应超时及短暂服务异常按 1、2、4 秒间隔重连，连续重试最多三次。稳定 60 秒后恢复重试额度。主动挂断、暂停、隐藏页面后停止收音。试听失败、授权问题、额度、限流和本机用量限制不会自动重试。
- 每次连接有独立标识。重连时清除旧音频队列、未完成的转写和旧字幕计时器；断开期间不缓存麦克风音频。手动暂停、挂断、页面隐藏或账户变化都会取消重连。初次接通等待最多 12 秒，音频按采样时长限量，不按设备回调次数判断超时。
- 重连不会重发用户问题。若同一请求仍在执行，保留待答状态；同轮结果可在恢复后朗读一次。若已开始新一轮，则旧结果留在聊天中，不再上传已失效的工具调用 ID，也不打断用户。主程序仅在需要时核对原会话的历史或恢复订阅，保留原有访问权限与审批边界。
- 两端共享本机试用目录下的 qwen-realtime.jsonl，权限为 0600，限 64 KiB。仅记录时间、客户端类别、阶段、有限错误类别、次数、HTTP 与 WebSocket 状态及系统错误码。禁止记录用户标识、请求标识、录音、转写、业务内容、完整错误消息或凭据。
