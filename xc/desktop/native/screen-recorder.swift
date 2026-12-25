import AVFoundation
import CoreGraphics
import CoreMedia
import Foundation
import ScreenCaptureKit

/// macOS 长录屏原生助手：ScreenCaptureKit 采集整块主屏 + 系统声音（不采集麦克风），
/// AVAssetWriter 按固定时长切段写入 mp4。stdin 读取 JSON 行命令，stdout 输出 JSON 行事件。
/// 由桌面端主进程按需编译并常驻调度，进程退出时自动收尾当前分段。

struct SegmentInfo: Codable {
    let index: Int
    let path: String
    let startedAt: String
    let durationSeconds: Double
    var bytes: Int64
    var status: String
}

let emitLock = NSLock()

func emit(_ object: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: object),
          let line = String(data: data, encoding: .utf8) else { return }
    emitLock.lock()
    FileHandle.standardOutput.write((line + "\n").data(using: .utf8)!)
    emitLock.unlock()
}

func emitError(_ code: String, _ message: String) {
    emit(["event": "error", "code": code, "message": message])
}

func hostNow() -> CMTime {
    CMClockGetTime(CMClockGetHostTimeClock())
}

func isoTime(_ date: Date) -> String {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return formatter.string(from: date)
}

func fileStamp(_ date: Date) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
    return formatter.string(from: date)
}

func evenDimension(_ value: Int) -> Int {
    let clamped = max(2, value)
    return clamped % 2 == 0 ? clamped : clamped - 1
}

final class Recorder: NSObject, SCStreamOutput, SCStreamDelegate {
    private let workQueue = DispatchQueue(label: "com.xcagi.screen-recorder.writer")
    private let finishGroup = DispatchGroup()
    private var stream: SCStream?
    private var configuration: SCStreamConfiguration?
    private var outputDir = ""
    private var sessionStamp = ""
    private var segmentSeconds = 900
    private var fps = 10
    private var captureAudio = true

    private var writer: AVAssetWriter?
    private var videoInput: AVAssetWriterInput?
    private var audioInput: AVAssetWriterInput?
    private var currentSegment: SegmentInfo?
    private var segmentStartedDate: Date?
    private var segmentBasePTS: CMTime?
    private var pausedAccum = CMTime.zero
    private var lastAppendedPTS: CMTime?
    private var sessionStarted = false
    private var segmentHasData = false
    private var nextSegmentIndex = 1
    private var segments: [SegmentInfo] = []

    private var recording = false
    private var paused = false
    private var pausedAt: CMTime?
    private var stopping = false
    private var activity: NSObjectProtocol?

    // MARK: - Commands

    func start(options: [String: Any]) async {
        guard !recording else {
            emitError("already_recording", "已在录制中")
            return
        }
        let dir = String(options["outputDir"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !dir.isEmpty else {
            emitError("invalid_options", "缺少保存目录")
            return
        }
        if !CGPreflightScreenCaptureAccess() {
            _ = CGRequestScreenCaptureAccess()
            emitError("screen_permission_required", "请在系统设置 → 隐私与安全性 → 录屏与系统录音中允许 XCAGI，然后重新开始录制")
            return
        }
        let seconds = max(5, min(6 * 3600, Int(options["segmentSeconds"] as? Double ?? Double(options["segmentSeconds"] as? Int ?? 900))))
        let fps = max(1, min(60, Int(options["fps"] as? Double ?? Double(options["fps"] as? Int ?? 10))))
        let targetHeight = max(0, Int(options["height"] as? Double ?? Double(options["height"] as? Int ?? 1080)))
        let audio = options["captureAudio"] as? Bool ?? true

        do {
            try FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) ?? content.displays.first else {
                emitError("no_display", "未找到可录制的显示器")
                return
            }
            let filter = SCContentFilter(display: display, excludingWindows: [])
            let config = SCStreamConfiguration()
            let pixelWidth = max(1, Int(display.width))
            let pixelHeight = max(1, Int(display.height))
            var outHeight = pixelHeight
            var outWidth = pixelWidth
            if targetHeight > 0 && targetHeight < pixelHeight {
                outHeight = targetHeight
                outWidth = Int((Double(pixelWidth) * Double(targetHeight) / Double(pixelHeight)).rounded())
            }
            config.width = evenDimension(outWidth)
            config.height = evenDimension(outHeight)
            config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
            config.pixelFormat = kCVPixelFormatType_32BGRA
            config.showsCursor = true
            config.queueDepth = 6
            config.capturesAudio = audio
            config.excludesCurrentProcessAudio = true
            config.sampleRate = 48_000
            config.channelCount = 2
            if #available(macOS 14.0, *) {
                config.scalesToFit = true
            }

            let stream = SCStream(filter: filter, configuration: config, delegate: self)
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: workQueue)
            if audio {
                try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: workQueue)
            }

