"""Freecam para Windows: recibe el video del iPhone y lo expone como cámara virtual."""
import hashlib
import hmac
import json
import os
import queue
import socket
import struct
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

try:
    import pyvirtualcam
except ImportError:
    pyvirtualcam = None
try:
    from zeroconf import ServiceBrowser, Zeroconf
except ImportError:
    Zeroconf = None

PORT = 5600
CONFIG = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "freecam.json")
FORMATS = {"720p 30": (1280, 720, 30), "720p 60": (1280, 720, 60),
           "1080p 30": (1920, 1080, 30), "1080p 60": (1920, 1080, 60),
           "4K 30": (3840, 2160, 30)}


def read_exact(sock, n):
    data = bytearray()
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("El iPhone cerró la conexión (¿PIN correcto?)")
        data += chunk
    return bytes(data)


def read_packet(sock):
    kind, size = struct.unpack(">cI", read_exact(sock, 5))
    if size > 20_000_000:
        raise ConnectionError("Datos inválidos")
    return kind, read_exact(sock, size)


def auth_message(user, password, nonce):
    mac = hmac.new(password.encode(), f"{nonce}:{user}".encode(), hashlib.sha256)
    return {"user": user, "auth": mac.hexdigest()}


def probe(ip):
    """Devuelve el nombre del iPhone si en esa IP está abierta la app."""
    try:
        with socket.create_connection((ip, PORT), timeout=0.6) as s:
            s.settimeout(1.5)
            kind, data = read_packet(s)
            hello = json.loads(data)
            if kind == b"H" and hello.get("app") == "freecam":
                return hello["name"]
    except (OSError, ValueError):
        pass
    return None


def discover():
    """Busca por Bonjour y, si no aparece nada, recorre la red local."""
    found = {}
    if Zeroconf:
        class Listener:
            def add_service(self, zc, kind, name):
                info = zc.get_service_info(kind, name, timeout=2000)
                if info:
                    for ip in info.parsed_addresses():
                        if "." in ip:
                            found[ip] = name.split("._")[0]

            def update_service(self, *args):
                pass

            def remove_service(self, *args):
                pass

        try:
            zc = Zeroconf()
            ServiceBrowser(zc, "_freecam._tcp.local.", Listener())
            time.sleep(3)
            zc.close()
        except OSError:
            pass
    if not found:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))  # no envía datos, solo elige la interfaz
                base = s.getsockname()[0].rsplit(".", 1)[0]
        except OSError:
            return found
        ips = [f"{base}.{n}" for n in range(1, 255)]
        with ThreadPoolExecutor(64) as pool:
            for ip, name in zip(ips, pool.map(probe, ips)):
                if name:
                    found[ip] = name
    return dict(found)


