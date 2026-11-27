# TuyaControl

A small local web panel for Tuya **Jutai "RGB2"** RGBIC string-light controllers
(sold as BrizLabs Smart RGB String Lights, controller model `JT-EL/FC300V0300-H10`,
firmware `oem-bk7231n-light3-string-jt-1.0.8`). It talks to the lights directly
over the LAN with [tinytuya](https://github.com/jasonacox/tinytuya). No cloud is needed
while it runs.

Features:

- Power on/off
- Solid color with a color wheel or RGB sliders, plus brightness
- All 11 built-in animations, each with its own options (speed, a color list of up to 8 colors)
- Named presets per mode, saved to `data/presets.json`
- Raw data point inspector

## Setup

1. Get your device's ID and local key with the tinytuya wizard:

   ```sh
   pip install tinytuya
   python -m tinytuya wizard
   ```

   This writes `devices.json`. The panel controls the **first** device in that file.
   See `devices.example.json` for the fields it uses.
   `devices.json` contains secrets, and `.gitignore` keeps it out of git.

2. Run it as a Docker service (restarts automatically):

   ```sh
   docker compose up -d --build
   ```

   Then open `http://<host>:8765` from any device on your LAN (e.g. your phone).
   The panel has **no login**, so anyone on the network can control the lights. On an
   untrusted network, change the port mapping in `docker-compose.yml` to
   `"127.0.0.1:8765:8765"` to make it localhost-only.

   Or run it directly:

   ```sh
   python lights_web.py
   ```

   Environment variables: `LISTEN_HOST` (default `127.0.0.1`), `LISTEN_PORT` (`8765`),
   `DEVICES_FILE`, `PRESET_FILE`, and `OPEN_BROWSER` (`1`/`0`).

Tuya devices usually accept only **one** local connection at a time. Run just one copy
of the panel, and expect `Err 901 / connection refused` if something else holds the connection.

## Protocol notes

These were reverse-engineered from the device. The work-mode list matches the firmware schema
published by [tuya-cloudcutter](https://github.com/tuya-cloudcutter/tuya-cloudcutter.github.io/blob/main/devices/quanquer-czjutai-string-lights.json).

| DP | Meaning |
|----|---------|
| 20 | power (bool) |
| 21 | work mode: `colour`, `scene`, `music`, plus the 11 animations below. Unknown values make the device jump to some other mode |
| 24 | solid color, `hhhhssssvvvv` hex (H 0–360, S/V 0–1000) |
| 102–112 | settings for each animation. Writing one also switches to that animation |

| DP | Mode | Header layout (4 bytes), then up to 8 RGB colors |
|----|------|------------------------------------------|
| 102 | `Slowflash` | `?? ?? speed count` |
| 103 | `Jump` | `?? ?? speed count` |
| 104 | `FLASH` | `?? ?? speed count` |
| 105 | `STROBE` | `?? ?? speed count` |
| 106 | `ASYNFADE` | `?? ?? speed ??`, no colors |
| 107 | `ASYNJUMP` | `?? ?? speed ??`, no colors |
| 108 | `Auto` | `?? speed ?? ??`, no colors |
| 109 | `INWAVES` | `?? speed count ??` |
| 110 | `doubleStrobe` | `?? speed count ??` |
| 111 | `TWINKLE` | `?? speed count ??` |
| 112 | `SETAT` | `?? speed count ??` |

The device stores at most 29 bytes per DP, so a DP holds up to 8 colors. `??` bytes are not yet
identified. The panel keeps them as they are and shows them under "Advanced". Whether a higher
speed value means faster is unverified. The controller is RGB only, with no white channel.

`light_control.py` is an older Tkinter desktop version. Its scene buttons use the generic Tuya
scene format, which this controller does not support.