            workQueue.sync {
                self.stream = stream
                self.configuration = config
                self.outputDir = dir
                self.segmentSeconds = seconds
                self.fps = fps
                self.captureAudio = audio
                let now = Date()
                self.sessionStamp = fileStamp(now)
                self.segments = []
                self.nextSegmentIndex = 1
                self.recording = true
                self.paused = false
                self.pausedAt = nil
                self.stopping = false
                self.pausedAccum = .zero
                self.segmentBasePTS = nil
                self.lastAppendedPTS = nil
                self.segmentHasData = false
                self.sessionStarted = false
            }
            // 录制期间阻止系统空闲休眠；显示休眠关闭保证长时间连续采集。
            activity = ProcessInfo.processInfo.beginActivity(
                options: [.userInitiated, .idleDisplaySleepDisabled, .idleSystemSleepDisabled],
                reason: "XCMAX 长录屏进行中"
            )
            try await stream.startCapture()
            emit([
                "event": "started",
                "displayId": display.displayID,
                "sourceWidth": pixelWidth,
                "sourceHeight": pixelHeight,
                "width": config.width,
                "height": config.height,
                "fps": fps,
                "segmentSeconds": seconds,
                "captureAudio": audio,
                "outputDir": dir,
            ])
        } catch {
            workQueue.sync {
                self.recording = false
                self.stream = nil
            }
            if let activity = activity {
                ProcessInfo.processInfo.endActivity(activity)
                self.activity = nil
            }
            emitError("start_failed", "启动录屏失败：\(error.localizedDescription)")
        }
    }

    func pause() {
        let changed = workQueue.sync { () -> Bool in
            guard recording, !paused else { return false }
            paused = true
            pausedAt = hostNow()
            return true
        }
        if changed { emit(["event": "paused"]) }
    }

    func resume() {
        var changed = false
        workQueue.sync {
            guard recording, paused else { return }
            if let pausedAt {
                pausedAccum = CMTimeAdd(pausedAccum, CMTimeSubtract(hostNow(), pausedAt))
            }
            paused = false
            self.pausedAt = nil
            changed = true
        }
        if changed { emit(["event": "resumed"]) }
    }

    func stop() async {
        let alreadyStopping = workQueue.sync { () -> Bool in
            if stopping { return true }
            stopping = true
            if recording { finishCurrentSegment() }
            recording = false
            paused = false
            return false
        }
        if alreadyStopping { return }
        let activeStream = workQueue.sync { self.stream }
        if let activeStream {
            try? await activeStream.stopCapture()
            try? activeStream.removeStreamOutput(self, type: .screen)
            if captureAudio {
                try? activeStream.removeStreamOutput(self, type: .audio)
            }
        }
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            finishGroup.notify(queue: .global()) { continuation.resume() }
        }
        if let activity = activity {
            ProcessInfo.processInfo.endActivity(activity)
            self.activity = nil
        }
        let snapshot = workQueue.sync { segments }
        emit([
            "event": "stopped",
            "segments": snapshot.map { segment -> [String: Any] in
                [
                    "index": segment.index,
                    "path": segment.path,
                    "startedAt": segment.startedAt,
                    "durationSeconds": segment.durationSeconds,
                    "bytes": segment.bytes,
                    "status": segment.status,
                ]
            },
            "totalSeconds": snapshot.reduce(0.0) { $0 + $1.durationSeconds },
        ])
    }

    func status() {
        let snapshot = workQueue.sync { () -> [String: Any] in
            [
                "recording": recording,
                "paused": paused,
                "segments": segments.count,
                "currentIndex": nextSegmentIndex,
            ]
        }
        var payload = snapshot
        payload["event"] = "status"
        emit(payload)
    }

    // MARK: - Writer lifecycle (workQueue only)

    private func startNewSegment(at pts: CMTime) {
        let now = Date()
        let index = nextSegmentIndex
        let filename = "长录屏_\(sessionStamp)_\(String(format: "%03d", index)).mp4"
        let path = (outputDir as NSString).appendingPathComponent(filename)
        let url = URL(fileURLWithPath: path)
        let width = configuration?.width ?? 1920
        let height = configuration?.height ?? 1080
        let frameRate = max(1, fps)
        let bitrate = max(800_000, Int(Double(width * height) * Double(frameRate) * 0.09))
        do {
            let newWriter = try AVAssetWriter(outputURL: url, fileType: .mp4)
            let videoSettings: [String: Any] = [
                AVVideoCodecKey: AVVideoCodecType.h264,
                AVVideoWidthKey: width,
                AVVideoHeightKey: height,
                AVVideoCompressionPropertiesKey: [
                    AVVideoAverageBitRateKey: bitrate,
                    AVVideoMaxKeyFrameIntervalKey: max(1, frameRate * 2),
                    AVVideoExpectedSourceFrameRateKey: frameRate,
                    AVVideoProfileLevelKey: AVVideoProfileLevelH264HighAutoLevel,
                ],
            ]
            let vInput = AVAssetWriterInput(mediaType: .video, outputSettings: videoSettings)
            vInput.expectsMediaDataInRealTime = true
            guard newWriter.canAdd(vInput) else {
                emitError("writer_failed", "无法创建视频写入器")
                return
            }
            newWriter.add(vInput)
            var aInput: AVAssetWriterInput?
            if captureAudio {
                let audioSettings: [String: Any] = [
                    AVFormatIDKey: kAudioFormatMPEG4AAC,
                    AVNumberOfChannelsKey: 2,
                    AVSampleRateKey: 48_000,
                    AVEncoderBitRateKey: 128_000,
                ]
                let candidate = AVAssetWriterInput(mediaType: .audio, outputSettings: audioSettings)
                candidate.expectsMediaDataInRealTime = true
                if newWriter.canAdd(candidate) {
                    newWriter.add(candidate)
                    aInput = candidate
                }
            }
            guard newWriter.startWriting() else {
                emitError("writer_failed", "写入器启动失败：\(newWriter.error?.localizedDescription ?? "未知错误")")
                return
            }
            writer = newWriter
            videoInput = vInput
            audioInput = aInput
            sessionStarted = false
            segmentHasData = false
            segmentBasePTS = pts
            pausedAccum = .zero
            lastAppendedPTS = nil
            segmentStartedDate = now
            currentSegment = SegmentInfo(
                index: index,
                path: path,
                startedAt: isoTime(now),
                durationSeconds: 0,
                bytes: 0,
                status: "recording"
            )
            nextSegmentIndex = index + 1
            emit(["event": "segment-start", "index": index, "path": path, "startedAt": isoTime(now)])
        } catch {
            emitError("writer_failed", "无法创建分段文件：\(error.localizedDescription)")
        }
    }

    private func finishCurrentSegment() {
        guard let activeWriter = writer else { return }
        let activeVideo = videoInput
        let activeAudio = audioInput
        let info = currentSegment
        var duration = 0.0
        if let base = segmentBasePTS, let last = lastAppendedPTS {
            duration = max(0, CMTimeGetSeconds(CMTimeSubtract(CMTimeSubtract(last, base), pausedAccum)))
        }
        activeVideo?.markAsFinished()
        activeAudio?.markAsFinished()
        writer = nil
        videoInput = nil
        audioInput = nil
        currentSegment = nil
        segmentBasePTS = nil
        pausedAccum = .zero
        lastAppendedPTS = nil
        sessionStarted = false
        segmentHasData = false
        guard let info else { return }
        let path = info.path
        let index = info.index
        let startedAt = info.startedAt
        let endedAt = isoTime(Date())
        finishGroup.enter()
        activeWriter.finishWriting {
            let size = (try? FileManager.default.attributesOfItem(atPath: path)[.size] as? NSNumber)?.int64Value ?? 0
            let ok = activeWriter.status == .completed
            let segment: SegmentInfo = SegmentInfo(
                index: index,
                path: path,
                startedAt: startedAt,
                durationSeconds: duration,
                bytes: size,
                status: ok ? "ok" : "failed"
            )
            emit([
                "event": "segment",
                "index": index,
                "path": path,
                "startedAt": startedAt,
                "endedAt": endedAt,
                "durationSeconds": duration,
                "bytes": size,
                "status": segment.status,
            ])
            self.workQueue.async {
                if let position = self.segments.firstIndex(where: { $0.index == index }) {
                    self.segments[position] = segment
                } else {
                    self.segments.append(segment)
                }
                self.segments.sort { $0.index < $1.index }
            }
            self.finishGroup.leave()
        }
    }

    private func append(_ sample: CMSampleBuffer, type: SCStreamOutputType) {
        guard recording, !paused else { return }
        if type == .screen, CMSampleBufferGetImageBuffer(sample) == nil { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sample)
        guard pts.isValid, pts.isNumeric else { return }

        if writer == nil {
            startNewSegment(at: pts)
        }
        guard let activeWriter = writer, let base = segmentBasePTS else { return }
        let elapsed = CMTimeSubtract(CMTimeSubtract(pts, base), pausedAccum)
        if segmentHasData && CMTimeGetSeconds(elapsed) >= Double(segmentSeconds) {
            finishCurrentSegment()
            startNewSegment(at: pts)
        }
        guard let writerNow = writer, let baseNow = segmentBasePTS else { return }
        let input = type == .screen ? videoInput : audioInput
        guard let input, input.isReadyForMoreMediaData else { return }
        let offset = CMTimeAdd(baseNow, pausedAccum)
        guard let adjusted = retime(sample, by: offset) else { return }
        if !sessionStarted {
            writerNow.startSession(atSourceTime: .zero)
            sessionStarted = true
        }
        if input.append(adjusted) {
            segmentHasData = true
            lastAppendedPTS = pts
        } else if let error = activeWriter.error {
            emitError("append_failed", "写入失败：\(error.localizedDescription)")
        }
    }

    private func retime(_ sample: CMSampleBuffer, by offset: CMTime) -> CMSampleBuffer? {
        let count = CMSampleBufferGetNumSamples(sample)
        guard count > 0 else { return nil }
        let pts = CMSampleBufferGetPresentationTimeStamp(sample)
        let total = CMSampleBufferGetDuration(sample)
        let perSample: CMTime
        if count == 1 {
            perSample = total
        } else if total.isValid && total.isNumeric {
            perSample = CMTime(seconds: CMTimeGetSeconds(total) / Double(count), preferredTimescale: 48_000)
        } else {
            perSample = CMTime(value: 1, timescale: 48_000)
        }
        var timing = CMSampleTimingInfo(
            duration: perSample,
            presentationTimeStamp: CMTimeSubtract(pts, offset),
            decodeTimeStamp: .invalid
        )
        var out: CMSampleBuffer?
        let status = CMSampleBufferCreateCopyWithNewTiming(
            allocator: kCFAllocatorDefault,
            sampleBuffer: sample,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleBufferOut: &out
        )
        return status == noErr ? out : nil
    }

    // MARK: - SCStreamOutput / SCStreamDelegate

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        switch type {
        case .screen:
            append(sampleBuffer, type: .screen)
        case .audio:
            append(sampleBuffer, type: .audio)
        default:
            break
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        let expected = workQueue.sync { stopping }
        guard !expected else { return }
        workQueue.sync {
            guard recording else { return }
            recording = false
            paused = false
            finishCurrentSegment()
        }
        if let activity = activity {
            ProcessInfo.processInfo.endActivity(activity)
            self.activity = nil
        }
        emitError("stream_stopped", "录屏被系统中断：\(error.localizedDescription)")
    }
}

@main
struct Main {
    static func main() async {
        let recorder = Recorder()
        while let line = readLine(strippingNewline: true) {
            if line.isEmpty { continue }
            guard let data = line.data(using: .utf8),
                  let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let command = object["cmd"] as? String else { continue }
            switch command {
            case "start":
                await recorder.start(options: object)
            case "pause":
                recorder.pause()
            case "resume":
                recorder.resume()
            case "status":
                recorder.status()
            case "stop":
                await recorder.stop()
                return
            default:
                emitError("unknown_command", "未知命令：\(command)")
            }
        }
        await recorder.stop()
    }
}