class App:
    def __init__(self, root):
        self.root = root
        root.title("Freecam")
        self.sock = None
        self.frames = queue.Queue(maxsize=1)
        self.events = queue.Queue()
        self.cameras = {}
        self.vcam = None
        self.mirror = tk.BooleanVar()
        self.rotation = tk.StringVar(value="0")
        self.preview = tk.BooleanVar(value=True)
        self.auto_exposure = tk.BooleanVar(value=True)
        self.auto_wb = tk.BooleanVar(value=True)
        self.auto_focus = tk.BooleanVar(value=True)
        self.remember = tk.BooleanVar(value=True)
        self.torch = tk.BooleanVar()
        self.found = {}
        saved = self.load()

        top = ttk.Frame(root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="iPhone").grid(row=0, column=0, sticky="w")
        self.phones = ttk.Combobox(top, state="readonly", width=34)
        self.phones.grid(row=0, column=1, columnspan=2, sticky="we", padx=4)
        self.search_button = ttk.Button(top, text="Buscar", command=self.search)
        self.search_button.grid(row=0, column=3)
        ttk.Label(top, text="Usuario").grid(row=1, column=0, sticky="w")
        self.user = ttk.Entry(top, width=16)
        self.user.insert(0, saved.get("user", "freecam"))
        self.user.grid(row=1, column=1, sticky="w", padx=4)
        ttk.Label(top, text="Contraseña").grid(row=1, column=2, sticky="e")
        self.password = ttk.Entry(top, width=16, show="*")
        self.password.insert(0, saved.get("password", ""))
        self.password.grid(row=1, column=3, padx=4)
        ttk.Button(top, text="Conectar", command=self.connect).grid(row=1, column=4)
        ttk.Checkbutton(top, text="Recordar", variable=self.remember).grid(row=1, column=5)

        # Solo aparece si la búsqueda no encuentra nada.
        self.manual = ttk.Frame(root, padding=(8, 0))
        ttk.Label(self.manual, text="No se encontró. IP que muestra el iPhone:").pack(side="left")
        self.ip = ttk.Entry(self.manual, width=16)
        self.ip.insert(0, saved.get("ip", ""))
        self.ip.pack(side="left", padx=4)

        self.status = ttk.Label(root, text="Desconectado", padding=(8, 4))
        self.status.pack(anchor="w")
        body = ttk.Frame(root, padding=8)
        body.pack(fill="both", expand=True)

        left = ttk.Frame(body)
        left.pack(side="left", fill="both", padx=(0, 8))
        ttk.Checkbutton(left, text="Mostrar vista previa", variable=self.preview,
                        command=self.toggle_preview).pack(anchor="w")
        self.view = ttk.Label(left, anchor="center")
        self.view.pack()

        columns = [ttk.Frame(body), ttk.Frame(body)]
        for column in columns:
            column.pack(side="left", fill="y", padx=4)

        video = self.section(columns[0], "Video")
        ttk.Label(video, text="Cámara").pack(anchor="w")
        self.cam = ttk.Combobox(video, state="readonly", width=28)
        self.cam.pack(fill="x")
        self.cam.bind("<<ComboboxSelected>>",
                      lambda e: self.send(cmd="camera", value=self.cameras[self.cam.get()]))
        ttk.Label(video, text="Resolución").pack(anchor="w")
        self.fmt = ttk.Combobox(video, state="readonly", values=list(FORMATS))
        self.fmt.set("720p 30")
        self.fmt.pack(fill="x")
        self.fmt.bind("<<ComboboxSelected>>", self.set_format)
        self.zoom = self.slider(video, "Zoom", 1, 10, 1, lambda v: self.send(cmd="zoom", value=v), 0.1)
        self.slider(video, "Calidad", 0.2, 0.95, 0.6, lambda v: self.send(cmd="quality", value=v), 0.05)
        ttk.Checkbutton(video, text="Linterna", variable=self.torch,
                        command=lambda: self.send(cmd="torch", value=int(self.torch.get()))).pack(anchor="w")
        ttk.Checkbutton(video, text="Espejar", variable=self.mirror).pack(anchor="w")
        ttk.Label(video, text="Rotar").pack(anchor="w")
        ttk.Combobox(video, state="readonly", textvariable=self.rotation,
                     values=["0", "90", "180", "270"]).pack(fill="x")

        exposure = self.section(columns[1], "Exposición")
        ttk.Checkbutton(exposure, text="Automática", variable=self.auto_exposure,
                        command=self.apply_auto).pack(anchor="w")
        self.iso = self.slider(exposure, "ISO", 25, 2000, 100, self.set_exposure)
        self.shutter = self.slider(exposure, "Obturación 1/x", 30, 2000, 60, self.set_exposure)
        self.ev = self.slider(exposure, "Compensación EV", -4, 4, 0,
                              lambda v: self.send(cmd="ev", value=v), 0.1)
        wb = self.section(columns[1], "Balance de blancos")
        ttk.Checkbutton(wb, text="Automático", variable=self.auto_wb,
                        command=self.apply_auto).pack(anchor="w")
        self.wb = self.slider(wb, "Temperatura (K)", 2500, 8000, 5000,
                              lambda v: self.send(cmd="wb", value=v), 100)
        focus = self.section(columns[1], "Foco")
        ttk.Checkbutton(focus, text="Automático", variable=self.auto_focus,
                        command=self.apply_auto).pack(anchor="w")
        self.focus = self.slider(focus, "Distancia", 0, 1, 0.5,
                                 lambda v: self.send(cmd="focus", value=v), 0.01)
        self.apply_auto()
        self.search()
        self.tick()

    def section(self, parent, title):
        frame = ttk.LabelFrame(parent, text=title, padding=6)
        frame.pack(fill="x", pady=(0, 6))
        return frame

    def apply_auto(self):
        """Habilita los controles manuales y envía el modo de cada sección."""
        ae, awb, af = self.auto_exposure.get(), self.auto_wb.get(), self.auto_focus.get()
        for widget, enabled in ((self.iso, not ae), (self.shutter, not ae), (self.ev, ae),
                                (self.wb, not awb), (self.focus, not af)):
            widget.config(state="normal" if enabled else "disabled",
                          fg="black" if enabled else "gray")
        if ae:
            self.send(cmd="autoExposure")
            self.send(cmd="ev", value=self.ev.get())
        else:
            self.set_exposure()
        self.send(**({"cmd": "autoWB"} if awb else {"cmd": "wb", "value": self.wb.get()}))
        self.send(**({"cmd": "autoFocus"} if af else {"cmd": "focus", "value": self.focus.get()}))

    def toggle_preview(self):
        if self.preview.get():
            self.view.pack()
        else:
            self.view.pack_forget()

    def search(self):
        self.search_button.config(state="disabled")
        self.status["text"] = "Buscando el iPhone en la red..."
        threading.Thread(target=lambda: self.events.put(("found", discover())), daemon=True).start()

    def show_found(self, found):
        self.search_button.config(state="normal")
        self.found = {f"{name} ({ip})": ip for ip, name in found.items()}
        self.phones["values"] = list(self.found)
        self.phones.set(next(iter(self.found), ""))
        if found:
            self.manual.pack_forget()
            self.status["text"] = "iPhone encontrado. Poné la contraseña y tocá Conectar."
        else:
            self.manual.pack(anchor="w", before=self.status)
            self.status["text"] = "Sin resultados: abrí Freecam en el iPhone o escribí la IP."

    def load(self):
        try:
            with open(CONFIG, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save(self, ip):
        data = {"user": self.user.get(), "ip": ip}
        if self.remember.get():
            data["password"] = self.password.get()
        try:
            with open(CONFIG, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except OSError:
            pass

    def slider(self, parent, label, lo, hi, start, action, step=1):
        s = tk.Scale(parent, label=label, from_=lo, to=hi, resolution=step, orient="horizontal", length=220)
        s.set(start)
        s.pack(fill="x")
        # Se envía al soltar, así no se cambian valores solos al abrir el programa.
        s.bind("<ButtonRelease-1>", lambda e: str(s["state"]) != "disabled" and action(s.get()))
        return s

    def set_exposure(self, _=None):
        self.send(cmd="exposure", iso=self.iso.get(), shutter=self.shutter.get())

    def set_format(self, _=None):
        w, h, fps = FORMATS[self.fmt.get()]
        self.send(cmd="format", width=w, height=h, fps=fps)

    def send(self, **msg):
        if self.sock:
            try:
                self.sock.sendall((json.dumps(msg) + "\n").encode())
            except OSError as e:
                self.status["text"] = f"Error: {e}"

    def connect(self):
        if self.sock:
            self.sock.close()
            self.sock = None
        ip = self.found.get(self.phones.get()) or self.ip.get().strip()
        user, password = self.user.get().strip(), self.password.get()
        if not ip or not user or not password:
            self.status["text"] = "Falta elegir el iPhone, el usuario o la contraseña."
            return
        self.status["text"] = "Conectando..."
        self.root.update_idletasks()
        s = None
        try:
            s = socket.create_connection((ip, PORT), timeout=5)
            s.settimeout(10)
            kind, data = read_packet(s)
            if kind != b"H":
                raise ValueError("respuesta inesperada")
            s.sendall((json.dumps(auth_message(user, password, json.loads(data)["nonce"])) + "\n").encode())
        except (OSError, ValueError, KeyError) as e:
            if s:
                s.close()
            self.status["text"] = f"No se pudo conectar: {e}"
            self.manual.pack(anchor="w", before=self.status)
            return
        self.sock = s
        self.address = ip
        threading.Thread(target=self.receive, args=(s,), daemon=True).start()

    def receive(self, s):
        try:
            while True:
                kind, data = read_packet(s)
                if kind == b"I":
                    self.events.put((s, json.loads(data)))
                elif kind == b"E":
                    raise ValueError(data.decode())
                elif kind == b"J":
                    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if img is None:
                        continue
                    if self.frames.full():
                        try:
                            self.frames.get_nowait()
                        except queue.Empty:
                            pass
                    self.frames.put(img)
        except (OSError, ValueError) as e:
            self.events.put((s, {"error": str(e)}))

    def apply_info(self, info):
        if "error" in info:
            self.status["text"] = f"Desconectado: {info['error']}"
            return
        self.cameras = {c["name"]: c["id"] for c in info["cameras"]}
        self.cam["values"] = list(self.cameras)
        self.cam.set(next((n for n, i in self.cameras.items() if i == info["current"]), ""))
        self.iso.config(from_=int(info["minISO"]), to=int(info["maxISO"]))
        self.zoom.config(to=info["maxZoom"])
        if self.status["text"] != "Conectado":
            self.status["text"] = "Conectado"
            self.save(self.address)
            self.apply_auto()

    def output(self, img):
        turns = {"90": cv2.ROTATE_90_CLOCKWISE, "180": cv2.ROTATE_180,
                 "270": cv2.ROTATE_90_COUNTERCLOCKWISE}
        if self.rotation.get() in turns:
            img = cv2.rotate(img, turns[self.rotation.get()])
        if self.mirror.get():
            img = cv2.flip(img, 1)
        h, w = img.shape[:2]
        if pyvirtualcam:
            try:
                if not self.vcam or (self.vcam.width, self.vcam.height) != (w, h):
                    if self.vcam:
                        self.vcam.close()
                        self.vcam = None
                    self.vcam = pyvirtualcam.Camera(w, h, 60, fmt=pyvirtualcam.PixelFormat.BGR)
                self.vcam.send(img)
            except Exception as e:  # el driver virtual puede no estar instalado
                self.status["text"] = f"Sin cámara virtual: {e}"
        if not self.preview.get():
            return
        scale = min(480 / w, 480 / h)
        small = cv2.resize(img, (int(w * scale), int(h * scale)))
        photo = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)))
        self.view.configure(image=photo)
        self.view.image = photo

    def tick(self):
        while not self.events.empty():
            s, info = self.events.get()
            if s == "found":
                self.show_found(info)
            elif s is self.sock:
                self.apply_info(info)
        try:
            self.output(self.frames.get_nowait())
        except queue.Empty:
            pass
        self.root.after(10, self.tick)


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
