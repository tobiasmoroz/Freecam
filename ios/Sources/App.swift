import SwiftUI
import AVFoundation

@main
struct FreecamApp: App {
    var body: some Scene { WindowGroup { ContentView() } }
}

struct ContentView: View {
    @StateObject private var server = CameraServer()
    @Environment(\.scenePhase) private var phase

    var body: some View {
        ZStack(alignment: .bottom) {
            Preview(session: server.session).ignoresSafeArea()
            VStack(spacing: 6) {
                Text("IP: \(server.address)").font(.title3.bold())
                HStack {
                    Text("Usuario")
                    TextField("usuario", text: $server.user)
                }
                HStack {
                    Text("Contraseña")
                    TextField("contraseña", text: $server.password)
                }
                Text(server.status).font(.footnote)
            }
            .textFieldStyle(.roundedBorder)
            .textInputAutocapitalization(.never)
            .autocorrectionDisabled()
            .submitLabel(.done)
            .padding()
            .frame(maxWidth: .infinity)
            .background(.ultraThinMaterial)
        }
        .onAppear {
            UIApplication.shared.isIdleTimerDisabled = true
            server.start()
        }
        .onChange(of: phase) { p in
            if p == .active { server.start() }
        }
    }
}

struct Preview: UIViewRepresentable {
    let session: AVCaptureSession

    final class V: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
    }

    func makeUIView(context: Context) -> V {
        let v = V()
        let layer = v.layer as! AVCaptureVideoPreviewLayer
        layer.session = session
        layer.videoGravity = .resizeAspect
        return v
    }

    func updateUIView(_ uiView: V, context: Context) {}
}
