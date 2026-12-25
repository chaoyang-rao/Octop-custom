import AVFoundation
import Foundation
import Darwin

private protocol StreamingDecoder {
    func recognize(_ samples: [Int16]) throws -> (String, String)?
}

// Construction precedes capture. Feed and flush run only on OfflineWake.worker.
final class BusinessDecoder: StreamingDecoder, @unchecked Sendable {
    typealias Handle = UnsafeMutableRawPointer
    typealias Open = @convention(c) (UnsafePointer<CChar>, UnsafePointer<CChar>) -> Handle?
    typealias Drop = @convention(c) (Handle) -> Void
    typealias Decode = @convention(c) (Handle, UnsafePointer<Int16>?, Int32, Int32) -> UnsafePointer<CChar>?
    private let decoder: Handle
    private let feed: Decode
    private let drop: Drop
    private let sampleRate: Int32
    private static let library: Handle? = {
        guard let path=Bundle.main.privateFrameworksURL?.appendingPathComponent("libOctopASR.dylib").path else { return nil }
        return dlopen(path,RTLD_LOCAL | RTLD_NOW)
    }()

    init(resources:URL, rate:Float, words:String) throws {
        let unavailable=CompanionError.unavailable("本机中英转写模型未就绪。")
        guard let library=Self.library, words.utf8.count<=8192,let create=dlsym(library,"OctopASRCreate"),
              let release=dlsym(library,"OctopASRDestroy"),let process=dlsym(library,"OctopASRFeed") else { throw unavailable }
        let open=unsafeBitCast(create,to:Open.self)
        guard let pointer=resources.appendingPathComponent("BusinessASR").path.withCString({ path in
            words.withCString { dictionary in open(path,dictionary) }
        }) else { throw unavailable }
        decoder=pointer
        feed=unsafeBitCast(process,to:Decode.self)
        drop=unsafeBitCast(release,to:Drop.self)
        sampleRate=Int32(rate)
    }
    deinit { drop(decoder) }

    func recognize(_ samples:[Int16]) throws -> (String,String)? {
        guard let raw=feed(decoder,samples,Int32(samples.count),sampleRate) else {
            throw CompanionError.unavailable("本机识别失败，请重新开始。")
        }
        if raw.pointee==0 {return nil}
        let result=try JSONSerialization.jsonObject(with:Data(String(cString:raw).utf8)) as? [String:Any]
        return (result?["final"] as? Bool == true ? "wakeFinal" : "wakePartial",result?["text"] as? String ?? "")
    }
}

final class OfflineRecognizer: StreamingDecoder {
    private typealias Pointer = UnsafeMutableRawPointer
    private typealias Load = @convention(c) (UnsafePointer<CChar>) -> Pointer?
    private typealias Create = @convention(c) (Pointer, Float) -> Pointer?
    private typealias Drop = @convention(c) (Pointer) -> Void
    private typealias Feed = @convention(c) (Pointer, UnsafePointer<Int16>, Int32) -> Int32
    private typealias Read = @convention(c) (Pointer) -> UnsafePointer<CChar>?
    private let library: Pointer
    private let model: Pointer
    private let recognizer: Pointer
    private let freeModel: Drop
    private let freeRecognizer: Drop
    private let feed: Feed
    private let result: Read
    private let partial: Read
    private var previous = ""

    init(resources: URL, rate: Float) throws {
        let error = CompanionError.unavailable("离线中文语音组件未就绪，请检查安装包。")
        let directory = resources.appendingPathComponent("voice")
        guard let handle = dlopen(directory.appendingPathComponent("libvosk.dyld").path, RTLD_NOW | RTLD_LOCAL) else { throw error }
        var loaded = false
        defer { if !loaded { dlclose(handle) } }
        func function<T>(_ name: String) throws -> T {
            guard let symbol = dlsym(handle, name) else { throw error }
            return unsafeBitCast(symbol, to: T.self)
        }
        let silence: @convention(c) (Int32) -> Void = try function("vosk_set_log_level")
        silence(-1)
        let load: Load = try function("vosk_model_new")
        let create: Create = try function("vosk_recognizer_new")
        library = handle
        freeModel = try function("vosk_model_free")
        freeRecognizer = try function("vosk_recognizer_free")
        feed = try function("vosk_recognizer_accept_waveform_s")
        result = try function("vosk_recognizer_result")
        partial = try function("vosk_recognizer_partial_result")
        guard let m = directory.appendingPathComponent("model").path.withCString({ load($0) }) else { throw error }
        guard let r = create(m, rate) else { freeModel(m); throw error }
        model = m
        recognizer = r
        loaded = true
    }

    deinit { freeRecognizer(recognizer); freeModel(model); dlclose(library) }

    func recognize(_ samples: [Int16]) throws -> (String, String)? {
        let status = feed(recognizer, samples, Int32(samples.count))
        guard status >= 0, let json = (status == 1 ? result : partial)(recognizer),
              let value = try JSONSerialization.jsonObject(with: Data(String(cString: json).utf8)) as? [String: Any] else {
            throw CompanionError.unavailable("语音识别中断，请重新开启。")
        }
        let text = value[status == 1 ? "text" : "partial"] as? String ?? ""
        if status == 1 { previous = ""; return ("wakeFinal", text) }
        if text == previous { return nil }
        previous = text
        return ("wakePartial", text)
    }
}

