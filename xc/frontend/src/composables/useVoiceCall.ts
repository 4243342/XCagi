/**
 * 桌面端 AI 语音通话（半双工轮次）：聆听 → 转写 → 对话 → 朗读 → 继续聆听。
 *
 * 与手机端 voice_call_screen 行为对齐：自动断句、静音/免提/挂断、
 * 实时字幕与通话计时。语音识别复用现有 /api/voice/transcribe，
 * 对话复用当前会话的 sendMessage，朗读复用统一 TTS 入口。
 */
import { computed, getCurrentScope, onScopeDispose, ref, type Ref } from 'vue'
import { apiUrl } from '@/utils/apiBase'
import { resolveClientShellId } from '@/utils/clientShell'
import { createVoiceRecognition } from './voiceRecognition'
import {
  speakText,
  pauseSpeaking,
  resumeSpeaking,
} from '@/utils/tts'
import { createCallPlayback, playSystemVoice } from './voiceCallPlayback'
import { plainTextFromChatHtml } from '@/utils/sanitizeHtml'
import {
  hasTranscriptContent,
  isDuplicateTranscript,
  isLowInformationTranscript,
  normalizeVoiceTranscript,
  type TranscriptMemory,
} from '@/utils/voiceTranscript'
import {
  getVoiceSupport,
  recordVoiceCount,
  recordVoiceEvent,
  recordVoiceTiming,
} from '@/utils/voiceDiagnostics'
import { effectivePendingMaxMs, effectiveTurnThreshold } from './voiceTurnSettings'
import type { ChatMessage } from './useChatMessages'
import type { ChatTurnOrigin } from './useChatRequest'
import { readDroppedRoundOutcome } from '@/utils/droppedRoundPresentation'

export type VoiceCallStage =
  | 'connecting'
  | 'listening'
  | 'recognizing'
  | 'thinking'
  | 'speaking'
  | 'muted'
  | 'ended'

interface UseVoiceCallDeps {
  sendMessage: (text: string, onStarted: (turn: ChatTurnOrigin) => void) => Promise<void>
  messages: Ref<ChatMessage[]>
  title?: Ref<string> | string
}

const SILENCE_MS = 800
/** 朗读结束后留一点余量，避免扬声器尾音被麦克风当成新一轮开口。 */
const SPEAK_TAIL_MS = 250
const FAILURE_NOTICE = /请求超时|尚未收到完成回执|连接中断|未标记为成功|请核对原任务|服务暂不可用|处理失败|network error|Network Error|服务暂时不可用/
/** 思考超过这个时长才补一句口头确认，回复快的时候不打扰。 */
const ACK_DELAY_MS = 1_200
/** 等待模型时的口头垫场词：随机挑一句，避免每次都是同一句显得机械。 */
const ACK_LINES = ['嗯，我看看。', '嗯，我想一想。', '我找一下。', '稍等，我确认一下。', '嗯，让我看看。']
const MAX_UTTERANCE_MS = 30_000
const MIN_UTTERANCE_MS = 700
/** 连续有声帧数达到该值才认为真的开口，避免环境噪声单帧触发一轮对话。 */
const VOICED_FRAMES_TO_START = 3
const CALIBRATION_MS = 500
const MIME_CANDIDATES = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4']

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value))
}

function randomAckLine(): string {
  return ACK_LINES[Math.floor(Math.random() * ACK_LINES.length)] ?? ACK_LINES[0]
}

/** ASR 偶发把语种标签当正文输出（<chinese> 等），由 voiceTranscript 统一清洗。 */

/** 纯语气词/附和词：只挂起等待后续，不单独发起一轮对话。 */
const FILLER_ONLY_RE =
  /^(?:(?:嗯|啊|哦|呃|额|唉|诶|好|行|是|对|喂|收到|明白|知道|哈哈|呵呵|ok|okay)[。.!！?？…，,\s]*)+$/i
/** 句尾是连接词/未完成结构：大概率还没说完，先等用户继续。 */
const INCOMPLETE_TAIL_RE =
  /(?:就是|然后|那个|这个|我想|我要|因为|所以|但是|而且|还有|以及|帮我|给你|跟|和|的|地|得)[。.!！?？…，,\s]*$/
/** 有明确目的的信号（提问、动作、查询等）。 */
const INTENT_HINT_RE =
  /[?？]|帮我|给我|请|麻烦|查|找|搜索|提交|创建|新建|打开|生成|导出|删除|修改|添加|设置|查看|统计|计算|多少|什么|怎么|为什么|哪里|哪个|能不能|可不可以|想|需要|要/
/** 插话持续超过该时长即视为真打断，不再等 ASR 分类。 */
const BARGE_CONFIRM_MS = 1_200
const STREAM_READY_TIMEOUT_MS = 1_500
const STREAM_FINAL_TIMEOUT_MS = 1_800
const TURN_UNKNOWN_LINE = '暂时无法确认这轮的结果，请先不要重复操作。可以在原对话中查看进度。'
/** 同一句转写在该窗口内重复出现视为回声/抖动，直接丢弃。 */
const DUPLICATE_TRANSCRIPT_MS = 3_000

function compactText(text: string): string {
  return text.replace(/[。．.!！?？，,、；;：:…~（）()\s]/g, '')
}

function isFillerOnly(text: string): boolean {
  return FILLER_ONLY_RE.test(text.trim())
}

function looksIncomplete(text: string): boolean {
  return INCOMPLETE_TAIL_RE.test(text.trim())
}

function hasIntent(text: string): boolean {
  return INTENT_HINT_RE.test(text)
}

