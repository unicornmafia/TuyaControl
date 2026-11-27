import colorsys
import json
import os
import threading
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk
import tinytuya

# --- 1. Load Device Info from TinyTuya's devices.json ---
DEVICE_FILE = "devices.json"


def load_device():
  if not os.path.exists(DEVICE_FILE):
    raise FileNotFoundError(
        f"Could not find {DEVICE_FILE} in this folder. "
        "Run 'python -m tinytuya wizard' here first."
    )
  with open(DEVICE_FILE, "r") as f:
    devices = json.load(f)
  if not devices:
    raise ValueError("devices.json is empty.")

  dev = devices[0]  # Uses the first device found
  bulb = tinytuya.BulbDevice(
      dev_id=dev["id"],
      address=dev.get("ip", "Auto"),
      local_key=dev["key"],
      version=float(dev.get("version", 3.3)),
  )
  bulb.set_socketPersistent(True)
  return bulb, dev.get("name", "Jutai RGB2")


# --- 2. Main GUI Application ---
class LightControllerApp:

  def __init__(self, root, bulb, device_name):
    self.root = root
    self.bulb = bulb
    self.root.title(f"Light Controller - {device_name}")
    self.root.geometry("430x560")
    self.root.resizable(False, False)

    # Track current RGB & HSV values
    self.r_var = tk.IntVar(value=255)
    self.g_var = tk.IntVar(value=0)
    self.b_var = tk.IntVar(value=0)
    self.bright_var = tk.IntVar(value=100)
    self.speed_var = tk.IntVar(value=50)
    self._debounce_job = None

    self.build_ui()

  def build_ui(self):
    pad = {"padx": 12, "pady": 6}

    # --- Power Section ---
    power_frame = ttk.LabelFrame(self.root, text="Power & Status")
    power_frame.pack(fill="x", **pad)

    ttk.Button(
        power_frame,
        text="Turn ON",
        command=lambda: self.send_cmd(self.bulb.turn_on),
    ).pack(side="left", expand=True, fill="x", padx=6, pady=6)
    ttk.Button(
        power_frame,
        text="Turn OFF",
        command=lambda: self.send_cmd(self.bulb.turn_off),
    ).pack(side="left", expand=True, fill="x", padx=6, pady=6)
    ttk.Button(
        power_frame, text="Inspect Raw DPs", command=self.show_raw_status
    ).pack(side="left", expand=True, fill="x", padx=6, pady=6)

    # --- Color Wheel & Sliders ---
    color_frame = ttk.LabelFrame(self.root, text="Static Color Control")
    color_frame.pack(fill="x", **pad)

    # Preview box & Color Wheel button
    top_color_row = ttk.Frame(color_frame)
    top_color_row.pack(fill="x", padx=8, pady=6)

    self.color_preview = tk.Canvas(
        top_color_row,
        width=60,
        height=30,
        bg="#ff0000",
        relief="sunken",
        bd=2,
    )
    self.color_preview.pack(side="left", padx=(0, 10))

    ttk.Button(
        top_color_row, text="Open Color Wheel...", command=self.open_color_wheel
    ).pack(side="left", fill="x", expand=True)

    # RGB Sliders
    self.create_slider(color_frame, "Red", self.r_var, 0, 255)
    self.create_slider(color_frame, "Green", self.g_var, 0, 255)
    self.create_slider(color_frame, "Blue", self.b_var, 0, 255)
    self.create_slider(color_frame, "Brightness %", self.bright_var, 1, 100)

    # --- Built-in Animations / Scenes ---
    scene_frame = ttk.LabelFrame(self.root, text="Built-in Animations & Modes")
    scene_frame.pack(fill="both", expand=True, **pad)

    # Standard Tuya scene presets + numbered raw scenes (01-19 for Jutai RGB2)
    presets = [
        ("White Mode", "white"),
        ("Scene 1 (Night)", "scene_1"),
        ("Scene 2 (Read)", "scene_2"),
        ("Scene 3 (Working)", "scene_3"),
        ("Scene 4 (Leisure)", "scene_4"),
        ("Scene 5 (Soft)", "scene_5"),
        ("Scene 6 (Colorful)", "scene_6"),
        ("Scene 7 (Dazzling)", "scene_7"),
        ("Scene 8 (Gorgeous)", "scene_8"),
    ]

    btn_grid = ttk.Frame(scene_frame)
    btn_grid.pack(fill="x", padx=6, pady=4)

    for idx, (label, mode_code) in enumerate(presets):
      row, col = divmod(idx, 3)
      btn = ttk.Button(
          btn_grid,
          text=label,
          command=lambda m=mode_code: self.activate_scene(m),
      )
      btn.grid(row=row, column=col, sticky="ew", padx=3, pady=3)
    for c in range(3):
      btn_grid.columnconfigure(c, weight=1)

    # Extra Jutai Hardware Modes (1 to 19 via raw DP 25/scene hex)
    extra_row = ttk.Frame(scene_frame)
    extra_row.pack(fill="x", padx=8, pady=8)

    ttk.Label(extra_row, text="Hardware Mode # (1-19):").pack(side="left")
    self.mode_num_var = tk.IntVar(value=1)
    ttk.Spinbox(
        extra_row, from_=1, to=19, textvariable=self.mode_num_var, width=5
    ).pack(side="left", padx=6)
    ttk.Button(
        extra_row, text="Send Mode", command=self.send_custom_jutai_mode
    ).pack(side="left", fill="x", expand=True)

    # Status Bar
    self.status_var = tk.StringVar(value="Ready (Connected locally)")
    ttk.Label(
        self.root, textvariable=self.status_var, relief="sunken", anchor="w"
    ).pack(fill="x", side="bottom")

  def create_slider(self, parent, label, var, min_v, max_v):
    row = ttk.Frame(parent)
    row.pack(fill="x", padx=8, pady=2)
    ttk.Label(row, text=label, width=12).pack(side="left")
    scale = ttk.Scale(
        row,
        from_=min_v,
        to=max_v,
        variable=var,
        orient="horizontal",
        command=lambda _: self.on_slider_move(),
    )
    scale.pack(side="left", fill="x", expand=True, padx=4)
    val_lbl = ttk.Label(row, textvariable=var, width=4)
    val_lbl.pack(side="right")

  def on_slider_move(self):
    # Update color preview immediately
    r, g, b = self.r_var.get(), self.g_var.get(), self.b_var.get()
    self.color_preview.config(bg=f"#{r:02x}{g:02x}{b:02x}")

    # Debounce network commands so dragging sliders doesn't flood the light
    if self._debounce_job:
      self.root.after_cancel(self._debounce_job)
    self._debounce_job = self.root.after(150, self.apply_slider_color)

  def apply_slider_color(self):
    r, g, b = self.r_var.get(), self.g_var.get(), self.b_var.get()
    # Scale RGB by brightness slider
    scale = self.bright_var.get() / 100.0
    sr, sg, sb = int(r * scale), int(g * scale), int(b * scale)
    self.send_cmd(lambda: self.bulb.set_colour(sr, sg, sb))

  def open_color_wheel(self):
    current_hex = self.color_preview.cget("bg")
    color_code = colorchooser.askcolor(
        color=current_hex, title="Choose Light Color"
    )
    if color_code and color_code[0]:
      r, g, b = [int(c) for c in color_code[0]]
      self.r_var.set(r)
      self.g_var.set(g)
      self.b_var.set(b)
      self.on_slider_move()

  def activate_scene(self, mode_code):
    if mode_code == "white":
      self.send_cmd(lambda: self.bulb.set_mode("white"))
    else:
      # Standard Tuya scene numbers 1-8
      scene_idx = int(mode_code.split("_")[1])
      self.send_cmd(lambda: self.bulb.set_scene(scene_idx))

  def send_custom_jutai_mode(self):
    # Jutai RGB2 controllers often store built-in animations in DP 25 as hex strings
    # starting with the 2-digit scene number (01 through 19) + speed/color payload
    num = self.mode_num_var.get()
    scene_hex = f"{num:02x}0e0d00002e03e802cc00000000"

    def _send():
      self.bulb.set_value(21, "scene")  # Switch DP 21 (Work Mode) to 'scene'
      self.bulb.set_value(25, scene_hex)  # Send scene ID to DP 25

    self.send_cmd(_send)

  def show_raw_status(self):
    def _fetch():
      try:
        status = self.bulb.status()
        self.root.after(
            0,
            lambda: messagebox.showinfo(
                "Device Data Points (DPs)", json.dumps(status, indent=2)
            ),
        )
      except Exception as e:
        self.root.after(0, lambda: messagebox.showerror("Error", str(e)))

    threading.Thread(target=_fetch, daemon=True).start()

  def send_cmd(self, func):
    def _worker():
      try:
        self.root.after(0, lambda: self.status_var.set("Sending command..."))
        func()
        self.root.after(0, lambda: self.status_var.set("Command sent!"))
      except Exception as e:
        self.root.after(0, lambda: self.status_var.set(f"Error: {e}"))

    threading.Thread(target=_worker, daemon=True).start()


if __name__ == "__main__":
  try:
    bulb_device, name = load_device()
    root = tk.Tk()
    app = LightControllerApp(root, bulb_device, name)
    root.mainloop()
  except Exception as err:
    print(f"Startup Error: {err}")