@MainActor
final class OfflineWake {
    private var engine: AVAudioEngine?
    private var session: String?
    private var decoder: (any StreamingDecoder)?
    private var changeObserver: NSObjectProtocol?
    private let worker = DispatchQueue(label: "octop.local-speech", qos: .userInitiated)
    func stop(_ id: String? = nil) {
        guard id == nil || id == session else { return }
        session = nil
        decoder = nil
        if let changeObserver { NotificationCenter.default.removeObserver(changeObserver) }
        changeObserver = nil
        engine?.stop()
        engine?.inputNode.removeTap(onBus: 0)
        engine = nil
    }

    func finish(_ id: String) async -> String {
        guard id==session, let decoder=decoder as? BusinessDecoder else { return "" }
        engine?.stop()
        let value:String=await withCheckedContinuation { resume in
            worker.async {
                let final = try? decoder.recognize([])
                DispatchQueue.main.async { resume.resume(returning:final?.1 ?? "") }
            }
        }
        guard session==id else { return "" }
        stop(id)
        return value
    }

    func start(_ id: String, words: String? = nil, realtime: Bool = false, notify: @escaping @MainActor ([String: Any]) -> Void) async throws {
        guard UUID(uuidString: id) != nil, let resources = Bundle.main.resourceURL else {
            throw CompanionError.unavailable("请重新打开离线语音。")
        }
        stop()
        session = id
        do {
            guard await AVCaptureDevice.requestAccess(for: .audio) else {
                throw CompanionError.unavailable("请在系统设置中允许桌宠使用麦克风。")
            }
            guard session == id else { throw CancellationError() }
            let audio = AVAudioEngine()
            let input = audio.inputNode
            if realtime { try? input.setVoiceProcessingEnabled(true) }
            let format = input.outputFormat(forBus: 0)
            guard format.sampleRate >= 16000, format.channelCount > 0, format.commonFormat == .pcmFormatFloat32, !format.isInterleaved else {
                throw CompanionError.unavailable("请选择采样率至少为 16 kHz 的麦克风。")
            }
            let rate = Float(format.sampleRate)
            let decoder = try await Task.detached(priority: .userInitiated) { () throws -> any StreamingDecoder in
                if let words { return try BusinessDecoder(resources:resources,rate:rate,words:words) }
                return try OfflineRecognizer(resources: resources, rate: rate)
            }.value
            guard session == id else { throw CancellationError() }
            self.decoder = decoder
            let queue = worker
            let slots = DispatchSemaphore(value: 8)
            let emit: @MainActor (String, String) -> Void = { [weak self] type, text in
                guard let self, self.session == id else { return }
                if type == "wakeError" { self.stop(id) }
                if type == "wakeLevel" {
                    notify(["type":type, "contextKey":id, "data": Double(text) ?? 0])
                } else {
                    notify(["type":type, "contextKey":id, type == "wakeError" ? "error" : "text":text])
                }
            }
            // Only the opted-in voice session needs audio in the local WebView.
            let sendPCM: @MainActor (String) -> Void = { [weak self] encoded in
                guard self?.session == id else { return }
                notify(["type":"wakePCM","contextKey":id,"text":encoded,"data":rate])
            }
            let meter = VoiceMeter()
            input.installTap(onBus: 0, bufferSize: 2048, format: format) { buffer, _ in
                guard let channel = buffer.floatChannelData?[0], buffer.frameLength > 0,
                      slots.wait(timeout: .now()) == .success else { return }
                let pcm = UnsafeBufferPointer(start: channel, count: Int(buffer.frameLength)).map {
                    Int16(max(-32767, min(32767, $0 * 32767)))
                }
                queue.async {
                    defer { slots.signal() }
                    if realtime {
                        let encoded = pcm.withUnsafeBytes { Data($0).base64EncodedString() }
                        DispatchQueue.main.async { sendPCM(encoded) }
                    }
                    if let peak = meter.read(pcm) {
                        DispatchQueue.main.async { emit("wakeLevel", String(peak)) }
                    }
                    do {
                        if let (type, text) = try decoder.recognize(pcm) {
                            DispatchQueue.main.async { emit(type, text) }
                        }
                    } catch {
                        DispatchQueue.main.async { emit("wakeError", "离线识别已中断，请重新打开。") }
                    }
                }
            }
            engine = audio
            try audio.start()
            changeObserver = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: audio, queue: .main) { _ in
                Task { @MainActor in emit("wakeError", "音频设备已切换，请重新开启免提。") }
            }
        } catch { stop(id); throw error }
    }
}

private final class VoiceMeter {
    private var last = 0.0
    func read(_ pcm: [Int16]) -> Double? {
        let now = ProcessInfo.processInfo.systemUptime
        guard now - last >= 0.06 else { return nil }
        last = now
        let sum = pcm.reduce(0.0) { $0 + Double($1) * Double($1) }
        return min(1.0, sqrt(sum / Double(pcm.count)) / 3400)
    }
}