/** Float32 → 16-bit PCM 单声道 WAV（Smart Turn / ASR 的输入格式）。 */
function encodeWav(samples: Float32Array, sampleRate = 16000): Blob {
  const buffer = new ArrayBuffer(44 + samples.length * 2)
  const view = new DataView(buffer)
  const write = (offset: number, text: string) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i))
  }
  write(0, 'RIFF')
  view.setUint32(4, 36 + samples.length * 2, true)
  write(8, 'WAVEfmt ')
  view.setUint32(16, 16, true)
  view.setUint16(20, 1, true)
  view.setUint16(22, 1, true)
  view.setUint32(24, sampleRate, true)
  view.setUint32(28, sampleRate * 2, true)
  view.setUint16(32, 2, true)
  view.setUint16(34, 16, true)
  write(36, 'data')
  view.setUint32(40, samples.length * 2, true)
  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]))
    view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true)
  }
  return new Blob([buffer], { type: 'audio/wav' })
}

/** 把 MediaRecorder 的压缩录音解码成 16 kHz WAV，供本地判停模型使用。 */
async function blobToWav16k(blob: Blob, signal: AbortSignal): Promise<Blob | null> {
  const ctx = new AudioContext()
  const close = () => { void ctx.close().catch(() => undefined) }
  signal.addEventListener('abort', close, { once: true })
  try {
    const bytes = await blob.arrayBuffer()
    signal.throwIfAborted()
    const decoded = await ctx.decodeAudioData(bytes)
    signal.throwIfAborted()
    const targetRate = 16000
    const frames = Math.max(1, Math.ceil(decoded.duration * targetRate))
    const offline = new OfflineAudioContext(1, frames, targetRate)
    const source = offline.createBufferSource()
    source.buffer = decoded
    source.connect(offline.destination)
    source.start()
    const rendered = await offline.startRendering()
    return encodeWav(rendered.getChannelData(0), targetRate)
  } catch {
    return null
  } finally {
    signal.removeEventListener('abort', close)
    if (!signal.aborted) close()
  }
}

function floatToPcm16(samples: Float32Array): ArrayBuffer {
  const buffer = new ArrayBuffer(samples.length * 2)
  const view = new DataView(buffer)
  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]))
    view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true)
  }
  return buffer
}

/** 任意采样率 → 16 kHz PCM16（平台 FunASR 流式输入格式）。 */
function downsampleToPcm16(samples: Float32Array, sampleRate: number): ArrayBuffer {
  const targetRate = 16000
  if (!sampleRate || sampleRate === targetRate) return floatToPcm16(samples)
  const ratio = sampleRate / targetRate
  const length = Math.max(1, Math.floor(samples.length / ratio))
  const out = new Float32Array(length)
  for (let i = 0; i < length; i += 1) {
    const pos = i * ratio
    const index = Math.floor(pos)
    const fraction = pos - index
    const a = samples[index] ?? 0
    const b = samples[index + 1] ?? a
    out[i] = a + (b - a) * fraction
  }
  return floatToPcm16(out)
}

