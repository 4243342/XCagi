import { BlobSource, BufferTarget, CanvasSink, CanvasSource, Input, MP4, Output, QTFF, WEBM, WebMOutputFormat } from 'mediabunny'

// Send sparse, independently seekable frames to the existing PyAV timeline.
// Keep presentation times relative to the first frame and never copy the audio track.
export async function videoSamples(file: File, signal?: AbortSignal): Promise<Blob> {
  signal?.throwIfAborted()
  const input = new Input({ source: new BlobSource(file), formats: [MP4, QTFF, WEBM] })
  const dispose = () => input.dispose()
  signal?.addEventListener('abort', dispose, { once: true })
  const output = new Output({ format: new WebMOutputFormat(), target: new BufferTarget() })
  try {
    const track = await input.getPrimaryVideoTrack()
    if (!track || !(await track.canDecode())) throw new Error('unsupported video track')
    const w = await track.getDisplayWidth(), h = await track.getDisplayHeight()
    if (!(w > 0 && h > 0 && w * h <= 16_777_216)) throw new Error('invalid dimensions')
    const start = await track.getFirstTimestamp(), duration = await track.computeDuration() - start
    if (!Number.isFinite(duration) || duration <= 0) throw new Error('invalid duration')
    const scale = Math.min(1, 768 / w, 640 / h)
    const width = 2 * Math.ceil(w * scale / 2), height = 2 * Math.ceil(h * scale / 2)
    const sink = new CanvasSink(track, { width, height, fit: 'contain', poolSize: 1 })
    const canvas = new OffscreenCanvas(width, height)
    const ctx = canvas.getContext('2d')!
    const source = new CanvasSource(canvas, { codec: 'vp8', bitrate: 2_000_000 })
    output.addVideoTrack(source)
    await output.start()
    let last = -1, end = 0
    const times = Array.from({ length: 10 }, (_, i) => start + duration * .99 * i / 9)
    for await (const frame of sink.canvasesAtTimestamps(times)) {
      signal?.throwIfAborted()
      if (!frame) continue
      const time = Math.round((frame.timestamp - start) * 1000) / 1000
      if (time <= last) continue
      ctx.drawImage(frame.canvas, 0, 0)
      await source.add(time, frame.duration, { keyFrame: true })
      last = time
      end = time + frame.duration
    }
    if (last < 0 || end < duration * .8) throw new Error('incomplete video')
    await output.finalize()
    return new Blob([output.target.buffer!], { type: 'video/webm' })
  } finally {
    signal?.removeEventListener('abort', dispose)
    dispose()
    if (output.state === 'started') await output.cancel()
  }
}
