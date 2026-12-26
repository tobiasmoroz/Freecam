"""Freecam para Windows: recibe el video del iPhone y lo expone como cámara virtual."""
import json
import queue
import socket
import struct
import threading
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

try:
    import pyvirtualcam
except ImportError:
    pyvirtualcam = None

PORT = 5600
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

        top = ttk.Frame(root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="IP del iPhone").pack(side="left")
        self.ip = ttk.Entry(top, width=16)
        self.ip.pack(side="left", padx=4)
        ttk.Label(top, text="PIN").pack(side="left")
        self.pin = ttk.Entry(top, width=8)
        self.pin.pack(side="left", padx=4)
        ttk.Button(top, text="Conectar", command=self.connect).pack(side="left")

        self.status = ttk.Label(root, text="Desconectado", padding=(8, 0))
        self.status.pack(anchor="w")
        body = ttk.Frame(root, padding=8)
        body.pack(fill="both", expand=True)
        self.view = ttk.Label(body)
        self.view.pack(side="left", padx=(0, 8))
        side = ttk.Frame(body)
        side.pack(side="right", fill="y")

        ttk.Label(side, text="Cámara").pack(anchor="w")
        self.cam = ttk.Combobox(side, state="readonly", width=28)
        self.cam.pack(fill="x")
        self.cam.bind("<<ComboboxSelected>>",
                      lambda e: self.send(cmd="camera", value=self.cameras[self.cam.get()]))
        ttk.Label(side, text="Resolución").pack(anchor="w")
        self.fmt = ttk.Combobox(side, state="readonly", values=list(FORMATS))
        self.fmt.set("720p 30")
        self.fmt.pack(fill="x")
        self.fmt.bind("<<ComboboxSelected>>", self.set_format)

        self.iso = self.slider(side, "ISO", 25, 2000, 100, self.set_exposure)
        self.shutter = self.slider(side, "Obturación 1/x", 30, 2000, 60, self.set_exposure)
        ttk.Button(side, text="Exposición automática",
                   command=lambda: self.send(cmd="autoExposure")).pack(fill="x")
        self.slider(side, "Compensación EV", -4, 4, 0, lambda v: self.send(cmd="ev", value=v), 0.1)
        self.slider(side, "Balance de blancos (K)", 2500, 8000, 5000,
                    lambda v: self.send(cmd="wb", value=v), 100)
        ttk.Button(side, text="Blancos automático",
                   command=lambda: self.send(cmd="autoWB")).pack(fill="x")
        self.slider(side, "Foco", 0, 1, 0.5, lambda v: self.send(cmd="focus", value=v), 0.01)
        ttk.Button(side, text="Foco automático",
                   command=lambda: self.send(cmd="autoFocus")).pack(fill="x")
        self.zoom = self.slider(side, "Zoom", 1, 10, 1, lambda v: self.send(cmd="zoom", value=v), 0.1)
        self.slider(side, "Calidad", 0.2, 0.95, 0.6, lambda v: self.send(cmd="quality", value=v), 0.05)

        self.torch = tk.BooleanVar()
        ttk.Checkbutton(side, text="Linterna", variable=self.torch,
                        command=lambda: self.send(cmd="torch", value=int(self.torch.get()))).pack(anchor="w")
        ttk.Checkbutton(side, text="Espejar", variable=self.mirror).pack(anchor="w")
        ttk.Label(side, text="Rotar").pack(anchor="w")
        ttk.Combobox(side, state="readonly", textvariable=self.rotation,
                     values=["0", "90", "180", "270"]).pack(fill="x")
        self.tick()

    def slider(self, parent, label, lo, hi, start, action, step=1):
        s = tk.Scale(parent, label=label, from_=lo, to=hi, resolution=step, orient="horizontal", length=220)
        s.set(start)
        s.pack(fill="x")
        # Se envía al soltar, así no se cambian valores solos al abrir el programa.
        s.bind("<ButtonRelease-1>", lambda e: action(s.get()))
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
        self.status["text"] = "Conectando..."
        try:
            s = socket.create_connection((self.ip.get().strip(), PORT), timeout=5)
            s.settimeout(10)
        except OSError as e:
            self.sock = None
            self.status["text"] = f"No se pudo conectar: {e}"
            return
        self.sock = s
        self.send(pin=self.pin.get().strip())
        threading.Thread(target=self.receive, args=(s,), daemon=True).start()

    def receive(self, s):
        try:
            while True:
                kind, data = read_packet(s)
                if kind == b"I":
                    self.events.put((s, json.loads(data)))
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
        self.status["text"] = "Conectado"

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
        scale = min(640 / w, 640 / h)
        small = cv2.resize(img, (int(w * scale), int(h * scale)))
        photo = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)))
        self.view.configure(image=photo)
        self.view.image = photo

    def tick(self):
        while not self.events.empty():
            s, info = self.events.get()
            if s is self.sock:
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
