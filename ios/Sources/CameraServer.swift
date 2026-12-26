import AVFoundation
import CryptoKit
import CoreImage
import Network
import UIKit

/// Todo el estado de cámara y red se maneja en la cola `q`.
final class CameraServer: NSObject, ObservableObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    @Published var address = "-"
    @Published var status = "Esperando a la PC"
    @Published var user = UserDefaults.standard.string(forKey: "user") ?? "freecam" {
        didSet { UserDefaults.standard.set(user, forKey: "user") }
    }
    @Published var password = UserDefaults.standard.string(forKey: "password") ?? CameraServer.newPassword() {
        didSet { UserDefaults.standard.set(password, forKey: "password") }
    }

    private static func newPassword() -> String {
        let p = String(format: "%06d", Int.random(in: 0...999_999))
        UserDefaults.standard.set(p, forKey: "password")
        return p
    }
    let session = AVCaptureSession()

    private let q = DispatchQueue(label: "freecam")
    private let output = AVCaptureVideoDataOutput()
    private let ci = CIContext()
    private var listener: NWListener?
    private var client: NWConnection?
    private var sending = false
    private var device: AVCaptureDevice?
    private var width: Int32 = 1280
    private var height: Int32 = 720
    private var fps: Double = 30
    private var quality: Double = 0.6
    private var configured = false

    private lazy var cameras: [AVCaptureDevice] = AVCaptureDevice.DiscoverySession(
        deviceTypes: [.builtInWideAngleCamera, .builtInUltraWideCamera, .builtInTelephotoCamera],
        mediaType: .video, position: .unspecified).devices

    func start() {
        address = Self.wifiAddress() ?? "sin WiFi"
        AVCaptureDevice.requestAccess(for: .video) { ok in
            guard ok else {
                self.show("Falta permiso de cámara (Ajustes > Freecam)")
                return
            }
            self.q.async {
                if !self.configured { self.setup() }
                if !self.session.isRunning { self.session.startRunning() }
                if self.listener == nil { self.listen() }
            }
        }
    }

    private func show(_ text: String) {
        DispatchQueue.main.async { self.status = text }
    }

    // MARK: cámara

    private func setup() {
        output.alwaysDiscardsLateVideoFrames = true
        output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        output.setSampleBufferDelegate(self, queue: q)
        if session.canAddOutput(output) { session.addOutput(output) }
        let back = cameras.first { $0.position == .back && $0.deviceType == .builtInWideAngleCamera }
        if let cam = back ?? cameras.first { select(cam) }
        configured = true
    }

    private func select(_ cam: AVCaptureDevice) {
        guard let input = try? AVCaptureDeviceInput(device: cam) else { return }
        session.beginConfiguration()
        session.inputs.forEach { session.removeInput($0) }
        if session.canAddInput(input) {
            session.addInput(input)
            device = cam
        }
        if let c = output.connection(with: .video), c.isVideoOrientationSupported {
            c.videoOrientation = .landscapeRight
        }
        session.commitConfiguration()
        applyFormat()
    }

    private func applyFormat() {
        guard let d = device else { return }
        let match = d.formats.first { f in
            let s = CMVideoFormatDescriptionGetDimensions(f.formatDescription)
            return s.width == width && s.height == height
                && f.videoSupportedFrameRateRanges.contains { $0.maxFrameRate >= fps }
        }
        guard let format = match, (try? d.lockForConfiguration()) != nil else {
            show("Esta cámara no admite \(width)x\(height) a \(Int(fps)) fps")
            return
        }
        d.activeFormat = format
        let frame = CMTime(value: 1, timescale: CMTimeScale(fps))
        d.activeVideoMinFrameDuration = frame
        d.activeVideoMaxFrameDuration = frame
        d.unlockForConfiguration()
    }

    private func clamp<T: Comparable>(_ v: T, _ lo: T, _ hi: T) -> T { min(max(v, lo), hi) }

    private func handle(_ m: [String: Any]) {
        guard let cmd = m["cmd"] as? String else { return }
        let value = (m["value"] as? NSNumber)?.doubleValue ?? 0

        switch cmd {
        case "camera":
            if let id = m["value"] as? String, let cam = cameras.first(where: { $0.uniqueID == id }) {
                select(cam)
                sendInfo()
            }
            return
        case "format":
            width = (m["width"] as? NSNumber)?.int32Value ?? width
            height = (m["height"] as? NSNumber)?.int32Value ?? height
            fps = (m["fps"] as? NSNumber)?.doubleValue ?? fps
            applyFormat()
            sendInfo()
            return
        case "quality":
            quality = clamp(value, 0.2, 0.95)
            return
        default:
            break
        }

        guard let d = device, (try? d.lockForConfiguration()) != nil else { return }
        defer { d.unlockForConfiguration() }

        switch cmd {
        case "exposure":
            // ISO y obturación manuales
            guard d.isExposureModeSupported(.custom) else { return }
            let iso = clamp(Float((m["iso"] as? NSNumber)?.doubleValue ?? 100),
                            d.activeFormat.minISO, d.activeFormat.maxISO)
            let shutter = (m["shutter"] as? NSNumber)?.doubleValue ?? 60
            let seconds = clamp(1 / max(shutter, 1),
                                d.activeFormat.minExposureDuration.seconds,
                                min(d.activeFormat.maxExposureDuration.seconds, 1 / fps))
            d.setExposureModeCustom(duration: CMTime(seconds: seconds, preferredTimescale: 1_000_000),
                                    iso: iso, completionHandler: nil)
        case "autoExposure":
            if d.isExposureModeSupported(.continuousAutoExposure) { d.exposureMode = .continuousAutoExposure }
        case "ev":
            d.setExposureTargetBias(clamp(Float(value), d.minExposureTargetBias, d.maxExposureTargetBias),
                                    completionHandler: nil)
        case "wb":
            guard d.isLockingWhiteBalanceWithCustomDeviceGainsSupported else { return }
            let t = AVCaptureDevice.WhiteBalanceTemperatureAndTintValues(temperature: Float(value), tint: 0)
            var g = d.deviceWhiteBalanceGains(for: t)
            g.redGain = clamp(g.redGain, 1, d.maxWhiteBalanceGain)
            g.greenGain = clamp(g.greenGain, 1, d.maxWhiteBalanceGain)
            g.blueGain = clamp(g.blueGain, 1, d.maxWhiteBalanceGain)
            d.setWhiteBalanceModeLocked(with: g, completionHandler: nil)
        case "autoWB":
            if d.isWhiteBalanceModeSupported(.continuousAutoWhiteBalance) {
                d.whiteBalanceMode = .continuousAutoWhiteBalance
            }
        case "focus":
            if d.isLockingFocusWithCustomLensPositionSupported {
                d.setFocusModeLocked(lensPosition: clamp(Float(value), 0, 1), completionHandler: nil)
            }
        case "autoFocus":
            if d.isFocusModeSupported(.continuousAutoFocus) { d.focusMode = .continuousAutoFocus }
        case "zoom":
            d.videoZoomFactor = clamp(CGFloat(value), 1, min(d.activeFormat.videoMaxZoomFactor, 10))
        case "torch":
            if d.hasTorch && d.isTorchAvailable { d.torchMode = value > 0 ? .on : .off }
        default:
            break
        }
    }

    // MARK: red

    private func listen() {
        guard let l = try? NWListener(using: .tcp, on: 5600) else {
            show("No se pudo abrir el puerto 5600")
            return
        }
        l.newConnectionHandler = { [weak self] c in
            guard let self else { return }
            c.start(queue: self.q)
            // Saludo: identifica la app y entrega un número de un solo uso para la contraseña.
            let nonce = UUID().uuidString
            let hello = ["app": "freecam", "name": UIDevice.current.name, "nonce": nonce]
            if let json = try? JSONSerialization.data(withJSONObject: hello) {
                c.send(content: self.packet("H", json), completion: .idempotent)
            }
            self.read(c, nonce: nonce, buffer: Data())
        }
        l.service = NWListener.Service(name: UIDevice.current.name, type: "_freecam._tcp")
        l.stateUpdateHandler = { [weak self] state in
            if case .failed = state {
                l.cancel()
                self?.listener = nil
                self?.show("Error de red: cerrá y abrí la app")
            }
        }
        l.start(queue: q)
        listener = l
    }

    private func read(_ c: NWConnection, nonce: String, buffer: Data) {
        c.receive(minimumIncompleteLength: 1, maximumLength: 4096) { [weak self] data, _, done, error in
            guard let self else { return }
            var buf = buffer
            if let data { buf.append(data) }
            while let nl = buf.firstIndex(of: 10) {
                let line = buf.subdata(in: buf.startIndex..<nl)
                buf = Data(buf[buf.index(after: nl)...])
                guard let m = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any] else { continue }
                if c === self.client {
                    self.handle(m)
                } else if self.valid(m, nonce: nonce) {
                    self.client?.cancel()
                    self.client = c
                    self.sending = false
                    self.sendInfo()
                    self.show("PC conectada")
                } else {
                    c.send(content: self.packet("E", Data("Usuario o contraseña incorrectos".utf8)),
                           completion: .idempotent)
                    self.q.asyncAfter(deadline: .now() + 2) { c.cancel() }
                    return
                }
            }
            if done || error != nil || buf.count > 65_536 {
                c.cancel()
                if c === self.client {
                    self.client = nil
                    self.show("Esperando a la PC")
                }
                return
            }
            self.read(c, nonce: nonce, buffer: buf)
        }
    }

    private func valid(_ m: [String: Any], nonce: String) -> Bool {
        let name = UserDefaults.standard.string(forKey: "user") ?? "freecam"
        let secret = UserDefaults.standard.string(forKey: "password") ?? ""
        guard !secret.isEmpty, m["user"] as? String == name, let auth = m["auth"] as? String else { return false }
        let mac = HMAC<SHA256>.authenticationCode(for: Data("\(nonce):\(name)".utf8),
                                                  using: SymmetricKey(data: Data(secret.utf8)))
        return mac.map { String(format: "%02x", $0) }.joined() == auth
    }

    private func packet(_ type: Character, _ payload: Data) -> Data {
        var out = Data([type.asciiValue!])
        var n = UInt32(payload.count).bigEndian
        out.append(Data(bytes: &n, count: 4))
        out.append(payload)
        return out
    }

    private func sendInfo() {
        guard let c = client, let d = device else { return }
        let list = cameras.map { ["id": $0.uniqueID, "name": $0.localizedName] }
        let info: [String: Any] = [
            "cameras": list,
            "current": d.uniqueID,
            "minISO": d.activeFormat.minISO,
            "maxISO": d.activeFormat.maxISO,
            "maxZoom": min(d.activeFormat.videoMaxZoomFactor, 10),
        ]
        if let json = try? JSONSerialization.data(withJSONObject: info) {
            c.send(content: packet("I", json), completion: .idempotent)
        }
    }

    func captureOutput(_ o: AVCaptureOutput, didOutput sb: CMSampleBuffer, from connection: AVCaptureConnection) {
        // Si el envío anterior no terminó, se descarta el cuadro para no acumular retraso.
        guard let c = client, !sending, let px = CMSampleBufferGetImageBuffer(sb) else { return }
        let key = CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String)
        guard let jpg = ci.jpegRepresentation(of: CIImage(cvPixelBuffer: px),
                                              colorSpace: CGColorSpaceCreateDeviceRGB(),
                                              options: [key: quality]) else { return }
        sending = true
        c.send(content: packet("J", jpg), completion: .contentProcessed { [weak self] _ in
            if self?.client === c { self?.sending = false }
        })
    }

    private static func wifiAddress() -> String? {
        var list: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&list) == 0 else { return nil }
        defer { freeifaddrs(list) }
        var p = list
        while let i = p {
            let a = i.pointee
            if let sa = a.ifa_addr, sa.pointee.sa_family == UInt8(AF_INET), String(cString: a.ifa_name) == "en0" {
                var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                getnameinfo(sa, socklen_t(sa.pointee.sa_len), &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST)
                return String(cString: host)
            }
            p = a.ifa_next
        }
        return nil
    }
}
