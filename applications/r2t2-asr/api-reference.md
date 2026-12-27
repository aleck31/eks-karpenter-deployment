# R2T2 ASR 接口参考

遵循 OpenAI Audio API 的 [`/v1/audio/transcriptions`](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions)
与 Realtime API（GA）的[转写会话](https://developers.openai.com/api/docs/guides/realtime-transcription)。
可直接使用官方 SDK：`OpenAI(base_url="https://<host>/v1", api_key="<任意>")`，实时会话为 `wss://<host>/v1/realtime`（443，不带端口）。
只接受 HTTPS：`<host>` 须为证书覆盖的自定义域名，ALB 默认的 `*.elb.amazonaws.com` 名字证书不匹配。

## 认证

与 OpenAI 相同：`Authorization: Bearer <API key>`，SDK 的 `api_key` 即此值。WebSocket 同样用该请求头；
浏览器无法设置 WebSocket 请求头，可按 OpenAI 的做法改用子协议
`["realtime", "openai-insecure-api-key.<API key>"]`。`/health`、`/ready` 不需要 key。

缺失或错误时返回 401，带 `WWW-Authenticate: Bearer`，`error.code` 为 `missing_api_key` 或
`invalid_api_key`。WebSocket 在握手阶段即返回 401，不建立连接。

**兼容基线**：OpenAI 官方 API Reference 的 GA 规范（按 2026-10 对齐），已用 `openai`
Python SDK **3.31.0** 实测 HTTP 与 Realtime 两种接口。Realtime 只实现 GA 协议
（`session.update` + `session.type: "transcription"`）；Beta 协议
（`OpenAI-Beta: realtime=v1` 头、`transcription_session.update` 事件）不支持，
后者返回 `invalid_event` 错误。

与 OpenAI 的差异见文末。

## 选哪种用法

FLEURS 普通话 / 英文实测字错误率（`openai` Python SDK 3.31.0，测法与明细见
[deployment-guide.md](deployment-guide.md#实测fleurs-普通话--英文)）：

| 用法 | 中文短句 | 英文短句 | 中文长段 | 英文长段 |
|------|------|------|------|------|
| HTTP 批处理 | 5.56% | 7.44% | 6.26% | 5.80% |
| 实时，server_vad 默认参数 | 5.50% | 8.61% | 6.26% | 8.07% |
| 实时，客户端 commit | 5.62% | 8.82% | 6.63% | 11.39% |

- 录音已完整在手：用 HTTP，英文明显更准。
- 实时：用 server_vad 默认参数（`silence_duration_ms` 500）。客户端 commit 的长段
  明显更差；只在需要自己控制轮次边界时用。
- 实时首字约 1.4-2.4 秒，轮次结束后约 0.3-0.4 秒给出 `completed`；delta 只追加、不回改。
- 调大 `silence_duration_ms` 会让轮次更长、`completed` 更晚；在中文测试句上 500 与
  1300 ms 识别结果相同，更大的值未在 FLEURS 上测过。

## POST /v1/audio/transcriptions

multipart/form-data：

| 字段 | 说明 |
|------|------|
| `file` | 必填。音频文件，格式见下方“上传格式” |
| `model` | 接受并忽略（只有一个模型） |
| `language` | ISO-639-1/3 代码：`zh`、`en`（及 `cmn`、`zh-cn` 等）；不填自动识别 |
| `prompt` | 上下文提示，传给模型 |
| `response_format` | `json`（默认）、`text`、`verbose_json`、`srt`、`vtt`、`diarized_json` |
| `stream` | `true` 时以 SSE 返回（`json`、`text`、`diarized_json`）；`diarized_json` 见[流式返回](#流式返回stream) |
| `stream_progress` | 扩展，仅 `stream` + `diarized_json`。`true` 时加发进度事件 |
| `temperature` | 接受并忽略（贪心解码） |
| `timestamp_granularities[]` | `segment`（默认）、`word`，可同时给；仅 `verbose_json`。`word` 时返回 `words` |
| `chunking_strategy` | 接受并忽略：上传总是在停顿处切段识别 |
| `max_speakers` | 扩展，仅 `diarized_json`。1-8，可能发言的最多人数；多出的说话人并入最相近的一位。给出时不按声纹补分 8 人以上 |
| `known_speaker_names[]` / `known_speaker_references[]` | 尚不支持，给出时返回 400；认人用下面的 `speaker_candidates` |
| `speaker_candidates` | 扩展，仅 `diarized_json`。候选声纹 JSON，见[说话人识别](#说话人识别扩展) |
| `speaker_embeddings` | 扩展，仅 `diarized_json`。`true` 时每个说话人返回声纹向量 |

响应：

```json
{"text": "……", "usage": {"type": "duration", "seconds": 83}}
```

`verbose_json` 另含 `task`、`language`、`duration` 与 `segments`（`id`、`start`、`end`、`text`）；
`timestamp_granularities[]=word` 时另含 `words`（`word`、`start`、`end`，单位秒）。长度无上限。

`verbose_json` / `srt` / `vtt` 的 `segments` 是**字幕粒度**：按识别文本的句末标点切句，
超过 7 秒的句子再在逗号或词间停顿处切开；起止时间取该段首词与末词的强制对齐时间。
`words` 的单位是中文单字、英文单词，不含标点；时间分辨率 80 ms。识别仍按停顿切成
10-30 秒的段进行（切短会降低准确率），对齐在识别之后另做一遍，每分钟音频约增加 0.15 秒。
部署未加载对齐模型时，`segments` 退回识别段，请求 `word` 返回 400 `unsupported_value`。

```json
{"task": "transcribe", "language": "chinese", "duration": 72.18, "text": "……",
 "words": [{"word": "州", "start": 1.36, "end": 1.6}, …],
 "segments": [{"id": 0, "start": 1.36, "end": 5.44, "text": "州长办公室表示，伤者中有十九人是警察。"}, …],
 "usage": {"type": "duration", "seconds": 73}}
```

### 上传格式

服务端用 ffmpeg 4.4 解码，统一转成 16 kHz 单声道 16-bit 再识别；`/v1/audio/transcriptions` 与 `/v1/audio/alignments` 相同。实测可用：WAV（16-bit、float32）、AIFF、FLAC、CAF（PCM、ALAC）、MP3、M4A/AAC、Ogg Opus、WebM Opus。

- 已有的音频按原格式上传即可，先转成 WAV 不会提高准确率；有损音频不要再转一次有损格式。
- 新录音建议 Opus（Ogg 或 WebM 封装）32 kbps，约 0.24 MB/分钟；英文内容多时用 48 kbps。要零风险就用 FLAC 或 CAF/ALAC。MP3 要到 64 kbps 才与无损持平，体积约为 Opus 48k 的两倍。

有损编码对准确率的影响（FLEURS 朗读 86 个文件，中英各半，线上服务；体积相对 16 kHz 单声道 WAV）：

| 编码 | 中文字错率 | 英文词错率 | 体积 |
|------|-----------|-----------|------|
| WAV（无损） | 6.08% | 7.16% | 100% |
| Opus 16k | 5.96% | 8.01% | 5.3% |
| Opus 24k | 5.96% | 7.94% | 7.7% |
| Opus 32k | 5.88% | 7.87% | 9.9% |
| Opus 48k | 6.16% | 6.95% | 14.2% |
| MP3 32k | 5.96% | 8.01% | 12.6% |
| MP3 64k | 5.63% | 7.23% | 25.2% |
| MP3 128k | 5.63% | 6.60% | 50.4% |

小于 1 个百分点的差别在噪声范围内（有损输入的轻微变化本身会改变个别识别结果）。中文各档无差别；英文在 32 kbps 及以下高约 0.8 个百分点。FLEURS 是安静环境的朗读，带噪声、回声或多人重叠的会议录音受低码率影响可能更大。

### diarized_json：说话人分离

与 OpenAI `gpt-4o-transcribe-diarize` 的返回形状相同：

```json
{"task": "transcribe", "duration": 4507.1, "text": "……",
 "segments": [{"type": "transcript.text.segment", "id": "seg_0", "start": 1.36, "end": 5.44,
               "text": "州长办公室表示，伤者中有十九人是警察。", "speaker": "A"}, …],
 "usage": {"type": "duration", "seconds": 4508}}
```

- `speaker` 为 `A`、`B`、…，按首次发言的顺序编号；同一录音内同一人始终是同一字母。
- 每个识别出的词归给当时正在说话的人（多人重叠时取覆盖该词最多的一位，无人时取最近的一段），
  段在句末和说话人切换处断开，超过 7 秒再按逗号或停顿切，与 `verbose_json` 的字幕段一致。
- **超过 8 人**：模型只有 8 个输出通道。8 个通道都用上时（未给 `max_speakers`），整个文件的语音按声纹
  （ReDimNet2 B3）再聚类一遍：每个通道保留说得最多的那个声音；通道里的其他声音和长于 1 秒却不在任何通道里的
  语音，归给声音相近的说话人；不像任何人且合计 30 秒以上的分出新字母（`I`、`J`、…）；仍对不上的记为
  `"unknown"`。此时响应顶层多一个 `warnings`（见下）。补分靠声纹，不如 8 人以内准确。实测
  AliMeeting 拼接的 9–12 人录音，超出 8 人的说话人有 87% 的语音记在本人字母上，12% 记在别人名下。通道没用满的录音不做这一步。
  会议的本地与远端两侧仍建议分别作为两个文件提交。
- 远端声音若被本地麦克风再次录入（未做回声消除的混合音轨），同一人会被拆成两个同时发言的
  说话人。
- 两人同时说话时只有一份文字稿，较轻的一方通常识别不出来，因而也无法归属。
- 耗时：说话人分离在 CPU 上与识别并行，总耗时约为二者中较长的一个；实测 64 分钟录音 100 秒，75 分钟 104 秒。
  8 个通道用满时声纹聚类另加时间：实测 39 分钟录音 27 秒，2 小时左右 80–100 秒。
- 部署未启用说话人分离时返回 400 `unsupported_value`。

#### 流式返回（stream）

长录音请用 `stream=true`。非流式请求在处理完之前不回任何字节（2 小时录音约 6 分钟，排队时更久），链路上的代理或网关可能在约 5 分钟空闲后掐断连接。

```
: ping

data: {"type": "transcript.text.delta", "delta": "……", "segment_id": "seg_0"}

data: {"type": "transcript.text.segment", "id": "seg_0", "start": 1.36, "end": 5.44, "text": "……", "speaker": "A"}

…

data: {"type": "transcript.text.done", "task": "transcribe", "text": "……", "segments": […], "usage": {…}, …}
```

- 收完上传并通过参数校验后立即返回响应头，解码、排队、识别、分离期间每 10 秒发一行 SSE 注释 `: ping`，标准 SSE 客户端会忽略它。
- 事件类型与 OpenAI 一致。说话人要读完整个文件才能确定，所以全部段落在最后一起发出，不是边识别边发。
- `transcript.text.done` 带完整的非流式响应（含 `segments`、`warnings`、`speakers` 等），只读这一个事件即可。除 `text`、`usage` 外的字段是扩展。
- 参数错误仍是 400。响应头发出后的失败（包括音频无法解码）以 `{"type": "error", "error": {…}}` 事件给出，`error` 与非流式错误体相同，HTTP 状态是 200。
- 客户端断开后服务端停止识别；已在做的说话人分离会做完。

`stream_progress=true` 时每 10 秒另发一个 `x_progress` 事件（OpenAI 没有这个类型，默认不发）：

```json
{"type": "x_progress", "stage": "diarizing", "completed": 120, "total": 281}
```

| `stage` | 含义 | `completed` / `total` |
|---|---|---|
| `preparing` | 解码、语音检测，音频正在交给说话人分离 | 无 |
| `queued` | 前面有别的录音在做说话人分离 | 无 |
| `diarizing` | 说话人分离 | 处理过的音频块（开头提特征时没有） |
| `matching_voices` | 超过 8 人时按声纹聚类 | 提取过声纹的窗口 |
| `transcribing` | 分离已完成，识别还在进行 | 识别完的段 |
| `finishing` | 对齐、断句、声纹结果 | 无 |

计数只在各自阶段内有效，阶段之间不能换算成总百分比。

**与 OpenAI 规范的差异**（只在 8 个通道用满时出现）：

```json
{"task": "transcribe", "duration": 4500.0, "text": "……",
 "segments": [{"type": "transcript.text.segment", "id": "seg_7", "start": 61.2, "end": 63.0,
               "text": "……", "speaker": "unknown"}, …],
 "usage": {"type": "duration", "seconds": 4500},
 "warnings": [{"code": "speaker_limit_reached",
               "message": "Speaker limit (8) reached; further speakers are told apart by voice, unmatched speech is labelled \"unknown\"."}]}
```

- `speaker: "unknown"` 类型仍是字符串，SDK 照常解析；但 OpenAI 文档只说标签是 `A`、`B`、…
  或 `known_speaker_names[]` 中的名字。按字母推算人数或下标的客户端需把 `unknown` 单独处理；
  它代表所有未能归属的人，不是一个人。
- `warnings` 是扩展字段，OpenAI 的 `TranscriptionDiarized` 没有。openai-python 的模型允许额外字段
  （`resp.warnings` 或 `resp.model_extra["warnings"]`），openai-go 在 `resp.JSON.ExtraFields["warnings"]`；
  严格按 schema 拒绝未知字段的客户端会出错。

## 说话人识别（扩展）

认出一段语音是候选中的谁。服务端**不保存声纹、不分配 ID、不知道姓名**：调用方登记声纹并保存“ID ↔ 向量 ↔ 人”，每次请求带上候选。本节接口和字段都不属于 OpenAI 规范；不带候选时行为不变。声纹只是提示，不能当身份认证（不防录音重放和语音合成）。

### 登记：POST /v1/speakers/embeddings

| 字段 | 说明 |
|------|------|
| `file` | 必填。格式同上传格式 |
| `segments` | 可选。`{"张三": [[开始, 结束], …], "李四": [...]}`（秒），每个键返回一个向量；不给时整个文件返回一个 |

```json
{"model": "redimnet2-b3-vb2+vox2+cnc2-lm-v1", "dimension": 192, "encoding": "base64_float32_le", "normalized": true,
 "embeddings": [{"label": "张三", "speech_seconds": 14.2, "embedding": "AAAA…"},
                {"label": "李四", "speech_seconds": 0.8, "embedding": null}]}
```

只计语音部分（静音不算），每个向量最多用最长的 60 秒语音；语音不足 2 秒时 `embedding` 为 `null`。向量是 192 个 little-endian float32 的 base64，已归一化。建议每人用实际使用的设备和距离各录几段。

### 候选格式

```json
[{"id": "spk_01", "embeddings": [{"model": "redimnet2-b3-vb2+vox2+cnc2-lm-v1", "embedding": "AAAA…"}]}]
```

最多 200 个 ID，每个 ID 1–5 个向量（取最像的一个打分）。`model` 与服务当前版本不同的向量被忽略，并在 `ignored_candidates` 中返回（`[{"id": "spk_01", "vectors": 1}]`）；全部不同时结果为 `unavailable`（`model_mismatch`）。模型更换后需用原录音重新登记。

### 结果

实时和文件用同一套字段：

| 字段 | 说明 |
|------|------|
| `status` | `matched`、`uncertain`、`unknown`、`unavailable` |
| `reason` | `uncertain`：`too_short`（语音不足 1 秒）、`borderline_score`、`close_candidates`；`unavailable`：`model_mismatch`、`invalid_candidates`、`compute_failed`、`timeout`；否则 `null` |
| `speaker` | 仅 `matched`：`{"id", "score"}` |
| `candidates` | 前 3 名 `{"id", "score"}`，`uncertain`、`unknown` 也给，可用于提示“可能是谁” |
| `speech_seconds` | 用于判断的语音时长 |
| `embedding` | 仅要求返回时：本段声纹；语音不足 2 秒为 `null` |

分数是余弦相似度，不是概率。门槛在服务端，随语音时长和候选人数提高：按陌生人误认约 1% 取 `matched`，约 5% 取 `borderline_score` 下限。**识别出任何问题都不会让转录失败。**

**文件**（`diarized_json` + `speaker_candidates` / `speaker_embeddings`）：响应顶层增加 `speakers`（每个说话人标签一条，字段同上加 `label`）、`speaker_model`、`ignored_candidates`。`segments[].speaker` 仍是 A、B、…；超过 8 人时的 `"unknown"` 不在 `speakers` 中。两个标签匹配到同一个 ID 时都照常返回，是否合并由调用方决定。按每个说话人无重叠部分的语音（最多 60 秒）比对。候选超过约 1 MB 时仍可作表单字段上传（上限 4 MB）。

**实时**：`session.update` 的 `session` 中带 `x_speaker`：

```json
{"type": "session.update", "session": {"type": "transcription",
  "x_speaker": {"candidates": [...], "return_embedding": false}}}
```

`session.updated` 回显 `x_speaker: {"model", "candidates": 有效人数, "ignored_candidates", "error", "return_embedding"}`；候选有问题时不发 `error` 事件，会话照常。之后**每次 `commit` 恰好返回一条** `x_speaker.completed`，合并上次 commit（或 clear）以来的语音（取最近 30 秒内最长的部分，合计至多 10 秒），排在本次 commit 的 `…transcription.completed` 之后；用 `server_vad` 时也要在一句话说完时 `commit`（没有新语音也可以），1 秒内算不完返回 `unavailable` / `timeout`。`x_speaker: null` 关闭。

```json
{"type": "x_speaker.completed", "item_ids": ["item_a", "item_b"], "model": "redimnet2-b3-vb2+vox2+cnc2-lm-v1",
 "ignored_candidates": [], "status": "matched", "reason": null, "speech_seconds": 3.8,
 "speaker": {"id": "spk_01", "score": 0.566},
 "candidates": [{"id": "spk_01", "score": 0.566}, {"id": "spk_02", "score": 0.401}]}
```

openai-python 收到未知事件不报错，但会解析成别的事件类型，应按 `event.type` 判断。

延迟（线上实测 30 次，1–6 秒语音，服务空闲时）：`x_speaker.completed` 比本次最后一条转录完成晚 P50 135 ms、P95 219 ms；从客户端发出 `commit` 算起 P50 353 ms、P95 436 ms。同时有长录音在做说话人分离时会更慢，不要把这些数当硬截止：超时上限 1 秒，到时返回 `unavailable` / `timeout`。

### 效果参考

会议录音、跨场次实测（可作成员的只有 17 人，样本偏小）：陌生人误认 1% 时，单句 1 / 2 / 3 秒认对 59% / 78% / 82%，整场比对 44 个候选时 87%。0.5 秒约 31%。近处录音登记、远处使用会明显下降。

## POST /v1/audio/alignments（扩展）

已知文本的强制对齐：给出音频与其中说的文本，返回每句、每词的时间。**不做识别**，
返回的文字就是传入的文本，不会出现识别错误。用于给合成语音或已有文稿的录音配字幕、
跟读高亮。OpenAI 没有对应接口。

| 字段 | 说明 |
|------|------|
| `file` | 必填。音频文件，格式见上文“上传格式” |
| `text` | 必填。音频中说的文本，可含标点（用于切句） |
| `language` | `zh`、`en`；不填按文本是否含汉字判断 |
| `response_format` | `json`（默认）、`srt`、`vtt` |
| `timestamp_granularities[]` | `segment`（默认）、`word`，可同时给 |

```json
{"duration": 14.6, "language": "zh", "text": "……",
 "segments": [{"id": 0, "start": 0.0, "end": 3.12, "text": "有一种说法认为，早起的人效率更高。"}, …],
 "words": [{"word": "有", "start": 0.0, "end": 0.24}, …]}
```

- `segments` 的切法与转写相同（句末标点，超 7 秒再按逗号或停顿切）。
- 同步返回：14.6 秒合成语音约 1.3 秒，72 秒录音约 0.8 秒，150 秒约 4 秒。
- 超过 90 秒的音频分窗对齐：先识别、用识别结果确定文本在各窗的位置，再在每窗内
  对齐给定文本。整段直接对齐在 217 秒处已漂移约 9 秒。
- 文本须与所说内容一致。不一致处（如文本写 `nineteen`、实际说 `19`，或文本有
  音频里没有的话）时间会偏，偏差局限在不一致的附近。
- 未加载对齐模型时返回 503 `aligner_unavailable`。

错误体为 `{"error": {"message", "type", "param", "code"}}`。后端不可用时返回 503 与 `Retry-After`。

## WS /v1/realtime（转写会话）

连接后收到 `session.created`。会话默认值即 GA 默认：`audio/pcm` 24 kHz、`server_vad`。

```json
{"type": "session.update", "session": {
  "type": "transcription",
  "audio": {"input": {
    "format": {"type": "audio/pcm", "rate": 24000},
    "transcription": {"model": "gpt-4o-transcribe", "language": "zh", "prompt": ""},
    "turn_detection": {"type": "server_vad", "silence_duration_ms": 500}
  }}
}}
```

| 字段 | 说明 |
|------|------|
| `format` | 仅 `audio/pcm`，`rate` 为 24000 或 16000 |
| `transcription.language` / `languages` | `zh`、`en`；二者只能给一个，多种语言时自动识别 |
| `transcription.prompt` | 上下文提示 |
| `turn_detection` | `{"type": "server_vad", ...}` 或 `null`（客户端 commit） |
| `turn_detection.silence_duration_ms` | 静音多久结束一轮，默认 **500**（同 OpenAI）。语音后收到这么长的静音即结束（VAD 自身约 70 ms 的检测延迟已扣除，故比设定值短约 70 ms 的停顿也可能断轮）。调大则轮次更长、`completed` 更晚，delta 不受影响 |
| `turn_detection.prefix_padding_ms` | 接受并回显，默认 300。轮次音频首尾相接，前一轮结束点之后的音频全部归下一轮，不会丢段首 |
| `turn_detection.threshold` | FireRed VAD 的语音概率阈值，默认 0.4 |

### 客户端事件

| 事件 | 说明 |
|------|------|
| `session.update` | 见上 |
| `input_audio_buffer.append` | `{"audio": "<base64 PCM16>"}` |
| `input_audio_buffer.commit` | 结束当前轮次；buffer 为空时返回 `input_audio_buffer_commit_empty` 错误 |
| `input_audio_buffer.clear` | 丢弃当前轮次，回复 `input_audio_buffer.cleared` |

### 服务端事件

| 事件 | 说明 |
|------|------|
| `session.created` / `session.updated` | 当前会话配置 |
| `input_audio_buffer.speech_started` / `speech_stopped` | 带 `audio_start_ms` / `audio_end_ms`、`item_id`。时间为客户端音频中的位置（commit 时内部补的静音不计入），长会话不漂移；`audio_end_ms` 是语音结束处，事件本身在其后 `silence_duration_ms` 才发出。`speech_started` 带的是它开启的那一轮的 `item_id`，在上一轮 `completed` 之后发出 |
| `input_audio_buffer.committed` | 轮次提交（客户端 commit 或 VAD），带 `item_id`、`previous_item_id` |
| `conversation.item.input_audio_transcription.delta` | `item_id`、`content_index`、`delta` |
| `conversation.item.input_audio_transcription.completed` | `item_id`、`content_index`、`transcript`、`languages: [{"code": "zh"}]` |
| `error` | `error: {type, code, message, param, event_id}`；`backend_unavailable` 后以 1013 关闭 |

所有服务端事件带 `event_id`。用 `item_id` 把 delta、committed、completed 对应到同一轮次。

**长轮次的切分**：一轮连续说话超过 15 秒后，在第一个语音概率低于阈值的帧（词间或句间的短停顿）切开；到 20 秒仍无停顿，则在最后 1 秒内语音概率最低处切开（这 1 秒在切点确定前暂不解码，delta 会晚到至多约 1.5 秒）。切开处被切的一轮先 `speech_stopped`（`audio_end_ms` 为切点）再 `completed`（无识别文字时 `transcript` 为空），之后才是下一轮的 `speech_started`；话没停时它的 `audio_start_ms` 就等于切点，若切点处其实是一段停顿的开头，则取停顿后真正开口的位置。只在 `server_vad` 下切分；`turn_detection: null` 时由客户端 commit 决定。

VAD 每攒够 50 ms 音频运行一次；客户端停止发送 100 ms 后会把剩余音频也跑完，所以轮次在静音收齐后至多约 100 ms 内结束。

## 与 OpenAI 的差异

- **delta 只追加、不改写**，在说话过程中即开始发送（早于该轮的 committed），`completed.transcript` 等于该轮 delta 依次拼接。
- **`turn_detection: null` 时**，客户端长时间不 commit，服务端会在轮次满 15 秒后的停顿处、或 30 秒时自行提交（发 `committed` 后接 `completed`），以限制单轮计算量。
- 不支持：`audio/pcmu`、`audio/pcma`、`semantic_vad`、`noise_reduction`、`include`（logprobs）、`keywords`、`delay`。字段若出现则忽略，格式与 turn_detection 类型不支持时报错。
- `diarized_json`：超过 8 人时按声纹补分；`known_speaker_names[]` / `known_speaker_references[]` 尚不支持（返回 400），认人用扩展的[说话人识别](#说话人识别扩展)；`chunking_strategy` 忽略；`prompt` 仍然生效（OpenAI 的 diarize 模型不支持）；`max_speakers` 为扩展。
- 仅支持中文与英文。

## 其他

| 接口 | 说明 |
|------|------|
| `GET /v1/models` | 返回 `confucius4-r2t2` |
| `GET /v1/realtime` | 本协议的机器可读说明 |
| `GET /health` | 进程存活；推理引擎故障时 503 |
| `GET /ready` | 模型加载与预热完成前 503 |
