/** 官网会话可选的逐句朗读与字幕。 */
import { beginTtsSubtitles, endTtsSubtitles, isTtsSubtitleSession, setTtsSubtitleIndex } from '../composables/ttsSubtitleStore'
import { splitSentences } from '../utils/ttsSentenceSplit'
import { cleanTextForTts } from '../utils/ttsTextClean'

const CORP_TTS_PATH = '/api/agent/butler/corp-tts'

/** 页面位置元叙述：不进官网口播，也不进字幕。 */
const CORP_PAGE_CONTEXT_CLAUSE =
  /(?:你现在在|你当前在|你正在看|你正在浏览|当前页面是|本页位置是)[「“"]?[^。！？；\n」”"]{0,48}[」”"]?[。.]?|您正在(?:查看)?[^，。！？\n]{1,32}[，,]?|这页重点[：:][^。！？\n]*[。.]?/g

export function stripCorpPageContextNarration(text: string): string {
  return String(text || '')
    .replace(CORP_PAGE_CONTEXT_CLAUSE, '')
    .replace(/\s+/g, ' ')
    .replace(/([。！？])\1+/g, '$1')
    .replace(/^[。！？；\s]+/, '')
    .trim()
}

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || !window.matchMedia) return false
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  } catch {
    return false
  }
}

// Allow the 45 s primary synthesizer and the fallback to finish. Each
// playback covers a single sentence (normally at most 120 characters).
const SYNTHESIS_WAIT_MS = 90_000
const PLAYBACK_WAIT_MS = 120_000
let speechRequest: AbortController | undefined
let corpIntroAudio: HTMLAudioElement | null = null
let corpSubtitleGen = 0
let finishPlayingSentence: (() => void) | undefined

export function stopCorpIntroSpeech(): void {
  if (typeof window === 'undefined') return
  speechRequest?.abort()
  speechRequest = undefined
  if (corpIntroAudio) {
    try {
      corpIntroAudio.pause()
      corpIntroAudio.removeAttribute('src')
      corpIntroAudio.load()
    } catch {
      // ignore
    }
    corpIntroAudio = null
    finishPlayingSentence?.()
  }
  endTtsSubtitles(corpSubtitleGen)
}

async function fetchCorpTtsDataUri(text: string, signal: AbortSignal): Promise<string | null> {
  const res = await fetch(CORP_TTS_PATH, {
    signal,
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ text }),
    credentials: 'same-origin',
  })
  if (signal.aborted || !res.ok) return null
  let json: Record<string, unknown> = {}
  try {
    json = (await res.json()) as Record<string, unknown>
  } catch {
    return null
  }
  const data = (json.data && typeof json.data === 'object' ? json.data : json) as Record<string, unknown>
  const uri = data.audioBase64
  return typeof uri === 'string' && uri.startsWith('data:') ? uri : null
}

function playDataUri(uri: string, gen: number): Promise<void> {
  return new Promise((resolve) => {
    if (!isTtsSubtitleSession(gen)) {
      resolve()
      return
    }
    const a = new Audio(uri)
    corpIntroAudio = a
    const done = () => {
      if (corpIntroAudio === a) corpIntroAudio = null
      if (finishPlayingSentence === done) finishPlayingSentence = undefined
      resolve()
    }
    finishPlayingSentence = done
    a.onended = done
    a.onerror = done
    void a.play().catch(done)
  })
}

/** 服务端 MiMo → Edge 神经音；失败静默，不回退系统 TTS。按句合成以音画同步。 */
export function speakCorpIntro(text: string): Promise<void> {
  if (typeof window === 'undefined' || !text.trim()) return Promise.resolve()
  if (prefersReducedMotion()) return Promise.resolve()

  stopCorpIntroSpeech()
  // 朗读/字幕共用清洗：去掉网址、路径、装饰符，以及「你现在在…」页面位置句
  const plain = stripCorpPageContextNarration(cleanTextForTts(text, 800))
  if (!plain) return Promise.resolve()
  const lines = splitSentences(plain)
    .map((line) => stripCorpPageContextNarration(line))
    .filter(Boolean)
  const zhLines = lines.length ? lines : [plain]
  corpSubtitleGen = beginTtsSubtitles(zhLines)
  const gen = corpSubtitleGen
  const controller = new AbortController()
  speechRequest = controller
  const stopped = new Promise<null>(resolve => {
    controller.signal.addEventListener('abort', () => resolve(null), { once: true })
  })
  async function waitForSentence<T>(pending: Promise<T>, limit: number) {
    const timer = setTimeout(() => {
      if (speechRequest === controller) stopCorpIntroSpeech()
    }, limit)
    try {
      return await Promise.race([pending, stopped])
    } finally {
      clearTimeout(timer)
    }
  }
  setTtsSubtitleIndex(0, gen)

  return (async () => {
    try {
      // 按句请求 TTS：当前句字幕与该句音频一一对应，避免整段均分导致不同步
      const prefetch = new Map<number, Promise<string | null>>()
      const ensure = (i: number) => {
        if (!prefetch.has(i)) prefetch.set(i, fetchCorpTtsDataUri(zhLines[i]!, controller.signal).catch(() => null))
        return prefetch.get(i)!
      }
      // 预取首句 + 下一句
      void ensure(0)
      if (zhLines.length > 1) void ensure(1)

      for (let i = 0; i < zhLines.length; i += 1) {
        if (!isTtsSubtitleSession(gen)) return
        setTtsSubtitleIndex(i, gen)
        if (i + 1 < zhLines.length) void ensure(i + 1)
        const uri = await waitForSentence(ensure(i), SYNTHESIS_WAIT_MS)
        if (!uri || !isTtsSubtitleSession(gen)) continue
        await waitForSentence(playDataUri(uri, gen), PLAYBACK_WAIT_MS)
      }
    } catch {
      // fail-open：不使用 speechSynthesis
    } finally {
      if (speechRequest === controller) speechRequest = undefined
      controller.abort()
      endTtsSubtitles(gen)
    }
  })()
}
