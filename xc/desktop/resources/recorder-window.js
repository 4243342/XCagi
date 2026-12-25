/* Windows 长录屏隐藏窗口：Electron loopback 系统声音 + MediaRecorder 分段，经 preload 写盘。 */
(function () {
  const bridge = window.xcagiRecorderWindow
  if (!bridge) return
  let stream = null
  let recorder = null
  let index = 0
  let config = null
  let recordingStart = 0
  let pausedAt = null
  let pausedAccum = 0
  let segStartElapsed = 0
  let timer = null
  let stopping = false
  let rotating = false
  let sendChain = Promise.resolve()
  let stopResolve = null

  const elapsed = () => {
    if (!recordingStart) return 0
    const end = pausedAt == null ? performance.now() : pausedAt
    return Math.max(0, end - recordingStart - pausedAccum)
  }

  const pickMime = (withAudio) => {
    const candidates = withAudio
      ? ['video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus', 'video/webm']
      : ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm']
    for (const mime of candidates) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported(mime)) return mime
    }
    return ''
  }

  const startSegment = (nextIndex) => {
    index = nextIndex
    segStartElapsed = elapsed()
    const options = {
      videoBitsPerSecond: config.videoBitsPerSecond,
      audioBitsPerSecond: config.audioBitsPerSecond,
    }
    const mime = pickMime(Boolean(config.captureAudio))
    if (mime) options.mimeType = mime
    const rec = new MediaRecorder(stream, options)
    recorder = rec
    sendChain = Promise.resolve()
    rec.ondataavailable = (event) => {
      if (!event.data || !event.data.size) return
      const chunkIndex = nextIndex
      sendChain = sendChain.then(async () => {
        const buffer = await event.data.arrayBuffer()
        bridge.chunk({ index: chunkIndex, final: false, data: buffer })
      }).catch(() => undefined)
    }
    rec.onstop = () => {
      const durationSeconds = Math.max(0, (elapsed() - segStartElapsed) / 1000)
      const chunkIndex = nextIndex
      sendChain = sendChain.then(() => {
        bridge.chunk({ index: chunkIndex, final: true, durationSeconds })
        if (stopResolve) {
          const resolve = stopResolve
          stopResolve = null
          resolve()
        }
      }).catch(() => undefined)
    }
    bridge.segmentStart(nextIndex)
    rec.start(1000)
  }

  const stopCurrent = () => new Promise((resolve) => {
    const rec = recorder
    if (!rec || rec.state === 'inactive') {
      resolve()
      return
    }
    stopResolve = resolve
    try {
      rec.stop()
    } catch {
      resolve()
    }
  })

  const rotate = async () => {
    if (rotating || stopping) return
    rotating = true
    try {
      const nextIndex = index + 1
      await stopCurrent()
      if (!stopping && stream) startSegment(nextIndex)
    } finally {
      rotating = false
    }
  }

  const tick = () => {
    if (stopping || pausedAt != null || !config) return
    if (elapsed() - segStartElapsed >= config.segmentSeconds * 1000) void rotate()
  }

  window.__xcagiRecorderStart = async (nextConfig) => {
    config = nextConfig || {}
    try {
      const fps = config.fps || 10
      const video = { frameRate: { ideal: fps, max: fps } }
      if (config.targetHeight > 0) video.height = { max: config.targetHeight }
      const withAudio = Boolean(config.captureAudio)
      try {
        stream = await navigator.mediaDevices.getDisplayMedia({ video, audio: withAudio })
      } catch (constraintError) {
        stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: withAudio })
      }
      recordingStart = performance.now()
      pausedAt = null
      pausedAccum = 0
      segStartElapsed = 0
      stopping = false
      startSegment(1)
      timer = window.setInterval(tick, 500)
      bridge.started()
      return true
    } catch (error) {
      try {
        if (stream) stream.getTracks().forEach((track) => track.stop())
      } catch {
        /* 忽略清理异常 */
      }
      stream = null
      bridge.failed(error && error.message ? error.message : '无法开始采集屏幕与系统声音')
      return false
    }
  }

  bridge.onPause(() => {
    if (recorder && recorder.state === 'recording') {
      try {
        recorder.pause()
      } catch {
        /* 忽略 */
      }
    }
    pausedAt = performance.now()
  })

  bridge.onResume(() => {
    if (pausedAt != null) {
      pausedAccum += performance.now() - pausedAt
      pausedAt = null
    }
    if (recorder && recorder.state === 'paused') {
      try {
        recorder.resume()
      } catch {
        /* 忽略 */
      }
    }
  })

  bridge.onStop(async () => {
    if (stopping) return
    stopping = true
    if (timer) {
      clearInterval(timer)
      timer = null
    }
    try {
      await stopCurrent()
    } catch {
      /* 忽略 */
    }
    try {
      if (stream) stream.getTracks().forEach((track) => track.stop())
    } catch {
      /* 忽略 */
    }
    stream = null
    bridge.stopped()
  })

  bridge.ready()
})()
