import { afterEach, describe, it, expect, beforeEach, vi } from 'vitest'
import {
  prefersReducedMotion,
  speakCorpIntro,
  stopCorpIntroSpeech,
  stripCorpPageContextNarration,
} from './corpPageIntro'

import { useTtsSubtitleStore } from '../composables/ttsSubtitleStore'

describe('corpPageIntro', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({
        matches: false,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    )
  })

  afterEach(() => {
    stopCorpIntroSpeech()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it.each(['connect', 'decode', 'play', 'stop'])('releases stalled speech at %s', async phase => {
    vi.useFakeTimers()
    const pause = vi.fn()
    const play = vi.fn(() => new Promise<void>(() => {}))
    vi.stubGlobal('Audio', class {
      play = play
      pause = pause
      removeAttribute() {}
      load() {}
    })
    const stalled = new Promise<never>(() => {})
    const request = vi.fn((_url: string, _init: RequestInit) => {
      if (phase === 'connect' || phase === 'stop') return stalled
      return Promise.resolve({ ok: true, json: () => phase === 'decode' ? stalled
        : Promise.resolve({ audioBase64: 'data:audio/mpeg;base64,QQ==' }) })
    })
    vi.stubGlobal('fetch', request)
    const done = vi.fn()
    void speakCorpIntro('请查看当前的解决方案。').then(done)
    await vi.advanceTimersByTimeAsync(0)
    expect(done).not.toHaveBeenCalled()
    if (phase === 'stop') stopCorpIntroSpeech()
    await vi.advanceTimersByTimeAsync(phase === 'stop' ? 0 : phase === 'play' ? 120_000 : 90_000)
    expect(done).toHaveBeenCalledOnce()
    expect(request.mock.calls[0]![1].signal?.aborted).toBe(true)
    if (phase === 'play') expect(pause).toHaveBeenCalledOnce()
    else expect(play).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('keeps the new subtitle and cancels both old sentence requests when switching replies', async () => {
    vi.useFakeTimers()
    let release!: (response: Response) => void
    const delayed = new Promise<Response>(resolve => { release = resolve })
    const request = vi.fn((_url: string, _init: RequestInit) => delayed)
    vi.stubGlobal('fetch', request)
    const audio = vi.fn()
    vi.stubGlobal('Audio', audio)
    const previous = speakCorpIntro('第一句介绍内容较长。第二句介绍内容也较长。')
    expect(request).toHaveBeenCalledTimes(2)
    const current = speakCorpIntro('这是本轮新的答复。')
    await previous
    expect(request.mock.calls.map(call => call[1].signal?.aborted)).toEqual([true, true, false])
    expect(useTtsSubtitleStore().current.value?.zh).toContain('本轮新的答复')
    stopCorpIntroSpeech()
    await current
    release(new Response(JSON.stringify({ audioBase64: 'data:audio/mpeg;base64,QQ==' })))
    await vi.advanceTimersByTimeAsync(0)
    expect(audio).not.toHaveBeenCalled()
    expect(useTtsSubtitleStore().visible.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('drops page-location preamble and keeps the product intro', () => {
    const raw = '嗨，我是小C。你现在在「成都修茈科技有限公司」。首页主推 XCAGI。这页重点：行业 Mod。'
    expect(stripCorpPageContextNarration(raw)).toBe('嗨，我是小C。首页主推 XCAGI。')
    const spoken = stripCorpPageContextNarration(
      '嗨，我是小C。你正在看「产品中心」。XCAGI 可以安装行业 Mod。',
    )
    expect(spoken).toContain('XCAGI')
    expect(spoken).not.toMatch(/你现在在|你正在看|这页重点/)
    expect(stripCorpPageContextNarration('您正在官网首页，可了解 XCAGI 桌面与行业 Mod。')).toBe(
      '可了解 XCAGI 桌面与行业 Mod。',
    )
  })

  it('reads reduced-motion preference', () => {
    expect(prefersReducedMotion()).toBe(false)
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({
        matches: true,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    )
    expect(prefersReducedMotion()).toBe(true)
  })

  it('fetches and plays sentence-aligned TTS while tolerating invalid responses', async () => {
    const play = vi.fn(function (this: { onended: ((event: Event) => void) | null }) {
      queueMicrotask(() => this.onended?.(new Event('ended')))
      return Promise.resolve()
    })
    class FakeAudio {
      onended: ((event: Event) => void) | null = null
      onerror: ((event: Event) => void) | null = null
      pause = vi.fn()
      removeAttribute = vi.fn()
      load = vi.fn()
      play = play
      constructor(public src: string) {}
    }
    vi.stubGlobal('Audio', FakeAudio)
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(
          new Response(
            JSON.stringify({
              data: { audioBase64: 'data:audio/mpeg;base64,QQ==' },
            }),
            { status: 200 },
          ),
        )
        .mockResolvedValueOnce(new Response('not-json', { status: 200 })),
    )

    await speakCorpIntro('第一句介绍内容较长。第二句介绍内容也较长。')
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(play).toHaveBeenCalledOnce()
    stopCorpIntroSpeech()
  })

  it('short-circuits empty, reduced-motion and failed TTS responses', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('{}', { status: 503 })),
    )
    await speakCorpIntro('')
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({
        matches: true,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    )
    await speakCorpIntro('不会朗读')
    expect(fetch).not.toHaveBeenCalled()

    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({
        matches: false,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    )
    await speakCorpIntro('服务失败也不阻断页面')
    expect(fetch).toHaveBeenCalledOnce()
  })

  it('does not speak or caption the page-location preamble', async () => {
    const bodies: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init?: RequestInit) => {
        bodies.push(String(init?.body || ''))
        return new Response(JSON.stringify({ data: {} }), { status: 200 })
      }),
    )
    await speakCorpIntro('嗨，我是小C。你现在在「成都修茈科技有限公司」。首页主推 XCAGI 桌面。')
    expect(bodies.length).toBeGreaterThan(0)
    expect(bodies.join('\n')).not.toMatch(/你现在在|这页重点/)
    expect(bodies.join('\n')).toContain('XCAGI')
    expect(bodies.join('\n')).toContain('小C')
  })
})
