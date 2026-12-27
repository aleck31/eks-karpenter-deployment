# R2T2 ASR 语音识别 (OpenAI 兼容接口)

基于网易有道 [Confucius4-R2T2](https://github.com/netease-youdao/Confucius4-R2T2)
（Qwen3-ASR 架构、为流式重新训练）的语音识别服务，提供 OpenAI Audio API 的
`/v1/audio/transcriptions` 与 Realtime API（GA）转写会话。实时与批处理共用
同一个模型与同一条流式推理路径，单进程、推理引擎约 8.2 GB 显存；另加载强制对齐模型
（Qwen3-ForcedAligner-0.6B，约 2.4 GB），用于词级时间戳、字幕粒度的段和
`/v1/audio/alignments`。

接口、事件与错误码见 [api-reference.md](api-reference.md)。

## 文件结构

```
applications/r2t2-asr/
├── Dockerfile                    # 官方 qwenllm/qwen3-asr 镜像 + R2T2 + FireRed VAD
├── diarizer/Dockerfile           # 说话人分离 sidecar 镜像（NeMo，CPU）
├── base/
│   ├── asr-server.py             # 服务层，以 ConfigMap 挂载，改它无需重建镜像
│   ├── diarizer-server.py        # sidecar 服务，同样以 ConfigMap 挂载
│   ├── r2t2-asr-deployment.yaml  # Deployment + Service；initContainer 下载权重
│   ├── r2t2-asr-ingress.yaml     # ALB HTTPS :443，按主机名路由
│   └── kustomization.yaml
├── overlays/
│   ├── example/                  # 入库：示例取值，供复制
│   └── <env-name>/               # 不入库：真实取值
└── tests/                        # 服务层与 sidecar 单元测试（假模型，不需要 GPU）
```

## 架构

```
客户端 ─ ALB HTTPS :443 ─ asr-server.py (uvicorn)
                      ├ POST /v1/audio/transcriptions ─┐
                      └ WS   /v1/realtime ─────────────┤ Session（每路一个）
                                                       │  └ R2T2 streaming_transcribe（官方实现，原样调用）
                                                       └ Batcher → vllm.LLM.generate（多路合并为一次批调用）
                      ├ POST /v1/audio/alignments ── Qwen3-ForcedAligner（同进程，GPU）
                      ├ verbose_json / srt / vtt 识别后再对齐一遍，切成字幕粒度
                      └ diarized_json 同时调用 diarizer 容器（同 Pod，127.0.0.1:8010，CPU）
                          Nemotron 3 Diarization，结果按词分配说话人；8 个通道用满时按声纹分出更多人
                          说话人识别（speaker_id.py）：同一 sidecar 用 ReDimNet2 B3 提取声纹，不保存
```

**说话人分离为什么是 sidecar**：NeMo 需要 Python ≥ 3.12，ASR 镜像锁定在 3.10；模型在 CPU 上就够快，不占 GPU 槽位与显存。ASR 容器把解码后的录音写到两个容器共享的 emptyDir，把路径交给 sidecar，识别与分离并行，总耗时约为二者中较长的一个。sidecar 一次处理一个录音，特征分块提取，内存不随时长明显增长（3.6 小时峰值 2.2 GiB）。

- **推理算法用官方实现**：`R2T2ASRModel.streaming_transcribe` / `finish_streaming_transcribe`
  不改写；逐块调度（自适应 max_new_tokens、幻觉检测）照官方 `ws_server.py`。
- **Batcher**：官方服务一个进程只服务一路流。这里各路流在线程中调用同步的
  `generate()`，由一个协调线程合并成一次 vLLM 批调用。8 路实测输出与单路
  在 81-85/86 个文件上逐字一致，吞吐为单路的 2.5 倍。
- **R2T2 离线模式不使用**：在 50-80 秒英文音频上整句漏识别。批处理也走流式路径。

## 关键参数（均有环境变量，默认值为实测选定）

| 参数 | 默认 | 依据 |
|------|------|------|
| `ASR_REALTIME_STEP_MS` | 480 | 对比官方 160 ms：准确率相当、首字时间相同、回改更少、GPU 计算约 1/3 |
| `ASR_FILE_STEP_MS` | 2000 | 480-2000 ms 扫描准确率持平，86 个文件耗时 183 s → 84 s |
| `ASR_FILE_PAUSE_CUT_SECONDS` / `_HARD_SECONDS` | 10 / 30 | 批处理：段满 10 s 后遇停顿即切，30 s 强切 |
| `ASR_STREAM_PAUSE_CUT_SECONDS` / `_HARD_SECONDS` | 15 / 30 | 实时、未开 server_vad |
| `ASR_VAD_PAUSE_CUT_SECONDS` / `_HARD_SECONDS` | 0 / 30 | 实时、开 server_vad：每次 VAD 判停都切 |
| `ASR_VAD_SILENCE_MS` | 500 | server_vad 未指定 `silence_duration_ms` 时的静音时长（OpenAI 默认值）。原先沿用 VAD 的 200 ms，逗号处就断轮，轮次碎片化 |
| `R2T2_KV_CACHE_GIB` | 1.5 | 约 14k token；按字节设置，不随显卡型号变化。30 秒段实测 474 token，8 路实时 + 8 段上传全为 30 秒时约 8.2k；低于一个 `max_model_len`（8192）vLLM 拒绝启动 |
| `R2T2_GPU_MEMORY_UTILIZATION` | 0.27 | 设了 KV 字节数后只作启动门槛，略高于引擎实际占用 |
| `ASR_MAX_SESSIONS` | 8 | 实时会话上限，超出时 WebSocket 以 1013 关闭 |
| `ASR_FILE_SEGMENT_CONCURRENCY` | 8 | 所有上传与 `/alignments` 共享的在跑分段数，超出在服务内排队 |
| `ASR_ALIGNER_PATH` | `/models/Qwen3-ForcedAligner-0.6B` | 对齐模型目录；置空则不加载，`segments` 退回识别段 |
| `ASR_ALIGNER_DEVICE` | `cuda` | GPU 上每 12 秒段约 30 ms、占约 2.4 GB；`cpu` 不占显存但每段约 1.4 秒 |
| `ASR_MAX_CUE_SECONDS` | 7 | 字幕段上限，超出的句子按逗号或停顿再切 |
| `ASR_ALIGN_WINDOW_SECONDS` | 90 | `/alignments` 超过此长度分窗。整段对齐 144 秒内误差 < 0.1 秒，217 秒处漂移约 9 秒；窗越长激活显存越大 |
| `DIARIZER_URL` | `http://127.0.0.1:8010` | 说话人分离 sidecar；置空则 `diarized_json` 返回 400 |
| `DIARIZER_THREADS`（sidecar） | 4 | 与容器 CPU 配额一致。实测 RTF 0.023-0.027（75 分钟会议 104 秒），较慢的 CPU 上 0.05。分离期间同 Pod 的实时识别首字延迟不变 |
| `ASR_ALIGNER_KEEP_GIB` | 2.5 | 对齐后 PyTorch 显存缓存超过此值即归还。不归还时几次长窗对齐后从 2.4 涨到 5.6 GiB |

**为什么要切段**：R2T2 每块都把整段从头重新喂一遍，段越长计算越多，且长段在
FLEURS 上会整句漏识别（60 s 段三个文件里两次）。段太短则缺上下文，零碎错误增多。
上表是在 pause_cut 0-30 s 上扫描后选出的没有漏句的设置。

**VAD 只决定切点、不丢音频**：FireRed VAD 对音量敏感（-47 dBFS 的英文录音只认出
6% 的语音）。批处理的段首尾相连；VAD 的输入按 3 秒窗口做增益，模型听到的仍是原音。

**实时切轮在判停点拆块**：VAD 判停时所在的 480 ms 块里可能已有下一句的开头。
早先整块归给正在结束的轮次，下一句首字随之丢失（「这是…」成了「是…」）。现在块在判停点
拆开，前半归本轮、后半归下一轮；结束的轮次另补 0.5 s 静音再收尾，与客户端 commit 一致，
否则末字常不输出（「第一句」成了「第一」）。修正后 FLEURS 12 个文件 server_vad 错误率
11.4% → 6.5%。

## 前置条件

| 依赖 | 说明 |
|------|------|
| GPU NodePool | 见 `gpu/deployment-guide.md`；显存 ≥ 14 GB（含对齐模型），与其他服务共卡时需 Time-Slicing |
| 模型存储 | 一个 RWX 的 PVC（如 EFS），在 overlay 中指定，存放权重与驱动 JIT 缓存 |
| API key Secret | `r2t2-asr-api-keys`，键 `api-keys`，每行一个 key；缺失时 Pod 不启动，见「部署」 |
| AWS Load Balancer Controller | Ingress 在 ALB 上监听 HTTPS 443；与其他服务共享 ALB 时靠主机名区分 |
| 域名与证书 | 一个解析到该 ALB 的自定义主机名，及 ALB 同区域 ACM 中覆盖它的证书，在 overlay 中注入 |

## 构建镜像

基础镜像约 14 GB（解压后约 30 GB），构建机至少留 50 GB 空闲。

```bash
DOCKER_BUILDKIT=1 docker build -t <account>.dkr.ecr.<region>.amazonaws.com/r2t2-asr:<tag> .
DOCKER_BUILDKIT=1 docker build -f diarizer/Dockerfile \
    -t <account>.dkr.ecr.<region>.amazonaws.com/r2t2-asr-diarizer:<tag> .   # 约 2 GB，无需 GPU
# 镜像内跑单元测试（依赖版本与生产一致）
docker run --rm -v $PWD:/src -w /src --entrypoint bash <image> \
    -c "pip install -q pytest==8.4.2 && python3 -m pytest tests -q"
docker push <account>.dkr.ecr.<region>.amazonaws.com/r2t2-asr:<tag>
```

## 部署

```bash
cp -r overlays/example overlays/<env-name>   # 填入账号、namespace、PVC、前缀列表、域名、证书
kubectl config current-context               # 确认目标集群
# API key：不入库，先于 Deployment 创建
python3 -c "import secrets;print('sk-asr-'+secrets.token_urlsafe(16))" > api-keys
kubectl create secret generic r2t2-asr-api-keys -n <ns> --from-file=api-keys=api-keys && rm api-keys
kubectl apply -k overlays/<env-name>
```

- API key：除 `/health`、`/ready` 外的 HTTP 与 WebSocket 请求都要带 key。轮换或增加 key 时更新
  Secret 即可，服务按文件变化重新读取，不必重启（kubelet 同步 Secret 约需 1 分钟）。
  同时保留新旧两行，等调用方切换后再删旧的。

- 首次启动：initContainer 下载权重（R2T2 约 4 GB、FireRed VAD、对齐模型、Nemotron 3 Diarization），版本固定在
  Deployment 中；之后启动约 1.5 分钟，其中预热约 3 秒。
- 显卡驱动的 JIT 缓存放在模型 PVC 的 `cache/r2t2-cuda` 子目录。驱动或 GPU 型号变化后首次
  启动会重新编译（约 50 秒），Pod 就绪前完成，不影响请求。
- 更新策略为 Recreate：先停旧 Pod 再起新 Pod，避免两份模型同时占用显存。

## 实测（FLEURS 普通话 / 英文）

`openai` Python SDK 3.31.0、GA 协议；短句各 40 条，长段各 3 条。字错误率（中文按字、英文按词）：

| 用法 | 中文短句 | 英文短句 | 中文长段 | 英文长段 |
|------|------|------|------|------|
| HTTP 批处理 | 5.56% | 7.44% | 6.26% | 5.80% |
| 实时，server_vad 默认参数 | 5.50% | 8.61% | 6.26% | 8.07% |
| 实时，客户端 commit | 5.62% | 8.82% | 6.63% | 11.39% |

- 实时首字约 1.4-2.4 秒；commit 后约 0.3-0.4 秒给出最终结果；文本只追加、不回改
  （172 次实时会话 delta 拼接均等于 completed）。
- 实时在英文上比批处理高 1-2 个百分点：实时每块 480 ms，批处理每块 2000 ms。
- 长段测试素材是把 8 句不同说话人的录音拼接而成，句间音量差最大超过 50 dB；
  漏句几乎都发生在小声句紧跟大声句的位置。真实的连续录音少有这种落差，
  长音频的结论需用真实会议录音复核。

**字幕时间**（同一批长段，句间为 0.6 秒数字静音，作为句界真值）：

| | 中文 3 个文件 | 英文 3 个文件 |
|---|---|---|
| 转写 `srt`：跨越句间静音的字幕条 | 0 / 38 | 1 / 41 |
| `/alignments`（FLEURS 参考文本）：跨越的字幕条 | 0 / 38 | 3 / 39 |
| 落在静音里的词（转写 / 对齐） | 0 / 790，0 / 767 | 0 / 471，1 / 476 |

FLEURS 英文参考文本与实际读法有出入（如写 `nineteen` 读 `19`），对齐在这些位置附近偏差较大。
修正前：识别段每段 11-13 秒，7.3 秒三句话为一条。

**说话人分离**（AliMeeting Test，每 0.1 秒单人语音检查归属是否正确，即服务按词分配的效果）：

| | 远场 20 场 | 近场 20 场 | 1.1-3.4 小时拼接（7 人） |
|---|---|---|---|
| 归属错误 | 1.82% | 1.43% | 2.28% |
| 说话人混淆（DER 分项） | 0.55% | 0.38% | 0.44% |

同条件下 DiariZen（large-s80-md-v2，GPU）为 2.64% / 1.70% / 2.81%，故选用 Nemotron。

总人数超过 8 时，8 个通道用满后按声纹再聚类。AliMeeting 拼接的 9–12 人录音（4 场，按词归属）：

| | 归属正确 | 记到别人 | `unknown` |
|---|---|---|---|
| 全部语音 | 95.2% | 4.1% | 0.7% |
| 超出 8 人部分 | 86.9% | 11.7% | 1.4% |

阈值只在这些拼接录音上标定过（`diarizer-server.py` 中的常量）。

## 许可

代码 Apache 2.0；模型权重为网易有道模型使用许可：月活超过 1 亿或年营收超过
10 亿元需另行申请授权，且不得用于改进其他 AI 模型（见权重仓库 `MODEL_LICENSE`）。