export function useVoiceCall({ sendMessage, messages, title = '通用助手' }: UseVoiceCallDeps) {
  const open = ref(false)
  const stage = ref<VoiceCallStage>('connecting')
  const seconds = ref(0)
  const heardText = ref('')
  /** 流式识别的中间结果：只做字幕预览，不进入对话。 */
  const partialText = ref('')
  const replyText = ref('')
  const errorText = ref('')
  /** 非致命降级提示（流式识别不可用、朗读失败等）。 */
  const noticeText = ref('')
  const muted = ref(false)
  const speakerOn = ref(true)
  const speechPaused = ref(false)
  const playback = createCallPlayback(() => speechPaused.value)

  let stream: MediaStream | null = null
  let recorder: MediaRecorder | null = null
  let audioCtx: AudioContext | null = null
  let analyser: AnalyserNode | null = null
  let audioGeneration = 0
  let monitorTimer: number | undefined
  let captureTimer: number | undefined
  let tickTimer: number | undefined
  let chunks: Blob[] = []
  const recognition = createVoiceRecognition(blobToWav16k)
  let cycleToken = 0
  let handlingTurn: { turn?: ChatTurnOrigin } | null = null
  let speechStartedAt = 0
  let lastVoiceAt = 0
  let calibratedUntil = 0
  let noiseFloor = 0.012
  let threshold = 0.03
  let voicedRun = 0
  let stopping = false

  /** 插话打断：TTS 播放期间用 Silero VAD（@ricky0123/vad-web）识别用户开口。 */
  interface BargeInVad {
    listening: boolean
    start: () => Promise<void>
    pause: () => Promise<void>
    destroy: () => Promise<void>
  }
  let bargeVad: BargeInVad | null = null
  let bargeArmed = false
  let bargeLoading: Promise<BargeInVad | null> | null = null
  let bargeArmedAt = 0
  /** 插话候选：先用 ASR 文本判断是附和还是真打断，再决定是否停止朗读。 */
  let bargeCandidate = false
  let bargeForceTimer: number | undefined
  /** 用户插话时，这段语音直接由 VAD 音频转写，避免“打断的那句话”丢失。 */
  let bargeUtteranceActive = false
  /** 判停等待：语气词或明显没说完的内容先挂起，等用户继续说。 */
  let pendingTranscript = ''
  let pendingSince = 0
  /** 上一次已发送的转写，用于抑制回声与 ASR 重发。 */
  let lastDispatched: TranscriptMemory | null = null
  /** 本轮静音判定时刻，用于统计识别耗时。 */
  let asrStartedAt = 0

  interface VoiceStreamSession {
    ws: WebSocket | null
    ready: boolean
    unavailable: boolean
    pending: ArrayBuffer[]
    finished: Promise<string>
    resolveFinished: (text: string) => void
  }
  let voiceStream: VoiceStreamSession | null = null
  let streamArmed = false
  let pcmProcessor: ScriptProcessorNode | null = null

  interface BargeDebug {
    state: 'idle' | 'loading' | 'ready' | 'error'
    error: string
    armed: boolean
    speechStarts: number
    interrupts: number
    frames: number
  }
  const bargeDebug: BargeDebug = { state: 'idle', error: '', armed: false, speechStarts: 0, interrupts: 0, frames: 0 }

  function publishBargeDebug() {
    try {
      ;(window as Window & { __xcagiVoice?: BargeDebug }).__xcagiVoice = { ...bargeDebug, armed: bargeArmed }
    } catch { /* ignore */ }
  }

  function triggerBargeIn() {
    bargeDebug.speechStarts += 1
    // 朗读刚开始的 250ms 内忽略（可能是扬声器起播的自身声音）。
    if (!bargeArmed || !open.value || muted.value || Date.now() - bargeArmedAt < 250) {
      publishBargeDebug()
      return
    }
    // 不立刻 stopSpeaking：先标记候选，等这段语音转写出来再判断是附和还是真打断。
    bargeCandidate = true
    bargeUtteranceActive = true
    bargeDebug.interrupts += 1
    recordVoiceCount('barge_start')
    publishBargeDebug()
    window.clearTimeout(bargeForceTimer)
    bargeForceTimer = window.setTimeout(() => {
      // 用户持续说话超过确认窗口，视为真打断，先停下朗读以降低回授。
      if (bargeCandidate && stage.value === 'speaking') playback.stop()
    }, BARGE_CONFIRM_MS)
  }

  /** Float32(16k) → 16bit PCM WAV，供插话语音直接走 ASR / 判停。 */
  function encodeWav16k(samples: Float32Array): Blob {
    return encodeWav(samples, 16000)
  }

  /**
   * 发送闸门：先合入挂起片段，再判断是否值得发起一轮对话。
   * 规则来自 AssemblyAI/LiveKit 的 backchannel 过滤实践，判停由 Pipecat Smart Turn v3.2 本地模型给出。
   */
  async function dispatchUtterance(
    text: string,
    wav: Blob | null,
    token: number,
    turnCompletePromise?: Promise<boolean> | null,
  ): Promise<void> {
    if (token !== cycleToken || !open.value || muted.value) return
    const now = Date.now()
    const merged = `${pendingTranscript}${text}`.trim()
    if (!merged) {
      beginListening()
      return
    }
    // 同一句在短时间内重复到达（回声、VAD 抖动、ASR 重发）：不重复发起新一轮。
    if (isDuplicateTranscript(merged, lastDispatched, DUPLICATE_TRANSCRIPT_MS, now)) {
      recordVoiceCount('transcript_duplicate')
      recordVoiceEvent('transcript_duplicate')
      beginListening()
      return
    }
    if (isLowInformationTranscript(merged) && !hasIntent(merged)) {
      recordVoiceCount('transcript_low_info')
      beginListening()
      return
    }
    if (!pendingSince) pendingSince = now
    const pendingMaxMs = effectivePendingMaxMs(noiseFloor)
    const expired = now - pendingSince >= pendingMaxMs
    const hold = (next: string) => {
      pendingTranscript = next
      heardText.value = next
      if (open.value && !muted.value) beginListening()
    }
    // 语气词、附和词、未说完的连接结构：先不发，继续听用户补全。
    if (isFillerOnly(merged) && !expired) {
      hold(merged)
      return
    }
    if (looksIncomplete(merged) && !hasIntent(merged) && !expired) {
      hold(merged)
      return
    }
    // Smart Turn 判停：模型认为没说完且没有明确目的词时，再等一轮。
    if (wav && !expired) {
      const complete = turnCompletePromise
        ? await turnCompletePromise
        : await recognition.turnComplete(wav, effectiveTurnThreshold(noiseFloor))
      if (token !== cycleToken || !open.value || muted.value) return
      if (!complete && !hasIntent(merged) && compactText(merged).length < 40) {
        hold(merged)
        return
      }
    }
    pendingTranscript = ''
    pendingSince = 0
    partialText.value = ''
    lastDispatched = { text: merged, at: now }
    heardText.value = merged
    if (asrStartedAt) {
      recordVoiceTiming('asr_total', Date.now() - asrStartedAt)
      asrStartedAt = 0
    }
    await handleUtterance(merged)
  }

  async function handleBargeUtterance(audio: Float32Array) {
    window.clearTimeout(bargeForceTimer)
    const token = cycleToken
    try {
      const wav = encodeWav16k(audio)
      const text = await recognition.transcribe(wav, 'wav', 1)
      if (token !== cycleToken || !open.value || muted.value) return
      const cleaned = normalizeVoiceTranscript(text)
      if (!cleaned || !hasTranscriptContent(cleaned)) {
        bargeUtteranceActive = false
        bargeCandidate = false
        beginListening()
        return
      }
      // 附和/语气词（嗯、对、好的…）：不清空当前朗读，也不发起新一轮。
      if (isFillerOnly(cleaned) && !hasIntent(cleaned)) {
        recordVoiceCount('barge_backchannel')
        bargeUtteranceActive = false
        bargeCandidate = false
        publishBargeDebug()
        return
      }
      // 真打断：这时才停止朗读，并把这句话当作新一轮输入。
      bargeCandidate = false
      recordVoiceCount('barge_interrupt')
      if (stage.value === 'speaking') {
        playback.stop()
        speechPaused.value = false
      }
      // 等上一轮 finally 收尾，避免两轮同时占用 handlingTurn。
      for (let i = 0; i < 60 && handlingTurn; i += 1) {
        await new Promise(resolve => window.setTimeout(resolve, 100))
      }
      if (token !== cycleToken || !open.value || muted.value) return
      heardText.value = cleaned
      await dispatchUtterance(cleaned, wav, token)
    } catch {
      if (token === cycleToken && open.value && !muted.value) recordVoiceEvent('barge_asr_failed')
    } finally {
      if (token === cycleToken) {
        bargeUtteranceActive = false
        bargeCandidate = false
        if (open.value && !muted.value && !handlingTurn && !recorder) {
          await new Promise(resolve => window.setTimeout(resolve, SPEAK_TAIL_MS))
          if (token === cycleToken && open.value && !muted.value && !handlingTurn && !recorder) beginListening()
        }
      }
    }
  }

  async function ensureBargeDetector(): Promise<BargeInVad | null> {
    if (bargeVad) return bargeVad
    if (!bargeLoading) {
      const generation = audioGeneration
      const current = () => generation === audioGeneration && open.value && !muted.value && stage.value !== 'ended'
      const onSpeechStart = () => { if (current()) triggerBargeIn() }
      bargeDebug.state = 'loading'
      publishBargeDebug()
      bargeLoading = (async () => {
        try {
          const { MicVAD } = await import('@ricky0123/vad-web')
          // Electron 页面没有 COOP/COEP，禁用多线程 wasm，避免 SharedArrayBuffer 不可用。
          const ort = await import('onnxruntime-web')
          ort.env.wasm.numThreads = 1
          const base = `${import.meta.env.BASE_URL || '/'}assets/vad/`
          const vad = await MicVAD.new({
            baseAssetPath: base,
            onnxWASMBasePath: `${base}ort/`,
            model: 'v5',
            startOnLoad: false,
            getStream: () => current() ? ensureMicrophone() : Promise.reject(new Error('通话已结束')),
            pauseStream: async () => {},
            resumeStream: async (media: MediaStream) => media,
            // 用 speechStart 更快响应；250ms 起播保护避免把扬声器起播当成插话。
            onSpeechStart,
            onSpeechRealStart: onSpeechStart,
            onSpeechEnd: (audio: Float32Array) => {
              if (current() && bargeUtteranceActive) void handleBargeUtterance(audio)
            },
            onVADMisfire: () => {},
            onFrameProcessed: (probabilities: { isSpeech?: number }) => {
              if (!current()) return
              bargeDebug.frames += 1
              if (bargeDebug.frames % 25 === 0) publishBargeDebug()
              void probabilities
            },
          }) as BargeInVad
          if (!current()) {
            void vad.destroy().catch(() => {})
            return null
          }
          bargeVad = vad
          bargeDebug.state = 'ready'
          publishBargeDebug()
          return vad
        } catch (error) {
          if (!current()) return null
          bargeDebug.state = 'error'
          bargeDebug.error = error instanceof Error ? error.message : String(error)
          publishBargeDebug()
          // 打断能力不可用时退化为原有半双工通话
          return null
        } finally {
          if (generation === audioGeneration) bargeLoading = null
        }
      })()
    }
    return bargeLoading
  }

  /** 通话开始即预热 VAD，避免首句朗读时还在下载模型。 */
  async function prepareBargeIn() {
    if (!open.value) return
    const vad = bargeVad || await ensureBargeDetector()
    if (!vad || vad !== bargeVad) return
    if (!vad.listening) {
      try { await vad.start() } catch (error) {
        if (vad !== bargeVad) return
        bargeDebug.state = 'error'
        bargeDebug.error = error instanceof Error ? error.message : String(error)
        publishBargeDebug()
      }
    }
  }

  async function armBargeIn() {
    if (!open.value || muted.value) return
    bargeArmed = true
    bargeArmedAt = Date.now()
    publishBargeDebug()
    await prepareBargeIn()
  }

  function disarmBargeIn() {
    bargeArmed = false
    window.clearTimeout(bargeForceTimer)
    bargeForceTimer = undefined
    bargeCandidate = false
    publishBargeDebug()
  }

  function teardownBargeIn() {
    bargeArmed = false
    window.clearTimeout(bargeForceTimer)
    bargeForceTimer = undefined
    bargeCandidate = false
    bargeUtteranceActive = false
    bargeDebug.state = 'idle'
    publishBargeDebug()
    const vad = bargeVad
    bargeLoading = null
    bargeVad = null
    if (vad) void vad.destroy().catch(() => {})
  }

  const callTitle = computed(() => (typeof title === 'string' ? title : title.value))
  const durationText = computed(() => {
    const m = Math.floor(seconds.value / 60).toString().padStart(2, '0')
    const s = (seconds.value % 60).toString().padStart(2, '0')
    return `${m}:${s}`
  })
  const statusText = computed(() => {
    switch (stage.value) {
      case 'connecting': return '正在接通…'
      case 'listening': return partialText.value ? '正在识别…' : '正在聆听…'
      case 'recognizing': return '正在识别…'
      case 'thinking': return '正在思考…'
      case 'speaking': return speechPaused.value ? '朗读已暂停' : '正在说话…'
      case 'muted': return '已静音'
      default: return errorText.value || '通话已结束'
    }
  })

  function setError(message: string) {
    errorText.value = message
  }

  function clearError() {
    errorText.value = ''
  }

  function releaseAudio() {
    audioGeneration++
    window.clearTimeout(captureTimer)
    chunks = []
    window.clearInterval(monitorTimer)
    monitorTimer = undefined
    if (recorder && recorder.state !== 'inactive') {
      try { recorder.stop() } catch { /* already stopped */ }
    }
    recorder = null
    stream?.getTracks().forEach(track => track.stop())
    stream = null
    try { void audioCtx?.close() } catch { /* ignore */ }
    audioCtx = null
    analyser = null
    pcmProcessor = null
    cancelVoiceStream()
  }

  function voiceStreamUrl(): string {
    const path = apiUrl('/api/voice/stream') + (resolveClientShellId() === 'admin' ? '?client_shell=admin' : '')
    if (/^wss?:\/\//i.test(path)) return path
    if (/^https?:\/\//i.test(path)) return path.replace(/^http/i, 'ws')
    const origin = typeof window !== 'undefined' ? window.location.origin : ''
    return `${origin.replace(/^http/i, 'ws')}${path}`
  }

  /** 平台 FunASR 2pass 流式识别；任何环节不可用时返回 null，由整段上传兜底。 */
  function openVoiceStream(): VoiceStreamSession | null {
    if (typeof WebSocket === 'undefined') return null
    let resolveFinished: (text: string) => void = () => {}
    const session: VoiceStreamSession = {
      ws: null,
      ready: false,
      unavailable: false,
      pending: [],
      finished: new Promise<string>(resolve => { resolveFinished = resolve }),
      resolveFinished: (text: string) => resolveFinished(text),
    }
    try {
      const ws = new WebSocket(voiceStreamUrl())
      ws.binaryType = 'arraybuffer'
      session.ws = ws
      const readyTimer = window.setTimeout(() => {
        if (!session.ready) {
          session.pending.length = 0
          session.unavailable = true
          session.resolveFinished('')
        }
      }, STREAM_READY_TIMEOUT_MS)
      ws.onmessage = (event: MessageEvent) => {
        if (session.unavailable) return
        let payload: { type?: string; text?: string; reason?: string } = {}
        try { payload = JSON.parse(String(event.data || '{}')) } catch { return }
        if (payload.type === 'ready') {
          window.clearTimeout(readyTimer)
          if (voiceStream !== session || ws.readyState !== WebSocket.OPEN) return
          session.ready = true
          for (const chunk of session.pending.splice(0)) ws.send(chunk)
          recordVoiceCount('stream_ready')
        } else if (payload.type === 'partial') {
          if (voiceStream !== session) return
          const preview = normalizeVoiceTranscript(String(payload.text || ''))
          if (preview && !heardText.value) partialText.value = preview
        } else if (payload.type === 'final') {
          window.clearTimeout(readyTimer)
          session.resolveFinished(typeof payload.text === 'string' ? payload.text : '')
        } else if (payload.type === 'unavailable' || payload.type === 'error') {
          window.clearTimeout(readyTimer)
          session.unavailable = true
          recordVoiceCount(`stream_${payload.type}`)
          recordVoiceEvent('stream_fallback', payload.reason || payload.type)
          noticeText.value = '流式识别不可用，已改用整段识别'
          session.resolveFinished('')
        }
      }
      ws.onerror = () => {
        session.unavailable = true
        recordVoiceEvent('stream_error')
        session.resolveFinished('')
      }
      ws.onclose = () => {
        window.clearTimeout(readyTimer)
        session.resolveFinished('')
      }
    } catch {
      return null
    }
    return session
  }

  function ensurePcmProcessor(): void {
    if (pcmProcessor || !audioCtx || !analyser) return
    const factory = (audioCtx as AudioContext & { createScriptProcessor?: AudioContext['createScriptProcessor'] })
      .createScriptProcessor
    if (typeof factory !== 'function') return
    try {
      const node = factory.call(audioCtx, 4096, 1, 1)
      const silent = audioCtx.createGain()
      silent.gain.value = 0
      node.onaudioprocess = (event: AudioProcessingEvent) => {
        const session = voiceStream
        if (!streamArmed || !session?.ws || session.unavailable) return
        // 不做门限截断：说话音量偏低时截断会把整句吃掉，导致「识别不出来」。
        // 噪声抑制交给浏览器约束与 VAD 决定何时开始流式。
        const pcm = downsampleToPcm16(event.inputBuffer.getChannelData(0), audioCtx?.sampleRate || 16000)
        if (!pcm.byteLength) return
        if (!session.ready) session.pending.push(pcm)
        else if (session.ws.readyState === WebSocket.OPEN) session.ws.send(pcm)
      }
      // analyser → processor → 静音增益 → destination：保证节点被驱动且不产生回声。
      analyser.connect(node)
      node.connect(silent)
      silent.connect(audioCtx.destination)
      pcmProcessor = node
    } catch {
      pcmProcessor = null
    }
  }

  /** 用户开口时启动流式识别；失败由整段上传兜底。 */
  function startVoiceStream(): void {
    if (voiceStream) return
    ensurePcmProcessor()
    const session = openVoiceStream()
    voiceStream = session
    streamArmed = Boolean(session)
  }

  /** 静音后结束流式识别；返回最终文本（无流式通道时返回 null）。 */
  function finishVoiceStream(): Promise<string> | null {
    const session = voiceStream
    streamArmed = false
    if (!session) return null
    voiceStream = null
    const ws = session.ws
    if (!session.ready || session.unavailable) {
      ws?.close()
      return null
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify({ type: 'end' })) } catch { /* ignore */ }
    }
    return Promise.race([
      session.finished,
      new Promise<string>(resolve => {
        window.setTimeout(() => resolve(''), STREAM_FINAL_TIMEOUT_MS)
      }),
    ]).then((text) => {
      try { ws?.close() } catch { /* ignore */ }
      return text
    })
  }

  function cancelVoiceStream(): void {
    streamArmed = false
    const session = voiceStream
    voiceStream = null
    if (!session) return
    try { session.ws?.close() } catch { /* ignore */ }
    session.resolveFinished('')
  }

  /**
   * 采集麦克风：约束全部用 ideal，避免设备不支持时 getUserMedia 直接失败；
   * 仍失败则退化为最宽松的 `{ audio: true }`，保证通话可用优先于降噪。
   */
  async function requestMicrophone(generation: number): Promise<MediaStream> {
    const media = navigator.mediaDevices
    try {
      return await media.getUserMedia({
        audio: {
          echoCancellation: { ideal: true },
          noiseSuppression: { ideal: true },
          autoGainControl: { ideal: true },
          channelCount: { ideal: 1 },
        },
      })
    } catch (error) {
      if (generation !== audioGeneration || (error instanceof Error && error.name === 'NotAllowedError')) throw error
      return media.getUserMedia({ audio: true })
    }
  }

  /** 对已存在的轨道再补一次降噪约束（部分浏览器重连后会把约束重置为默认值）。 */
  async function applyVoiceConstraints(media: MediaStream): Promise<void> {
    const track = media.getAudioTracks()[0]
    if (!track?.applyConstraints) return
    try {
      await track.applyConstraints({
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      })
    } catch { /* 设备不支持时保持原有约束 */ }
  }

  async function ensureMicrophone(): Promise<MediaStream> {
    const generation = audioGeneration
    const captureEnded = () => new Error('麦克风采集已结束')
    if (!open.value || muted.value || stage.value === 'ended') throw captureEnded()
    if (stream && stream.getAudioTracks().some(track => track.readyState === 'live')) {
      const currentStream = stream
      await applyVoiceConstraints(currentStream)
      if (generation !== audioGeneration) throw captureEnded()
      return currentStream
    }
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('当前环境不支持麦克风采集')
    if (typeof window.MediaRecorder === 'undefined') throw new Error('当前环境不支持录音')
    const captured = await requestMicrophone(generation)
    if (generation !== audioGeneration) {
      captured.getTracks().forEach(track => track.stop())
      throw captureEnded()
    }
    if (stream && stream.getAudioTracks().some(track => track.readyState === 'live')) {
      captured.getTracks().forEach(track => track.stop())
      return stream
    }
    stream = captured
    const context = audioCtx = audioCtx || new AudioContext()
    try { await context.resume() } catch { /* ignore */ }
    if (generation !== audioGeneration) throw captureEnded()
    const source = context.createMediaStreamSource(captured)
    // 先滤掉低频轰鸣（空调、桌面震动）与高频嘶声，再进入电平判断和流式通道，
    // 否则固定增益会把底噪一起放大，VAD 与流式识别都会把杂音当成人声。
    // 老环境没有 BiquadFilter 时退化为直连，保证通话仍可用。
    const chain: AudioNode[] = [source]
    if (typeof context.createBiquadFilter === 'function') {
      const highpass = context.createBiquadFilter()
      highpass.type = 'highpass'
      highpass.frequency.value = 80
      highpass.Q.value = 0.7
      const lowpass = context.createBiquadFilter()
      lowpass.type = 'lowpass'
      lowpass.frequency.value = 6500
      chain.push(highpass, lowpass)
    }
    // 部分 USB 麦克风增益偏低，保留轻度放大；阈值随后续底噪自适应，不会误判静音。
    const gain = context.createGain()
    gain.gain.value = 2.0
    chain.push(gain)
    analyser = context.createAnalyser()
    analyser.fftSize = 1024
    analyser.smoothingTimeConstant = 0
    for (let i = 0; i < chain.length - 1; i += 1) chain[i].connect(chain[i + 1])
    chain[chain.length - 1].connect(analyser)
    ensurePcmProcessor()
    return captured
  }

  function readLevel(): number {
    if (!analyser) return 0
    const buffer = new Float32Array(analyser.fftSize)
    analyser.getFloatTimeDomainData(buffer)
    let sum = 0
    for (let i = 0; i < buffer.length; i += 1) sum += buffer[i] * buffer[i]
    return Math.sqrt(sum / buffer.length)
  }

  function preferredMime(): string {
    try {
      return MIME_CANDIDATES.find(value => MediaRecorder.isTypeSupported?.(value)) || ''
    } catch {
      return ''
    }
  }

  function failCapture(token: number, message: string) {
    if (token !== cycleToken) return
    cycleToken++
    stage.value = 'ended'
    setError(message)
    window.clearInterval(tickTimer)
    teardownBargeIn()
    releaseAudio()
  }

  function stopCycle() {
    stopping = true
    const token = cycleToken
    captureTimer = window.setTimeout(() => failCapture(token, '录音停止超时，请挂断后重试'), 5_000)
    window.clearInterval(monitorTimer)
    monitorTimer = undefined
    if (recorder && recorder.state !== 'inactive') {
      try { recorder.stop() } catch { failCapture(token, '录音停止失败，请挂断后重试') }
    }
  }

  function beginListening() {
    if (!open.value || muted.value || stage.value === 'ended' || handlingTurn) return
    recognition.cancel()
    bargeUtteranceActive = false
    bargeCandidate = false
    const token = ++cycleToken
    clearError()
    stage.value = 'listening'
    cancelVoiceStream()
    chunks = []
    speechStartedAt = 0
    lastVoiceAt = 0
    calibratedUntil = Date.now() + CALIBRATION_MS
    // 每轮重新标定，但保留一个受控上限，避免上一轮残留的高底噪把本轮语音一起吃掉。
    noiseFloor = clamp(noiseFloor, 0.006, 0.015)
    threshold = clamp(noiseFloor * 2.2, 0.008, 0.06)
    voicedRun = 0
    stopping = false
    void (async () => {
      try {
        captureTimer = window.setTimeout(() => failCapture(token, '麦克风连接超时，请检查设备权限后重新拨打'), 30_000)
        const media = await ensureMicrophone()
        if (token !== cycleToken || !open.value || muted.value) return
        window.clearTimeout(captureTimer)
        const mime = preferredMime()
        const active = mime ? new MediaRecorder(media, { mimeType: mime }) : new MediaRecorder(media)
        recorder = active
        active.addEventListener('dataavailable', event => {
          if (token === cycleToken && event.data.size) chunks.push(event.data)
        })
        active.addEventListener('stop', () => {
          if (token !== cycleToken || recorder !== active) return
          window.clearTimeout(captureTimer)
          void finishUtterance(token, active)
        })
        active.addEventListener('error', () => {
          if (recorder === active) failCapture(token, '录音设备异常，请挂断后重试')
        })
        active.start(200)
        const startedAt = Date.now()
        monitorTimer = window.setInterval(() => {
          if (token !== cycleToken) return
          const now = Date.now()
          const level = readLevel()
          if (now < calibratedUntil) {
            noiseFloor = noiseFloor * 0.7 + level * 0.3
            threshold = clamp(noiseFloor * 2.2, 0.008, 0.06)
            return
          }
          const voiced = level > threshold
          if (!voiced) {
            // 静默期跟踪环境底噪（空调/风扇起停），但设上限，
            // 避免底噪被追高后把小声说话误判成静音。
            noiseFloor = clamp(noiseFloor * 0.97 + level * 0.03, 0.004, 0.02)
          }
          threshold = clamp(noiseFloor * (stage.value === 'speaking' ? 2.8 : 2.0), 0.008, 0.05)
          voicedRun = voiced ? voicedRun + 1 : 0
          if (voiced && voicedRun >= VOICED_FRAMES_TO_START) {
            lastVoiceAt = now
            if (!speechStartedAt) {
              speechStartedAt = now
              // 开口即开始流式转写：等用户说完时文本基本已经就绪。
              startVoiceStream()
            }
          }
          // 运行时诊断（可被 DevTools 读取；不影响正常通话逻辑）。
          ;(window as unknown as { __voiceCallDebug?: unknown }).__voiceCallDebug = {
            level, threshold, speechStartedAt, voiced, token, cycleToken,
          }
          if (speechStartedAt && now - lastVoiceAt >= SILENCE_MS) {
            stopCycle()
            return
          }
          if (now - startedAt >= MAX_UTTERANCE_MS) stopCycle()
        }, 100)
      } catch (error) {
        if (token !== cycleToken) return
        failCapture(token, error instanceof Error && error.name === 'NotAllowedError'
          ? '麦克风权限被拒绝，请在系统设置中允许后重试'
          : error instanceof Error ? error.message : '麦克风不可用')
      }
    })()
  }

  async function finishUtterance(token: number, finished: MediaRecorder) {
    window.clearInterval(monitorTimer)
    monitorTimer = undefined
    if (token !== cycleToken || !open.value) return
    const duration = speechStartedAt ? Date.now() - speechStartedAt : 0
    const mime = finished.mimeType || preferredMime() || 'audio/webm'
    const blob = new Blob(chunks, { type: mime })
    chunks = []
    recorder = null
    const streamFinal = finishVoiceStream()
    if (stopping && (duration < MIN_UTTERANCE_MS || !speechStartedAt || !blob.size)) {
      beginListening()
      return
    }
    if (!speechStartedAt || duration < MIN_UTTERANCE_MS || !blob.size) {
      beginListening()
      return
    }
    if (streamFinal) {
      asrStartedAt = Date.now()
      stage.value = 'recognizing'
      // 转写与判停并行：等流式文本的同时就把 Smart Turn 跑起来。
      const wav = await recognition.decode(blob)
      if (token !== cycleToken || !open.value) return
      const turnPromise = wav ? recognition.turnComplete(wav, effectiveTurnThreshold(noiseFloor)) : null
      const streamText = normalizeVoiceTranscript(await streamFinal)
      if (token !== cycleToken || !open.value) return
      if (streamText && hasTranscriptContent(streamText)) {
        heardText.value = streamText
        await dispatchUtterance(streamText, wav, token, turnPromise)
        return
      }
      if (turnPromise) void turnPromise.catch(() => undefined)
    }
    await transcribeAndReply(blob, mime, token)
  }

  async function transcribeAndReply(blob: Blob, mime: string, token: number) {
    asrStartedAt = Date.now()
    stage.value = 'recognizing'
    const ext = mime.includes('webm') ? 'webm' : mime.includes('ogg') ? 'ogg' : /mp4|m4a/.test(mime) ? 'm4a' : 'wav'
    try {
      const text = await recognition.transcribe(blob, ext, 2)
      if (token !== cycleToken || !open.value) return
      if (!text || !hasTranscriptContent(text)) {
        recordVoiceCount('transcript_empty')
        partialText.value = ''
        beginListening()
        return
      }
      if (isLowInformationTranscript(text) && !hasIntent(text)) {
        recordVoiceCount('transcript_low_info')
        partialText.value = ''
        beginListening()
        return
      }
      heardText.value = text
      const wav = await recognition.decode(blob)
      await dispatchUtterance(text, wav, token)
    } catch (error) {
      if (token !== cycleToken || !open.value) return
      beginListening()
      setError(error instanceof Error ? error.message : '语音识别失败')
    }
  }

  async function handleUtterance(text: string) {
    const request: { turn?: ChatTurnOrigin } = {}
    handlingTurn = request
    stage.value = 'thinking'
    const token = cycleToken
    const isCurrent = () => handlingTurn === request && open.value && token === cycleToken && (request.turn?.isCurrent() ?? true)
    // 模型思考常常要好几秒，纯静音会让人以为断线：超过 1.2s 还没回复就先垫一句口头确认。
    let acknowledging = false
    const ackTimer = speakerOn.value
      ? window.setTimeout(() => {
        if (isCurrent() && !muted.value && speakerOn.value) {
          acknowledging = true
          const line = randomAckLine()
          void playback.play(line, () => speakText(line)).catch(() => {}).finally(() => { acknowledging = false })
        }
      }, ACK_DELAY_MS)
      : null
    try {
      try {
        await sendMessage(text, turn => { request.turn = turn })
      } catch (error) {
        if (!request.turn) throw error
        // The transport can fail after the server received this turn.
      }
      if (!isCurrent()) return
      let reply = ''
      const turn = request.turn
      if (turn) {
        const message = assistantForTurn(turn.turnId)
        const candidate = plainTextFromChatHtml(message?.content || '').trim()
        const uncertain = message?.workflowAction === 'unknown' || message?.execution?.outcome === 'unknown' || message?.streamStatus === 'error'
        const completed = message?.workflowAction === 'completed' || message?.execution?.outcome === 'succeeded'
        if (candidate && !uncertain && (completed || !FAILURE_NOTICE.test(candidate))) {
          reply = candidate
        } else {
          const receipt = await readDroppedRoundOutcome(turn.sessionId, turn.turnId, '', isCurrent)
          if (!isCurrent()) return
          if (receipt.status === 'completed' && typeof receipt.savedMessage?.content === 'string') {
            reply = receipt.savedMessage.content.trim()
          }
          if (!reply && (receipt.status !== 'unknown' || receipt.activeTurn)) reply = receipt.text.trim()
        }
      }
      if (ackTimer) window.clearTimeout(ackTimer)
      if (acknowledging) {
        playback.stop()
        acknowledging = false
        speechPaused.value = false
      }
      const line = reply || (turn ? TURN_UNKNOWN_LINE : '当前无法开始新的对话，请查看聊天窗口。')
      replyText.value = line
      if (!reply) setError(turn ? '本轮结果待核对' : '本轮未开始')
      if (speakerOn.value) {
        stage.value = 'speaking'
        speechPaused.value = false
        // 不阻塞朗读：VAD 模型加载期间先正常播报，加载完成后自动生效。
        void armBargeIn()
        let speakFailed = false
        const result = await playback.play(line, () => speakText(line, { onError: () => { speakFailed = true } }))
        if (!isCurrent()) return
        disarmBargeIn()
        if (result === 'timeout') {
          noticeText.value = '朗读超时，请查看文字回复'
        } else if (result === 'done' && speakFailed && speakerOn.value) {
          recordVoiceCount('tts_online_failed')
          recordVoiceEvent('tts_fallback')
          const speech = getVoiceSupport().speechSynthesis
          const fallback = await playback.play(line, signal => playSystemVoice(line, signal))
          if (!isCurrent() || fallback === 'cancelled') return
          if (fallback === 'timeout') {
            noticeText.value = '朗读超时，请查看文字回复'
          } else if (!speech) {
            recordVoiceCount('tts_unavailable')
            noticeText.value = '当前环境不支持朗读，可在语音设置中检查'
          }
        }
      }
    } catch (error) {
      if (isCurrent()) setError(error instanceof Error ? error.message.slice(0, 60) : '通话暂时不可用')
    } finally {
      if (ackTimer) window.clearTimeout(ackTimer)
      if (handlingTurn === request) {
        if (acknowledging) playback.stop()
        handlingTurn = null
        disarmBargeIn()
        speechPaused.value = false
        partialText.value = ''
        // 插话轮由 VAD 音频独立转写，旧轮不再抢占麦克风。
        if (!bargeUtteranceActive && open.value && !muted.value) {
          const listenCycle = cycleToken
          await new Promise(resolve => window.setTimeout(resolve, SPEAK_TAIL_MS))
          if (listenCycle === cycleToken && !handlingTurn) beginListening()
        }
      }
    }
  }

  function assistantForTurn(turnId: string): ChatMessage | undefined {
    const list = messages.value
    let localReply: ChatMessage | undefined
    let inOriginalTurn = false
    let exactReply: ChatMessage | undefined
    for (const item of list) {
      if (item.role === 'user' || item.turnId) inOriginalTurn = item.turnId === turnId
      if (item.role !== 'ai' || item.streamingShell) continue
      if (item.turnId === turnId) exactReply = item
      // Local tools can append an untagged answer directly after the original question.
      if (!item.turnId && inOriginalTurn) localReply = item
    }
    return exactReply ?? localReply
  }

  function start() {
    if (open.value) return
    const support = getVoiceSupport()
    recordVoiceEvent('call_start')
    cancelVoiceStream()
    open.value = true
    stage.value = 'connecting'
    seconds.value = 0
    heardText.value = ''
    partialText.value = ''
    replyText.value = ''
    noticeText.value = support.streaming ? '' : '当前环境不支持流式识别，将使用整段识别'
    speechPaused.value = false
    pendingTranscript = ''
    pendingSince = 0
    lastDispatched = null
    asrStartedAt = 0
    clearError()
    muted.value = false
    handlingTurn = null
    bargeDebug.speechStarts = 0
    bargeDebug.interrupts = 0
    bargeDebug.frames = 0
    bargeUtteranceActive = false
    // 能力缺失时仍打开通话界面并说明原因，避免点「语音通话」像没反应。
    if (!support.microphone || !support.recorder) {
      recordVoiceEvent('unsupported', !support.microphone ? 'microphone' : 'recorder')
      stage.value = 'ended'
      setError(!support.microphone
        ? '当前环境不支持麦克风采集，请检查系统与浏览器权限'
        : '当前环境不支持录音，请升级浏览器或客户端')
      return
    }
    void prepareBargeIn()
    window.clearInterval(tickTimer)
    tickTimer = window.setInterval(() => {
      if (open.value && stage.value !== 'ended') seconds.value += 1
    }, 1000)
    const startToken = cycleToken
    window.setTimeout(() => {
      if (startToken === cycleToken && open.value) beginListening()
    }, 400)
  }

  function hangUp() {
    if (open.value) recordVoiceEvent('call_end', `${seconds.value}s`)
    open.value = false
    stage.value = 'ended'
    pendingTranscript = ''
    pendingSince = 0
    partialText.value = ''
    speechPaused.value = false
    asrStartedAt = 0
    cycleToken += 1
    recognition.cancel()
    window.clearInterval(tickTimer)
    tickTimer = undefined
    teardownBargeIn()
    releaseAudio()
    playback.stop()
  }

  function toggleMute() {
    if (!open.value || stage.value === 'ended') return
    if (muted.value) {
      muted.value = false
      void prepareBargeIn()
      beginListening()
      return
    }
    muted.value = true
    stage.value = 'muted'
    cycleToken += 1
    recognition.cancel()
    bargeUtteranceActive = false
    teardownBargeIn()
    releaseAudio()
    playback.stop()
    speechPaused.value = false
  }

  function toggleSpeaker() {
    speakerOn.value = !speakerOn.value
    if (!speakerOn.value) {
      playback.stop()
      speechPaused.value = false
      return
    }
    // 重新打开免提时继续被暂停的朗读，而不是从头再说一遍。
    if (speechPaused.value) {
      resumeSpeaking()
      speechPaused.value = false
    }
  }

  /** 暂停/继续当前朗读；打断或挂断时自动恢复未暂停状态。 */
  function toggleSpeechPause() {
    if (!open.value || !speakerOn.value) return
    if (speechPaused.value) {
      resumeSpeaking()
      speechPaused.value = false
      recordVoiceEvent('tts_resume')
      return
    }
    if (pauseSpeaking()) {
      speechPaused.value = true
      recordVoiceEvent('tts_pause')
    }
  }

  if (getCurrentScope()) onScopeDispose(hangUp)

  return {
    open,
    stage,
    seconds,
    durationText,
    statusText,
    callTitle,
    heardText,
    partialText,
    replyText,
    errorText,
    noticeText,
    muted,
    speakerOn,
    speechPaused,
    start,
    hangUp,
    toggleMute,
    toggleSpeaker,
    toggleSpeechPause,
  }
}
