from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import colorsys
import html
import json
import os
import threading
import webbrowser
import tinytuya

HERE = os.path.dirname(os.path.abspath(__file__))
# Overridable so the Docker container can keep these on mounted volumes.
DEVICES_FILE = os.environ.get("DEVICES_FILE", os.path.join(HERE, "devices.json"))
PRESET_FILE = os.environ.get("PRESET_FILE", os.path.join(HERE, "data", "presets.json"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8765"))
OPEN_BROWSER = os.environ.get("OPEN_BROWSER", "1") == "1"

# --- 1. Load Device from devices.json ---
with open(DEVICES_FILE, "r") as f:
  devices = json.load(f)

dev = devices[0]  # Uses the first device found
DEVICE_NAME = dev.get("name", "Tuya light")
bulb = tinytuya.BulbDevice(
    dev_id=dev["id"],
    address=dev.get("ip", "Auto"),
    local_key=dev["key"],
    version=float(dev.get("version", 3.3)),
    # Fail fast when the lights are offline. tinytuya's defaults
    # (5 tries x 5s timeout + 5s delay) blocked each request for ~50s+.
    connection_timeout=3,
    connection_retry_limit=2,
    connection_retry_delay=1,
)
bulb.set_socketPersistent(True)

# The server is multi-threaded, but the device connection is not thread-safe
# and the controller only accepts one connection: serialize device access.
DEVICE_LOCK = threading.Lock()

# tinytuya reports failures as returned dicts rather than exceptions.
NETWORK_ERRORS = {"901", "902", "905", "914"}  # unreachable / timeout / bad key


class DeviceOffline(Exception):
  pass


def device(fn, *args):
  """Call a tinytuya method under the lock, raising DeviceOffline on network errors."""
  with DEVICE_LOCK:
    result = fn(*args)
  if isinstance(result, dict) and str(result.get("Err")) in NETWORK_ERRORS:
    raise DeviceOffline(result.get("Error") or "device unreachable")
  return result

# --- 2. Mode / option schema (reverse engineered from the device) ---
# Each animation keeps its settings in its own DP as a hex string:
#   4 header bytes + up to 8 RGB colors (the device truncates at 29 bytes).
# Writing an animation's DP also switches the lights into that animation.
# Header byte meanings were inferred from default values; bytes we could not
# identify are kept as-is and exposed under "Advanced".
LAYOUTS = {
    "A": {"speed": 2, "count": 3, "colors": True},   # ff ff SPEED COUNT
    "B": {"speed": 1, "count": 2, "colors": True},   # 00 SPEED COUNT ??
    "C": {"speed": 2, "count": None, "colors": False},  # 00 00 SPEED 00
    "S": {"speed": 1, "count": None, "colors": False},  # speed only
}
MAX_COLORS = 8

# (work_mode code, label, settings DP, layout)
MODES = [
    ("colour", "Solid Color", 24, None),
    ("INWAVES", "In Waves", 109, "B"),
    ("TWINKLE", "Twinkle", 111, "B"),
    ("FLASH", "Flash", 104, "A"),
    ("Slowflash", "Slow Flash", 102, "A"),
    ("STROBE", "Strobe", 105, "A"),
    ("doubleStrobe", "Double Strobe", 110, "B"),
    ("Jump", "Jump", 103, "A"),
    ("ASYNJUMP", "Async Jump", 107, "C"),
    ("ASYNFADE", "Async Fade", 106, "C"),
    ("SETAT", "SETAT", 112, "B"),
    ("Auto", "Auto", 108, "S"),
]
MODE_BY_CODE = {m[0]: m for m in MODES}


def decode_anim(layout_key, hexval):
  lay = LAYOUTS[layout_key]
  raw = bytearray.fromhex(hexval or "")
  header = (raw[:4] + bytes(4))[:4]
  opts = {"speed": header[lay["speed"]], "colors": [], "extra": {}}
  for i in range(4):
    if i not in (lay["speed"], lay["count"]):
      opts["extra"][str(i)] = header[i]
  if lay["colors"]:
    body = raw[4:]
    n = min(header[lay["count"]], len(body) // 3, MAX_COLORS)
    opts["colors"] = [body[i * 3:i * 3 + 3].hex() for i in range(n)]
    # Bytes past the counted colors (e.g. Double Strobe has one extra);
    # preserved as long as the color list is unchanged.
    opts["tail"] = body[n * 3:].hex()
    opts["tailFor"] = opts["colors"][:]
  else:
    opts["tail"] = raw[4:].hex()
  return opts


def encode_anim(layout_key, opts):
  lay = LAYOUTS[layout_key]
  header = bytearray(4)
  for i, v in (opts.get("extra") or {}).items():
    header[int(i)] = max(0, min(255, int(v)))
  header[lay["speed"]] = max(0, min(255, int(opts["speed"])))
  if lay["colors"]:
    colors = [c.lstrip("#").lower() for c in opts.get("colors", [])][:MAX_COLORS]
    header[lay["count"]] = len(colors)
    tail = (opts.get("tail") or "") if colors == opts.get("tailFor") else ""
    return header.hex() + "".join(colors) + tail
  return header.hex() + (opts.get("tail") or "")


def decode_solid(hexval):
  try:
    h, s, v = (int(hexval[i:i + 4], 16) for i in (0, 4, 8))
  except (TypeError, ValueError):
    h, s, v = 0, 1000, 1000
  r, g, b = colorsys.hsv_to_rgb(h / 360.0, s / 1000.0, 1.0)
  return {
      "color": "%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255)),
      "bright": max(1, round(v / 10)),
  }


def encode_solid(opts):
  c = opts["color"].lstrip("#")
  r, g, b = (int(c[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
  h, s, _ = colorsys.rgb_to_hsv(r, g, b)
  v = max(10, min(1000, int(opts["bright"]) * 10))
  return "%04x%04x%04x" % (round(h * 360) % 360, round(s * 1000), v)


def decode(code, hexval):
  _, _, _, layout = MODE_BY_CODE[code]
  return decode_solid(hexval) if layout is None else decode_anim(layout, hexval)


def encode(code, opts):
  _, _, _, layout = MODE_BY_CODE[code]
  return encode_solid(opts) if layout is None else encode_anim(layout, opts)


def apply(code, hexval):
  """Write a mode's settings; this also activates the mode."""
  dp = MODE_BY_CODE[code][2]
  if code == "colour":
    device(bulb.set_multiple_values, {"21": "colour", "24": hexval})
  else:
    device(bulb.set_value, dp, hexval)


# Factory settings read from the device. Used (with any later successful
# read) so the panel can still show and edit options while it's offline.
FACTORY_DPS = {
    "24": "000003e803e8",
    "102": "ffff3207ff000000ff00ffff000000ffff00ff00ffffffffff",
    "103": "ffff3207ff000000ff00ffff000000ffff00ff00ffffffffff",
    "104": "ffff3207ff000000ff00ffff000000ffff00ff00ffffffffff",
    "105": "ffff3207ff000000ff00ffff000000ffff00ff00ffffffffff",
    "106": "00000100" + "00" * 18,
    "107": "00003200" + "00" * 18,
    "108": "00320000",
    "109": "00010300ff000000ffffffff00",
    "110": "00320601ff0000ffff0000ff0000ffff0000ffff00ffffffff",
    "111": "00320700ff0000ffff0000ff0000ffff0000ffff00ffffffff",
    "112": "00000600ff000000ff000000ffffff0000ffffff00ff",
}
last_dps = dict(FACTORY_DPS)  # updated by every successful read


def read_status():
  # After a write the device may answer with a stale reply or a partial
  # update holding only the changed DPs; retry until we get the full set.
  # Network errors raise DeviceOffline immediately (no retry).
  for _ in range(3):
    result = device(bulb.status)
    if "21" in result.get("dps", {}):
      last_dps.update(result["dps"])
      break
  return result


def all_opts(dps):
  opts = {}
  for c, _, dp, _ in MODES:
    o = decode(c, dps.get(str(dp)))
    if c != "colour":
      o["raw"] = dps.get(str(dp), "")
    opts[c] = o
  return opts


def load_presets():
  try:
    with open(PRESET_FILE) as f:
      return json.load(f)
  except (FileNotFoundError, json.JSONDecodeError):
    return {}


def save_presets(p):
  os.makedirs(os.path.dirname(PRESET_FILE), exist_ok=True)
  tmp = PRESET_FILE + ".tmp"
  with open(tmp, "w") as f:
    json.dump(p, f, indent=2)
  os.replace(tmp, PRESET_FILE)  # atomic, so a crash can't corrupt presets


# --- 3. HTML/JS User Interface ---
HTML_PAGE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TuyaControl</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #18181b; color: #f4f4f5; max-width: 560px; margin: 30px auto; padding: 20px 16px; }
  /* Single column on every screen: the color panel sits below the options. */
  .layout { display: block; }
  .layout .col { min-width: 0; }
  h2 { margin-top: 0; font-size: 1.3rem; }
  h3 { margin: 0 0 12px; font-size: 1rem; }
  .card { background: #27272a; padding: 15px; border-radius: 10px; margin-bottom: 16px; }
  .row { display: flex; gap: 10px; align-items: center; margin-bottom: 10px; }
  .row > label { width: 70px; color: #a1a1aa; font-size: 13px; }
  button { background: #3f3f46; color: white; border: none; padding: 10px 14px; border-radius: 8px; cursor: pointer; font-weight: 600; }
  button:hover { background: #52525b; }
  button:disabled { opacity: .4; cursor: default; }
  button.on { background: #16a34a; flex: 1; }
  button.off { background: #dc2626; flex: 1; }
  button.active { outline: 2px solid #facc15; background: #52525b; }
  button.small { padding: 6px 10px; font-size: 12px; }
  input[type="range"] { flex: 1; }
  input[type="text"], select { flex: 1; padding: 8px; border-radius: 6px; border: none; background: #3f3f46; color: #f4f4f5; min-width: 0; }
  input[type="number"] { width: 70px; padding: 6px; border-radius: 6px; border: none; background: #3f3f46; color: #f4f4f5; }
  .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .swatches { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .swatch { position: relative; }
  .swatch .chip { width: 40px; height: 40px; border-radius: 8px; cursor: pointer; border: 2px solid #3f3f46; box-sizing: border-box; }
  .swatch .chip.sel { border: 3px solid #facc15; }
  .swatch .x { position: absolute; top: -6px; right: -6px; width: 18px; height: 18px; padding: 0; border-radius: 50%; font-size: 11px; line-height: 18px; background: #52525b; }
  .tabs { display: flex; gap: 6px; align-items: center; margin-bottom: 12px; }
  .tabs button { padding: 6px 12px; font-size: 12px; }
  .tabs button.cur { background: #facc15; color: #18181b; }
  #cePreview { width: 32px; height: 32px; border-radius: 6px; margin-left: auto; border: 1px solid #52525b; }
  #ceHex { width: 76px; flex: none; font-family: ui-monospace, monospace; }
  #ceCanvas { display: block; margin: 0 auto 10px; width: 220px; height: 220px; touch-action: none; cursor: crosshair; }
  details { margin-top: 8px; font-size: 13px; color: #a1a1aa; }
  details .row { margin-top: 8px; }
  .hint { font-size: 12px; color: #a1a1aa; }
  pre { background: #09090b; padding: 10px; border-radius: 6px; font-size: 12px; overflow-x: auto; max-height: 160px; }
  #status { font-size: 12px; color: #a1a1aa; text-align: right; }
  .hidden { display: none; }
</style>
</head>
<body>
  <h2>💡 TuyaControl <span class="hint" style="font-weight:400">— __DEVICE_NAME__</span></h2>

  <div class="card hidden" id="offline" style="background:#7f1d1d;">
    <div class="row" style="margin-bottom:0;">
      <span style="flex:1;"><strong>Lights offline</strong><br><span class="hint" style="color:#fecaca;" id="offlineMsg">Can't reach the controller. Check that it's powered on and on Wi-Fi.</span></span>
      <button class="small" onclick="init()">Retry</button>
    </div>
  </div>

  <div class="card">
    <div class="row">
      <button class="on" onclick="send({action:'on'})">Turn ON</button>
      <button class="off" onclick="send({action:'off'})">Turn OFF</button>
      <button onclick="inspectDPs()">Inspect DPs</button>
    </div>
  </div>

  <div class="layout">
  <div class="col">
  <div class="card">
    <div class="row"><strong>Modes</strong></div>
    <div class="grid" id="modeList"></div>
  </div>

  <div class="card hidden" id="panel">
    <h3 id="panelTitle"></h3>

    <div id="solidOpts" class="hidden">
      <div class="row"><label>Brightness</label><input type="range" id="solidBright" min="1" max="100" oninput="solidChanged()"><span id="solidBrightV"></span></div>
    </div>

    <div id="animOpts" class="hidden">
      <div class="row"><label>Speed</label><input type="range" id="speed" min="0" max="100" oninput="animChanged()"><span id="speedV"></span></div>
      <div id="colorSection">
        <div class="row"><label>Colors</label><span class="hint" id="colorHint"></span></div>
        <div class="swatches" id="swatches"></div>
      </div>
      <details>
        <summary>Advanced (unidentified bytes)</summary>
        <div id="extras"></div>
        <div class="hint">Raw: <code id="rawHex"></code></div>
      </details>
    </div>

    <div style="border-top:1px solid #3f3f46; margin-top:14px; padding-top:12px;">
      <div class="row"><label>Presets</label>
        <select id="presetSel"></select>
        <button class="small" onclick="loadPreset()">Load</button>
        <button class="small" onclick="deletePreset()">Delete</button>
      </div>
      <div class="row"><label></label>
        <input type="text" id="presetName" placeholder="Preset name">
        <button class="small" onclick="savePreset()">Save current</button>
      </div>
    </div>
  </div>
  </div>

  <div class="col">
  <div class="card hidden" id="colorPanel">
    <h3 id="cpTitle">Color</h3>
    <div class="tabs">
      <button id="tabWheel" onclick="ceMode('wheel')">Wheel</button>
      <button id="tabSliders" onclick="ceMode('sliders')">Sliders</button>
      <div id="cePreview"></div>
      <input type="text" id="ceHex" maxlength="7" spellcheck="false" onchange="ceHexInput()">
    </div>
    <div id="ceWheel">
      <canvas id="ceCanvas" width="220" height="220"></canvas>
      <div class="row"><label>Value</label><input type="range" id="ceV" min="0" max="100" oninput="ceVInput()"><span id="ceVv"></span></div>
    </div>
    <div id="ceSliders">
      <div class="row"><label>Red</label><input type="range" id="ceR" min="0" max="255" oninput="ceRgbInput()"><span id="ceRv"></span></div>
      <div class="row"><label>Green</label><input type="range" id="ceG" min="0" max="255" oninput="ceRgbInput()"><span id="ceGv"></span></div>
      <div class="row"><label>Blue</label><input type="range" id="ceB" min="0" max="255" oninput="ceRgbInput()"><span id="ceBv"></span></div>
    </div>
  </div>
  </div>
  </div>

  <pre id="dpBox">Click "Inspect DPs" to view raw device values...</pre>
  <div id="status">Ready</div>

<script>
const MODES = __MODES__;      // [{code, label, layout, maxColors}]
const $ = id => document.getElementById(id);
let state = { mode: null, opts: {} };   // opts[code] = decoded options
let presets = {};
let selected = null;
let timer = null;

function modeInfo(code) { return MODES.find(m => m.code === code); }

async function send(payload) {
  $('status').innerText = 'Sending...';
  try {
    const res = await fetch('/cmd', { method:'POST', body: JSON.stringify(payload) });
    const data = await res.json();
    $('status').innerText = data.status;
    $('offline').classList.toggle('hidden', !data.offline);
    return data;
  } catch (e) {
    $('status').innerText = 'Error: ' + e;
    return {};
  }
}

function renderModes() {
  const list = $('modeList');
  list.innerHTML = '';
  MODES.forEach((m, i) => {
    const btn = document.createElement('button');
    btn.innerText = (i + 1) + '. ' + m.label;
    if (m.code === state.mode) btn.classList.add('active');
    btn.onclick = () => selectMode(m.code, true);
    list.appendChild(btn);
  });
}

async function selectMode(code, activate) {
  selected = code;
  const m = modeInfo(code);
  $('panel').classList.remove('hidden');
  $('panelTitle').innerText = m.label + ' options';
  $('solidOpts').classList.toggle('hidden', code !== 'colour');
  $('animOpts').classList.toggle('hidden', code === 'colour');
  $('colorPanel').classList.add('hidden');   // re-shown if this mode has colors
  ce.onChange = null;
  renderOptions();
  renderPresets();
  if (activate) {
    const r = await send({action:'activate', mode: code, opts: state.opts[code]});
    if (r.status === 'OK') { state.mode = code; renderModes(); }
  }
}

function renderOptions() {
  const code = selected, o = state.opts[code];
  if (!o) return;
  if (code === 'colour') {
    openEditor('Solid color', o.color, hex => { o.color = hex; queueWrite(); });
    $('solidBright').value = o.bright;
    $('solidBrightV').innerText = o.bright + '%';
    return;
  }
  const m = modeInfo(code);
  $('speed').max = Math.max(100, o.speed);
  $('speed').value = o.speed;
  $('speedV').innerText = o.speed;
  $('colorSection').classList.toggle('hidden', !m.colors);
  if (m.colors) renderSwatches(o, m);
  const ex = $('extras');
  ex.innerHTML = '';
  Object.keys(o.extra).forEach(i => {
    const row = document.createElement('div');
    row.className = 'row';
    row.innerHTML = '<label>Byte ' + i + '</label>';
    const inp = document.createElement('input');
    inp.type = 'number'; inp.min = 0; inp.max = 255; inp.value = o.extra[i];
    inp.oninput = () => { o.extra[i] = Math.max(0, Math.min(255, +inp.value || 0)); queueWrite(); };
    row.appendChild(inp);
    ex.appendChild(row);
  });
  $('rawHex').innerText = o.raw || '';
}

let selSwatch = 0;
function renderSwatches(o, m) {
  const box = $('swatches');
  box.innerHTML = '';
  selSwatch = Math.max(0, Math.min(selSwatch, o.colors.length - 1));
  o.colors.forEach((c, idx) => {
    const sw = document.createElement('div');
    sw.className = 'swatch';
    const chip = document.createElement('div');
    chip.className = 'chip' + (idx === selSwatch ? ' sel' : '');
    chip.style.background = '#' + c;
    chip.title = 'Edit color ' + (idx + 1);
    chip.onclick = () => { selSwatch = idx; renderSwatches(o, m); };
    const x = document.createElement('button');
    x.className = 'x'; x.innerText = '×'; x.title = 'Remove color';
    x.disabled = o.colors.length <= 1;
    x.onclick = () => {
      o.colors.splice(idx, 1);
      if (selSwatch >= idx && selSwatch > 0) selSwatch--;
      renderSwatches(o, m); queueWrite();
    };
    sw.append(chip, x);
    box.appendChild(sw);
  });
  if (o.colors.length < m.maxColors) {
    const add = document.createElement('button');
    add.className = 'small'; add.innerText = '+ Add';
    add.onclick = () => { o.colors.push('ffffff'); selSwatch = o.colors.length - 1; renderSwatches(o, m); queueWrite(); };
    box.appendChild(add);
  }
  $('colorHint').innerText = o.colors.length + ' / ' + m.maxColors + ' — click a color to edit it';
  if (o.colors.length) {
    const chips = box.querySelectorAll('.chip');
    openEditor(m.label + ' — color ' + (selSwatch + 1), o.colors[selSwatch], hex => {
      o.colors[selSwatch] = hex;
      if (chips[selSwatch]) chips[selSwatch].style.background = '#' + hex;
      queueWrite();
    });
  }
}

// --- Color editor: Wheel (hue/saturation + value) or RGB Sliders ---
const ce = { h: 0, s: 1, v: 1, hex: 'ff0000', onChange: null };
let ceBase = null;   // cached full-value wheel image

function hsvToRgb(h, s, v) {
  const f = n => { const k = (n + h / 60) % 6; return v - v * s * Math.max(0, Math.min(k, 4 - k, 1)); };
  return [f(5), f(3), f(1)].map(x => Math.round(x * 255));
}
function rgbToHsv(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const mx = Math.max(r, g, b), d = mx - Math.min(r, g, b);
  let h = 0;
  if (d) h = mx === r ? ((g - b) / d) % 6 : mx === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [(h * 60 + 360) % 360, mx ? d / mx : 0, mx];
}
const toHex = rgb => rgb.map(x => x.toString(16).padStart(2, '0')).join('');
const fromHex = hex => [0, 2, 4].map(i => parseInt(hex.substr(i, 2), 16));

function openEditor(title, hex, onChange) {
  $('cpTitle').innerText = title;
  $('colorPanel').classList.remove('hidden');
  ce.onChange = onChange;
  ceSetHex(hex, false);
}
function ceSetHex(hex, notify) {
  ce.hex = hex.toLowerCase();
  const [h, s, v] = rgbToHsv(...fromHex(ce.hex));
  if (s > 0 && v > 0) ce.h = h;     // keep previous hue for greys/black
  if (v > 0) ce.s = s;
  ce.v = v;
  ceRender(notify);
}
function ceSetHsv(notify) {
  ce.hex = toHex(hsvToRgb(ce.h, ce.s, ce.v));
  ceRender(notify);
}
function ceRender(notify) {
  const [r, g, b] = fromHex(ce.hex);
  $('cePreview').style.background = '#' + ce.hex;
  if (document.activeElement !== $('ceHex')) $('ceHex').value = '#' + ce.hex;
  $('ceR').value = r; $('ceRv').innerText = r;
  $('ceG').value = g; $('ceGv').innerText = g;
  $('ceB').value = b; $('ceBv').innerText = b;
  $('ceV').value = Math.round(ce.v * 100); $('ceVv').innerText = Math.round(ce.v * 100) + '%';
  ceDrawWheel();
  if (notify && ce.onChange) ce.onChange(ce.hex);
}
function ceDrawWheel() {
  const cv = $('ceCanvas'), ctx = cv.getContext('2d'), W = cv.width, R = W / 2;
  if (!ceBase) {
    ceBase = ctx.createImageData(W, W);
    for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
      const dx = x - R, dy = y - R, d = Math.hypot(dx, dy), i = (y * W + x) * 4;
      if (d > R) continue;
      const rgb = hsvToRgb((Math.atan2(dy, dx) * 180 / Math.PI + 360) % 360, d / R, 1);
      ceBase.data.set([...rgb, d > R - 1 ? Math.round((R - d) * 255) : 255], i);
    }
  }
  ctx.clearRect(0, 0, W, W);
  ctx.putImageData(ceBase, 0, 0);
  // darken the wheel to show the current value
  ctx.globalCompositeOperation = 'source-atop';
  ctx.fillStyle = 'rgba(0,0,0,' + (1 - ce.v) + ')';
  ctx.fillRect(0, 0, W, W);
  ctx.globalCompositeOperation = 'source-over';
  const a = ce.h * Math.PI / 180, mx = R + Math.cos(a) * ce.s * (R - 1), my = R + Math.sin(a) * ce.s * (R - 1);
  ctx.lineWidth = 2;
  ctx.strokeStyle = '#000'; ctx.beginPath(); ctx.arc(mx, my, 7, 0, 2 * Math.PI); ctx.stroke();
  ctx.strokeStyle = '#fff'; ctx.beginPath(); ctx.arc(mx, my, 5, 0, 2 * Math.PI); ctx.stroke();
}
function ceWheelPointer(e) {
  const cv = $('ceCanvas'), rect = cv.getBoundingClientRect();
  const R = rect.width / 2, dx = e.clientX - rect.left - R, dy = e.clientY - rect.top - R;
  ce.h = (Math.atan2(dy, dx) * 180 / Math.PI + 360) % 360;
  ce.s = Math.min(1, Math.hypot(dx, dy) / R);
  if (ce.v === 0) ce.v = 1;
  ceSetHsv(true);
}
(function () {
  const cv = $('ceCanvas');
  cv.addEventListener('pointerdown', e => { cv.setPointerCapture(e.pointerId); ceWheelPointer(e); });
  cv.addEventListener('pointermove', e => { if (cv.hasPointerCapture(e.pointerId)) ceWheelPointer(e); });
})();
function ceVInput() { ce.v = +$('ceV').value / 100; ceSetHsv(true); }
function ceRgbInput() { ceSetHex(toHex(['ceR', 'ceG', 'ceB'].map(id => +$(id).value)), true); }
function ceHexInput() {
  const m = $('ceHex').value.trim().replace(/^#/, '');
  if (/^[0-9a-fA-F]{6}$/.test(m)) ceSetHex(m, true); else $('ceHex').value = '#' + ce.hex;
}
function ceMode(mode) {
  $('ceWheel').classList.toggle('hidden', mode !== 'wheel');
  $('ceSliders').classList.toggle('hidden', mode !== 'sliders');
  $('tabWheel').classList.toggle('cur', mode === 'wheel');
  $('tabSliders').classList.toggle('cur', mode === 'sliders');
  try { localStorage.setItem('colorEditorMode', mode); } catch (e) {}
}
(function () {
  let m = 'wheel';
  try { m = localStorage.getItem('colorEditorMode') || 'wheel'; } catch (e) {}
  ceMode(m);
})();

function solidChanged() {
  const o = state.opts['colour'];
  o.bright = +$('solidBright').value;
  $('solidBrightV').innerText = o.bright + '%';
  queueWrite();
}

function animChanged() {
  const o = state.opts[selected];
  o.speed = +$('speed').value;
  $('speedV').innerText = o.speed;
  queueWrite();
}

function queueWrite() {
  const code = selected;
  clearTimeout(timer);
  timer = setTimeout(async () => {
    const r = await send({action:'set', mode: code, opts: state.opts[code]});
    if (r.status === 'OK') {
      if (r.raw && state.opts[code]) { state.opts[code].raw = r.raw; if (selected === code) $('rawHex').innerText = r.raw; }
      state.mode = code; renderModes();
    }
  }, 250);
}

function renderPresets() {
  const sel = $('presetSel');
  sel.innerHTML = '';
  const names = Object.keys(presets[selected] || {}).sort();
  if (!names.length) {
    const o = document.createElement('option');
    o.text = '(no saved presets)'; o.value = '';
    sel.add(o);
  }
  names.forEach(n => { const o = document.createElement('option'); o.text = n; o.value = n; sel.add(o); });
}

async function savePreset() {
  const name = $('presetName').value.trim();
  if (!name) { $('status').innerText = 'Enter a preset name first'; return; }
  const r = await send({action:'preset_save', mode: selected, name, opts: state.opts[selected]});
  if (r.presets) { presets = r.presets; renderPresets(); $('presetSel').value = name; $('presetName').value = ''; }
}

async function loadPreset() {
  const name = $('presetSel').value;
  if (!name) return;
  const r = await send({action:'preset_load', mode: selected, name});
  if (r.opts) { state.opts[selected] = r.opts; state.mode = selected; renderOptions(); renderModes(); }
}

async function deletePreset() {
  const name = $('presetSel').value;
  if (!name || !confirm('Delete preset "' + name + '"?')) return;
  const r = await send({action:'preset_delete', mode: selected, name});
  if (r.presets) { presets = r.presets; renderPresets(); }
}

async function inspectDPs() {
  $('dpBox').innerText = 'Reading device status...';
  const data = await send({action:'status'});
  $('dpBox').innerText = JSON.stringify(data.result, null, 2);
}

async function init() {
  renderModes();
  $('status').innerText = 'Connecting to lights...';
  const r = await send({action:'state'});
  if (r.opts) state.opts = r.opts;
  if (r.presets) presets = r.presets;
  state.mode = r.mode || null;   // unknown while offline
  renderModes();
  if (state.mode && modeInfo(state.mode)) selectMode(state.mode, false);
  else if (selected) selectMode(selected, false);   // e.g. after Retry: refresh open panel
}
init();
</script>
</body>
</html>
"""


# --- 4. Local HTTP Server ---
class Handler(BaseHTTPRequestHandler):

  def do_GET(self):
    modes = [
        {
            "code": code,
            "label": label,
            "colors": bool(layout and LAYOUTS[layout]["colors"]),
            "maxColors": MAX_COLORS,
        }
        for code, label, _, layout in MODES
    ]
    page = HTML_PAGE.replace("__MODES__", json.dumps(modes)).replace(
        "__DEVICE_NAME__", html.escape(DEVICE_NAME))
    self._reply(200, "text/html; charset=utf-8", page.encode())

  def do_POST(self):
    length = int(self.headers["Content-Length"])
    payload = json.loads(self.rfile.read(length))
    act = payload.get("action")
    code = payload.get("mode")
    resp = {"status": "OK"}
    try:
      if code is not None and code not in MODE_BY_CODE:
        raise ValueError(f"unknown mode {code!r}")
      if act == "on":
        device(bulb.turn_on)
      elif act == "off":
        device(bulb.turn_off)
      elif act == "state":
        # Presets and last-known options stay available if the lights are offline.
        resp["presets"] = load_presets()
        resp["opts"] = all_opts(last_dps)
        dps = read_status().get("dps", {})
        resp["mode"] = dps.get("21")
        resp["opts"] = all_opts({**last_dps, **dps})
      elif act == "activate":
        device(bulb.set_value, 21, code)
      elif act == "set":
        raw = encode(code, payload["opts"])
        apply(code, raw)
        resp["raw"] = raw
      elif act == "preset_save":
        name = str(payload["name"]).strip()[:60]
        if not name:
          raise ValueError("preset name is empty")
        presets = load_presets()
        presets.setdefault(code, {})[name] = encode(code, payload["opts"])
        save_presets(presets)
        resp["presets"] = presets
        resp["status"] = f"Saved preset '{name}'"
      elif act == "preset_load":
        raw = load_presets().get(code, {}).get(payload["name"])
        if raw is None:
          raise ValueError(f"no preset named {payload['name']!r}")
        apply(code, raw)
        resp["opts"] = decode(code, raw)
        if code != "colour":
          resp["opts"]["raw"] = raw
        resp["status"] = f"Loaded preset '{payload['name']}'"
      elif act == "preset_delete":
        presets = load_presets()
        presets.get(code, {}).pop(payload["name"], None)
        save_presets(presets)
        resp["presets"] = presets
      elif act == "status":
        resp["result"] = read_status()
      else:
        raise ValueError(f"unknown action {act!r}")
    except DeviceOffline as e:
      resp["status"] = f"Lights offline: {e}"
      resp["offline"] = True
      resp["result"] = {"error": str(e)}
    except Exception as e:
      resp["status"] = f"Error: {e}"
      resp["result"] = {"error": str(e)}

    self._reply(200, "application/json", json.dumps(resp).encode())

  def _reply(self, code, ctype, body):
    try:
      self.send_response(code)
      self.send_header("Content-type", ctype)
      self.end_headers()
      self.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
      pass  # client gave up waiting; nothing to do

  def log_message(self, format, *args):
    pass  # Keep terminal clean


if __name__ == "__main__":
  # Threaded so the page and health checks never queue behind a slow device call.
  ThreadingHTTPServer.daemon_threads = True
  server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
  url = f"http://127.0.0.1:{LISTEN_PORT}"
  print(f"Control panel listening on {LISTEN_HOST}:{LISTEN_PORT} ({url})", flush=True)
  if OPEN_BROWSER:
    threading.Timer(0.5, lambda: webbrowser.open(url)).start()
  server.serve_forever()
