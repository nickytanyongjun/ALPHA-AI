from flask import Flask, render_template, request, jsonify
import requests
import datetime
import webbrowser
import json
import os
import time
import re
import threading
import psutil  # Real-time resource metrics tracking
from dotenv import load_dotenv

load_dotenv()  # reads variables from a local .env file (never commit that file)

app = Flask(__name__)

# =========================================================
# CONFIG
# =========================================================
# All secrets now come from environment variables (see .env.example).
# Rotate your HA token and Discord bot token if they were ever hardcoded
# here before, since anything committed/shared should be treated as leaked.

HOME_ASSISTANT_URL = os.getenv("HOME_ASSISTANT_URL", "http://homeassistant.local:8123")
HA_TOKEN = os.getenv("HA_TOKEN", "")

WAKE_WORDS = [
    "hey alpha",
    "alpha",
    "alfa",
    "elsa",
    "alf"
]

DEVICE_FILE = "devices.json"
BANK_DATA_FILE = "bank_data.json"
ALARM_DATA_FILE = "alarm_data.json"

# HIGH-SPEED DISCORD BOT INTERFACE CONFIGURATION
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
DISCORD_CHANNEL_ID = os.getenv("DISCORD_CHANNEL_ID", "")

# OLLAMA (LOCAL AI) CONFIGURATION
# Address of the computer running Ollama. Use localhost if it's the same
# computer as Alpha, or e.g. http://192.168.1.20:11434 if it's another one.
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
# Must match the name shown by "ollama list"
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "huihui_ai/qwen2.5-abliterate:1.5b")
# Small models on a CPU can take a while, especially the first answer after loading
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "120"))

# HOME ASSISTANT AUTO-IMPORT CONFIGURATION
# Device types that can be switched on/off with turn_on / turn_off
ON_OFF_TYPES = ("light", "switch", "fan")
# Which Home Assistant domains get imported as dashboard cards
SYNC_DOMAINS = ["light", "switch", "fan", "climate"]
# Sensors are only imported if they are one of these kinds
# (HA has lots of sensors like battery % or signal strength that would clutter the grid)
SYNC_SENSOR_CLASSES = ["temperature", "humidity"]
# Import new Home Assistant devices every time Alpha starts
AUTO_SYNC_ON_START = True
# Let Home Assistant's own Assist handle commands Alpha doesn't recognise
USE_HA_ASSIST = True

# =========================================================
# PERSISTENT FINANCIAL STORAGE LOGIC
# =========================================================

def load_bank_data():
    if not os.path.exists(BANK_DATA_FILE):
        initial_structure = {"balance": 0.00, "history": []}
        with open(BANK_DATA_FILE, "w") as f:
            json.dump(initial_structure, f)
        return initial_structure
    try:
        with open(BANK_DATA_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {"balance": 0.00, "history": []}

def save_bank_data(data):
    try:
        with open(BANK_DATA_FILE, "w") as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print("Error saving bank datasets:", e)

def adjust_bank_balance(amount, action):
    """action: 'add' or 'subtract'. Applies the delta on top of the current balance
    (unlike reset_balance, which overwrites it outright)."""
    bank_data = load_bank_data()
    now_str = datetime.datetime.now().strftime("%d %b %H:%M")

    if action == "add":
        bank_data["balance"] += amount
        bank_data["history"].insert(0, {"date": now_str, "desc": f"+RM{amount:.2f}"})
    else:
        bank_data["balance"] -= amount
        bank_data["history"].insert(0, {"date": now_str, "desc": f"-RM{amount:.2f}"})

    save_bank_data(bank_data)
    return bank_data

# =========================================================
# DEVICE DATABASE
# =========================================================

def load_devices():
    if not os.path.exists(DEVICE_FILE):
        with open(DEVICE_FILE, "w") as f:
            json.dump({}, f)
    with open(DEVICE_FILE, "r") as f:
        return json.load(f)

def save_devices(devices):
    with open(DEVICE_FILE, "w") as f:
        json.dump(devices, f, indent=4)

devices = load_devices()

def add_device(name, entity_id, device_type):
    devices[name] = {
        "entity_id": entity_id,
        "type": device_type
    }
    save_devices(devices)

# =========================================================
# HOME ASSISTANT
# =========================================================

def ha_request(method, endpoint, data=None):
    url = f"{HOME_ASSISTANT_URL}{endpoint}"
    headers = {
        "Authorization": f"Bearer {HA_TOKEN}",
        "Content-Type": "application/json"
    }
    try:
        if method == "GET":
            response = requests.get(url, headers=headers, timeout=10)
        elif method == "POST":
            response = requests.post(url, headers=headers, json=data, timeout=10)
        else:
            return None
        return response
    except Exception as e:
        print("Home Assistant Error:", e)
        return None

# =========================================================
# HOME ASSISTANT AUTO-IMPORT
# =========================================================

def sync_ha_devices():
    """Pulls every entity from Home Assistant and adds the useful ones to
    devices.json. Never overwrites or removes devices that already exist.
    Returns (number_added, error_message_or_None)."""
    global devices
    response = ha_request("GET", "/api/states")
    if not response:
        return 0, "Home Assistant connection failed."
    if response.status_code != 200:
        return 0, f"Home Assistant returned error {response.status_code}."

    devices = load_devices()

    # Collect every entity_id we already have (some devices store a list of ids)
    known_ids = set()
    for info in devices.values():
        eid = info.get("entity_id")
        if isinstance(eid, list):
            known_ids.update(eid)
        elif eid:
            known_ids.add(eid)

    added = 0
    for entity in response.json():
        entity_id = entity.get("entity_id", "")
        if "." not in entity_id or entity_id in known_ids:
            continue
        domain = entity_id.split(".", 1)[0]
        attrs = entity.get("attributes", {})

        if domain in SYNC_DOMAINS:
            device_type = domain
        elif domain == "sensor" and attrs.get("device_class") in SYNC_SENSOR_CLASSES:
            device_type = "sensor"
        else:
            continue

        # Lowercase friendly name, so voice commands can match it
        name = (attrs.get("friendly_name") or entity_id.split(".", 1)[1].replace("_", " "))
        name = re.sub(r"\s+", " ", name).strip().lower()
        if not name:
            continue
        # Avoid clashing with an existing device of the same name
        if name in devices:
            name = f"{name} {domain}"
            if name in devices:
                continue

        devices[name] = {"entity_id": entity_id, "type": device_type}
        known_ids.add(entity_id)
        added += 1

    save_devices(devices)
    print(f"[HA SYNC] Imported {added} new device(s) from Home Assistant.")
    return added, None

def ha_assist(text):
    """Sends a command to Home Assistant's built-in Assist. Returns HA's spoken
    reply if it understood and handled the command, otherwise None."""
    response = ha_request("POST", "/api/conversation/process", {"text": text, "language": "en"})
    if not response or response.status_code != 200:
        return None
    try:
        result = response.json().get("response", {})
        if result.get("response_type") not in ("action_done", "query_answer"):
            return None
        speech = result.get("speech", {}).get("plain", {}).get("speech", "").strip()
        return speech or "Done."
    except Exception:
        return None

# =========================================================
# WEATHER
# =========================================================

def get_weather():
    entity_id = "weather.forecast_home"
    response = ha_request("GET", f"/api/states/{entity_id}")
    if not response:
        return "Home Assistant connection failed."
    if response.status_code != 200:
        return "Weather fetch failed."

    data = response.json()
    condition = data.get("state", "unknown").replace("_", " ").title()
    attrs = data.get("attributes", {})
    temperature = attrs.get("temperature", "N/A")
    humidity = attrs.get("humidity", "N/A")
    wind_speed = attrs.get("wind_speed", "N/A")
    forecast = attrs.get("forecast", [])

    if forecast:
        high = forecast[0].get("temperature", "N/A")
        low = forecast[0].get("templow", "N/A")
    else:
        high = "N/A"
        low = "N/A"

    return (
        f"The weather is currently {condition}. "
        f"The temperature is {temperature} degrees. "
        f"Today's high is {high} and low is {low}. "
        f"Humidity is {humidity} percent "
        f"with wind speed of {wind_speed} kilometers per hour."
    )

# =========================================================
# SENSOR
# =========================================================

def get_sensor(entity_id):
    response = ha_request("GET", f"/api/states/{entity_id}")
    if not response or response.status_code != 200:
        return None
    data = response.json()
    state = data.get("state")
    unit = data.get("attributes", {}).get("unit_of_measurement", "")
    return f"{state}{unit}"

# =========================================================
# DEVICE CONTROL
# =========================================================

def control_device(entity_id, domain, action):
    endpoint = f"/api/services/{domain}/{action}"
    data = {"entity_id": entity_id}
    response = ha_request("POST", endpoint, data)
    if response and response.status_code == 200:
        print(f"{action}: {entity_id}")
        return True
    return False

# =========================================================
# CLIMATE
# =========================================================

def control_climate(entity_id, mode):
    endpoint = "/api/services/climate/set_hvac_mode"
    data = {"entity_id": entity_id, "hvac_mode": mode}
    response = ha_request("POST", endpoint, data)
    if response and response.status_code == 200:
        return True
    return False

# =========================================================
# ALARM (blinks selected devices on/off until stopped)
# =========================================================

def load_alarm_data():
    default = {
        "enabled": False, "time": None, "devices": [], "ringing": False, "mode": "blink",
        # alarm_type: "clock" (fire at a specific HH:MM) or "timer" (fire after a duration).
        "alarm_type": "clock", "duration_seconds": None, "trigger_at": None
    }
    if not os.path.exists(ALARM_DATA_FILE):
        with open(ALARM_DATA_FILE, "w") as f:
            json.dump(default, f)
        return dict(default)
    try:
        with open(ALARM_DATA_FILE, "r") as f:
            data = json.load(f)
            # Never resume mid-blink after a restart - a fresh boot always
            # starts silent, even if an alarm was ringing when we went down.
            data["ringing"] = False
            # Backfill fields for alarm files saved before timer mode existed.
            data.setdefault("alarm_type", "clock")
            data.setdefault("duration_seconds", None)
            data.setdefault("trigger_at", None)
            return data
    except Exception:
        return dict(default)

def save_alarm_data(data):
    try:
        with open(ALARM_DATA_FILE, "w") as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print("Error saving alarm data:", e)

alarm_state = load_alarm_data()
alarm_lock = threading.Lock()

def set_alarm_device_state(name, action):
    """action: 'on' or 'off'. Mirrors the logic api_toggle uses for a single device."""
    info = devices.get(name)
    if not info:
        return
    entity_id = info["entity_id"]
    device_type = info["type"]
    if device_type in ON_OFF_TYPES:
        control_device(entity_id, device_type, f"turn_{action}")
    elif device_type == "climate":
        control_climate(entity_id, "off" if action == "off" else "cool")

def alarm_blink_loop():
    """Runs on its own thread once the alarm time is hit.

    mode == "on":    turns every selected device on, once, then disarms.
    mode == "off":   turns every selected device off, once, then disarms.
    mode == "blink": flips every selected device on, waits 1s, flips it off,
                      waits 1s, repeats - until 'ringing' is cleared by
                      /api/alarm/stop or /api/alarm/reset.
    """
    BLINK_INTERVAL_SECONDS = 1  # fastest we can go without the on/off commands overlapping and glitching

    with alarm_lock:
        target_devices = list(alarm_state.get("devices", []))
        mode = alarm_state.get("mode", "blink")

    if mode in ("on", "off"):
        for name in target_devices:
            set_alarm_device_state(name, mode)
        # One-shot actions have nothing to loop on - disarm right away.
        with alarm_lock:
            alarm_state["ringing"] = False
            alarm_state["enabled"] = False
            save_alarm_data(alarm_state)
        return

    is_on = False
    while True:
        with alarm_lock:
            if not alarm_state.get("ringing"):
                break
        is_on = not is_on
        for name in target_devices:
            set_alarm_device_state(name, "on" if is_on else "off")
        time.sleep(BLINK_INTERVAL_SECONDS)
        with alarm_lock:
            if not alarm_state.get("ringing"):
                break

    # Make sure we don't leave devices stuck mid-blink in the "on" state.
    for name in target_devices:
        set_alarm_device_state(name, "off")

def alarm_watcher():
    """Background thread: checks once a second whether the armed alarm's
    trigger time has been reached, and if so kicks off the blink loop.

    Both clock alarms ("ring at 07:30") and timer alarms ("ring in 5m 30s")
    are represented the same way once armed: a single absolute "trigger_at"
    timestamp computed at set-time. This also gives timers second-level
    precision, rather than only checking on the minute."""
    while True:
        time.sleep(1)
        should_start = False
        with alarm_lock:
            trigger_at = alarm_state.get("trigger_at")
            if alarm_state.get("enabled") and not alarm_state.get("ringing") and trigger_at:
                try:
                    target = datetime.datetime.fromisoformat(trigger_at)
                except ValueError:
                    target = None
                if target and datetime.datetime.now() >= target:
                    alarm_state["ringing"] = True
                    save_alarm_data(alarm_state)
                    should_start = True
        if should_start:
            threading.Thread(target=alarm_blink_loop, daemon=True).start()

threading.Thread(target=alarm_watcher, daemon=True).start()

def alarm_payload(snapshot):
    """Shapes the alarm_state dict for the frontend, including a live countdown."""
    seconds_left = None
    trigger_at = snapshot.get("trigger_at")
    if snapshot.get("enabled") and trigger_at and not snapshot.get("ringing"):
        try:
            target = datetime.datetime.fromisoformat(trigger_at)
            seconds_left = max(0, int((target - datetime.datetime.now()).total_seconds()))
        except ValueError:
            seconds_left = None
    return {
        "enabled": snapshot.get("enabled", False),
        "time": snapshot.get("time"),
        "devices": snapshot.get("devices", []),
        "ringing": snapshot.get("ringing", False),
        "mode": snapshot.get("mode", "blink"),
        "alarm_type": snapshot.get("alarm_type", "clock"),
        "duration_seconds": snapshot.get("duration_seconds"),
        "seconds_left": seconds_left
    }

# =========================================================
# DEVICE STATE (used to sync the frontend with reality)
# =========================================================

def get_device_state(entity_id):
    """
    Returns True if the device is 'on' (light/switch on, or climate not off),
    False if it's off, or None if the state couldn't be read (HA unreachable,
    entity missing, etc).
    """
    # entity_id can be a single string or a list (multi-entity device)
    first_entity = entity_id[0] if isinstance(entity_id, list) else entity_id
    response = ha_request("GET", f"/api/states/{first_entity}")
    if not response or response.status_code != 200:
        return None
    state = response.json().get("state")
    if state is None:
        return None
    return state not in ("off", "unavailable", "unknown")

# =========================================================
# LOCAL AI VIA OLLAMA (runs on your own machine, no API key, no limits)
# =========================================================

OLLAMA_SYSTEM_PROMPT = (
    "You are Alpha, a helpful home assistant. Answer as short as possible but still "
    "understandable, in one to three sentences. Your reply will be read aloud, so do "
    "not use markdown, bullet points, lists, code or emojis."
)

def clean_for_speech(text):
    """Small models sometimes ignore the 'no markdown' rule, so strip it here
    so the voice doesn't read out stars and hashes."""
    text = re.sub(r"```.*?```", "", text, flags=re.S)        # code blocks
    text = re.sub(r"[*_`#>]+", "", text)                      # bold, italics, headings, quotes
    text = re.sub(r"^\s*[-\u2022]\s+", "", text, flags=re.M)   # bullet points
    text = re.sub(r"\s*\n\s*", " ", text)                     # line breaks -> spaces
    return text.strip()

def ask_ollama(prompt):
    url = f"{OLLAMA_URL}/api/chat"
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": OLLAMA_SYSTEM_PROMPT},
            {"role": "user", "content": prompt}
        ],
        "stream": False,
        "keep_alive": "30m",              # keep the model loaded so the next answer is fast
        "options": {"num_predict": 200}   # cap the length so answers stay short
    }

    try:
        res = requests.post(url, json=payload, timeout=OLLAMA_TIMEOUT)
    except requests.exceptions.ConnectionError:
        return "I can't reach Ollama. Make sure Ollama is running."
    except requests.exceptions.Timeout:
        return "Ollama took too long to answer. Please try again."
    except Exception as e:
        return f"Ollama Error: {str(e)}"

    if res.status_code == 404:
        return f"The model {OLLAMA_MODEL} is not installed in Ollama. Check OLLAMA_MODEL in your .env file."
    if res.status_code != 200:
        return f"Ollama Error: {res.status_code}"

    try:
        text = res.json().get("message", {}).get("content", "")
    except ValueError:
        return "Ollama sent back something I couldn't read."
    text = clean_for_speech(text)
    return text if text else "I don't have an answer for that one. Try asking it differently."

# =========================================================
# DISCORD HIGH-SPEED API TRANSMITTER (NO OVERHEAD)
# =========================================================

def send_discord_message(message_text):
    """ Sends text directly to your Discord channel via their high-speed REST API. """
    url = f"https://discord.com/api/v10/channels/{DISCORD_CHANNEL_ID}/messages"
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "content": message_text
    }
    try:
        print("[DISCORD ENGINE] Routing response payload directly via HTTP...")
        res = requests.post(url, headers=headers, json=payload, timeout=5)
        if res.status_code in [200, 201]:
            print("[SUCCESS] Dispatched payload to Discord channel pipeline successfully.")
            return True
        else:
            print(f"[API ERROR] Discord returned unexpected response code: {res.status_code}")
            return False
    except Exception as e:
        print(f"[CRITICAL FAILURE] Unable to reach Discord server architecture: {e}")
        return False

# =========================================================
# ROUTES
# =========================================================

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/system_stats', methods=['GET'])
def system_stats():
    cpu = psutil.cpu_percent(interval=0.1)
    ram = psutil.virtual_memory().percent
    return jsonify({
        "cpu": cpu,
        "ram": ram
    })

@app.route('/reset_balance', methods=['POST'])
def reset_balance():
    amount = request.json.get("amount", 0.0)
    bank_data = load_bank_data()
    bank_data["balance"] = float(amount)
    
    now_str = datetime.datetime.now().strftime("%d %b %H:%M")
    bank_data["history"].insert(0, {"date": now_str, "desc": f"Salary Initialized: RM{amount:.2f}"})
    save_bank_data(bank_data)
    return jsonify(bank_data)

@app.route('/get_bank_data', methods=['GET'])
def get_bank_data():
    return jsonify(load_bank_data())

@app.route('/adjust_balance', methods=['POST'])
def adjust_balance():
    """Body: {"amount": 50.0, "action": "add" | "subtract"}
    Adds to or takes from the current balance (as opposed to /reset_balance,
    which overwrites the balance outright)."""
    body = request.json or {}
    action = body.get("action", "")
    try:
        amount = float(body.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid amount"}), 400

    if action not in ("add", "subtract"):
        return jsonify({"success": False, "error": "action must be 'add' or 'subtract'"}), 400
    if amount <= 0:
        return jsonify({"success": False, "error": "amount must be a positive number"}), 400

    bank_data = adjust_bank_balance(amount, action)
    return jsonify(bank_data)

# =========================================================
# DEVICE API (used by the dashboard grid)
# =========================================================

@app.route('/api/devices', methods=['GET'])
def api_devices():
    """
    Returns every saved device along with its live on/off state, e.g.:
    {
      "bedroom light": {"entity_id": "light.bedroom", "type": "light", "state": "on"},
      "kitchen fan":   {"entity_id": "switch.kitchen_fan", "type": "switch", "state": "off"}
    }
    Sensors and anything HA can't be reached for come back with state "unknown".
    """
    global devices
    devices = load_devices()
    payload = {}
    for name, info in devices.items():
        entity_id = info.get("entity_id")
        device_type = info.get("type")
        if device_type in ON_OFF_TYPES or device_type == "climate":
            is_on = get_device_state(entity_id)
            state = "unknown" if is_on is None else ("on" if is_on else "off")
        else:
            state = "n/a"
        payload[name] = {"entity_id": entity_id, "type": device_type, "state": state}
    return jsonify(payload)

@app.route('/api/toggle', methods=['POST'])
def api_toggle():
    """
    Body: {"name": "bedroom light", "action": "on" | "off"}
    Actually flips the physical device via Home Assistant and reports back
    whether it worked and what state the device ended up in.
    """
    global devices
    body = request.json or {}
    name = body.get("name", "")
    action = body.get("action", "")

    if name not in devices:
        return jsonify({"success": False, "error": "Device not found"}), 404

    info = devices[name]
    entity_id = info["entity_id"]
    device_type = info["type"]

    success = False
    if device_type in ON_OFF_TYPES:
        success = control_device(entity_id, device_type, f"turn_{action}")
    elif device_type == "climate":
        success = control_climate(entity_id, "off" if action == "off" else "cool")
    else:
        return jsonify({"success": False, "error": f"Unsupported device type: {device_type}"}), 400

    if not success:
        return jsonify({"success": False, "error": "Home Assistant did not accept the command"}), 502

    # Confirm the real resulting state rather than assuming the request worked as intended
    is_on = get_device_state(entity_id)
    state = "unknown" if is_on is None else ("on" if is_on else "off")
    return jsonify({"success": True, "state": state})

@app.route('/api/add_device', methods=['POST'])
def api_add_device():
    """Body: {"name": "...", "entity_id": "...", "type": "light" | "switch" | "fan" | "climate" | "sensor"}"""
    global devices
    body = request.json or {}
    name = body.get("name", "").strip()
    entity_id = body.get("entity_id", "").strip()
    device_type = body.get("type", "").strip()

    if not name or not entity_id or not device_type:
        return jsonify({"success": False, "error": "name, entity_id and type are all required"}), 400

    add_device(name, entity_id, device_type)
    devices = load_devices()
    return jsonify({"success": True, "devices": devices})

@app.route('/api/sync_devices', methods=['POST'])
def api_sync_devices():
    """Imports any new Home Assistant devices into devices.json."""
    added, error = sync_ha_devices()
    if error:
        return jsonify({"success": False, "error": error}), 502
    return jsonify({"success": True, "added": added, "devices": load_devices()})

# =========================================================
# ALARM API (arm / stop / reset / status)
# =========================================================

@app.route('/api/alarm/set', methods=['POST'])
def api_alarm_set():
    """Body (clock alarm): {"alarm_type": "clock", "time": "07:30", "devices": [...], "mode": "blink"}
    Body (timer alarm):    {"alarm_type": "timer", "duration_seconds": 330, "devices": [...], "mode": "blink"}

    Arms the alarm - once the target moment is reached, every listed device
    will blink on/off (2s gap), turn on, or turn off (depending on mode)
    until stopped. Both alarm types resolve down to a single absolute
    "trigger_at" timestamp so the watcher thread only has to know how to
    handle one case."""
    body = request.json or {}
    alarm_type = body.get("alarm_type", "clock").strip().lower()
    device_names = body.get("devices", [])
    mode = body.get("mode", "blink").strip().lower()

    if alarm_type not in ("clock", "timer"):
        return jsonify({"success": False, "error": "alarm_type must be 'clock' or 'timer'"}), 400
    if not isinstance(device_names, list) or not device_names:
        return jsonify({"success": False, "error": "select at least one device"}), 400
    if mode not in ("blink", "on", "off"):
        return jsonify({"success": False, "error": "mode must be 'blink', 'on', or 'off'"}), 400

    unknown = [n for n in device_names if n not in devices]
    if unknown:
        return jsonify({"success": False, "error": f"Unknown device(s): {', '.join(unknown)}"}), 400

    now = datetime.datetime.now()
    alarm_time = None
    duration_seconds = None

    if alarm_type == "clock":
        alarm_time = body.get("time", "").strip()
        if not alarm_time:
            return jsonify({"success": False, "error": "time is required"}), 400
        try:
            hour, minute = (int(x) for x in alarm_time.split(":"))
        except (ValueError, AttributeError):
            return jsonify({"success": False, "error": "time must be in HH:MM format"}), 400
        trigger_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if trigger_at <= now:
            trigger_at += datetime.timedelta(days=1)
    else:
        try:
            duration_seconds = int(body.get("duration_seconds"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "duration_seconds is required"}), 400
        if duration_seconds <= 0:
            return jsonify({"success": False, "error": "duration must be greater than 0 seconds"}), 400
        trigger_at = now + datetime.timedelta(seconds=duration_seconds)
        # Keep a clock-style display time too, so the UI can show "rings at HH:MM" for timers as well.
        alarm_time = trigger_at.strftime("%H:%M")

    with alarm_lock:
        alarm_state["enabled"] = True
        alarm_state["alarm_type"] = alarm_type
        alarm_state["time"] = alarm_time
        alarm_state["duration_seconds"] = duration_seconds
        alarm_state["trigger_at"] = trigger_at.isoformat()
        alarm_state["devices"] = device_names
        alarm_state["mode"] = mode
        alarm_state["ringing"] = False
        save_alarm_data(alarm_state)
        snapshot = dict(alarm_state)

    return jsonify(alarm_payload(snapshot))

@app.route('/api/alarm/stop', methods=['POST'])
def api_alarm_stop():
    """Silences an actively-ringing (blinking) alarm and disarms it, since
    it's a one-shot alarm. Keeps the last time/devices around in case the
    person wants to re-arm the same alarm later."""
    with alarm_lock:
        alarm_state["ringing"] = False
        alarm_state["enabled"] = False
        save_alarm_data(alarm_state)
        snapshot = dict(alarm_state)
    return jsonify(alarm_payload(snapshot))

@app.route('/api/alarm/reset', methods=['POST'])
def api_alarm_reset():
    """Fully clears the alarm (time + selected devices) and disarms it -
    use this if the wrong time got set, then set a fresh one."""
    with alarm_lock:
        alarm_state["enabled"] = False
        alarm_state["ringing"] = False
        alarm_state["time"] = None
        alarm_state["devices"] = []
        alarm_state["duration_seconds"] = None
        alarm_state["trigger_at"] = None
        save_alarm_data(alarm_state)
        snapshot = dict(alarm_state)
    return jsonify(alarm_payload(snapshot))

@app.route('/api/alarm/status', methods=['GET'])
def api_alarm_status():
    with alarm_lock:
        snapshot = dict(alarm_state)
    return jsonify(alarm_payload(snapshot))

# =========================================================
# ASK ENDPOINT
# =========================================================

@app.route('/ask', methods=['POST'])
def ask():
    global devices

    user_input = request.json.get("message", "").lower().strip()
    query = user_input

    # REMOVE WAKE WORDS
    for word in WAKE_WORDS:
        query = query.replace(word, "").strip()

    response_text = ""
    bank_updated = False
    devices_updated = False
    send_externally = False

    # INTERCEPT EXTERNAL ROUTING REQUEST PHRASES
    if any(kw in query for kw in ["discord", "send it to discord"]):
        send_externally = True
        query = query.replace("and send it to discord", "").replace("send it to discord", "").replace("discord", "").strip()

    # =====================================================
    # SYNC HOME ASSISTANT DEVICES
    # =====================================================
    if any(kw in query for kw in ["sync devices", "sync device", "import devices", "sync home assistant"]):
        added, error = sync_ha_devices()
        if error:
            response_text = error
        else:
            devices_updated = True
            response_text = (f"Imported {added} new device{'s' if added != 1 else ''} from Home Assistant."
                             if added else "Everything is already up to date. No new devices found.")

    # =====================================================
    # SMART BANK ACCOUNT PARSING ENGINE
    # =====================================================
    elif "bank account" in query:
        bank_updated = True
        bank_data = load_bank_data()
        
        numbers = re.findall(r"\d+\.?\d*", query)
        if numbers:
            amount_val = float(numbers[0])
            now_str = datetime.datetime.now().strftime("%d %b %H:%M")
            
            if any(kw in query for kw in ["deduct", "minus", "spend", "spent", "pay", "bought"]):
                bank_data["balance"] -= amount_val
                bank_data["history"].insert(0, {"date": now_str, "desc": f"-RM{amount_val:.2f}"})
                save_bank_data(bank_data)
                response_text = f"Acknowledged. Deducted RM{amount_val:.2f} from your bank account context state."
                
            elif any(kw in query for kw in ["add", "plus", "deposit", "received", "receive"]):
                bank_data["balance"] += amount_val
                bank_data["history"].insert(0, {"date": now_str, "desc": f"+RM{amount_val:.2f}"})
                save_bank_data(bank_data)
                response_text = f"Acknowledged. Deposited RM{amount_val:.2f} into your bank account context state."
            else:
                response_text = "I recognized the bank account query, but could not classify your transaction parameter intent (add/deduct)."
        else:
            response_text = "Transaction parameter missing. Please state the target ringgit numerical value clearly."

    # =====================================================
    # REPEAT
    # =====================================================
    elif "repeat" in query:
        parts = query.split("repeat", 1)
        response_text = parts[1].strip() if len(parts) > 1 else "Nothing to repeat."

    # =====================================================
    # TIME
    # =====================================================
    elif "time" in query:
        response_text = f"The time is {datetime.datetime.now().strftime('%H:%M')}"

    # =====================================================
    # OPEN YOUTUBE
    # =====================================================
    elif "open youtube" in query:
        webbrowser.open("https://youtube.com")
        response_text = "Opening YouTube"

    # =====================================================
    # Morning / Forecast
    # =====================================================
    elif any(kw in query for kw in ["morning", "good morning", "forcast", "weather"]):
        response_text = get_weather()

    # =====================================================
    # ADD NEW DEVICE
    # =====================================================
    elif "add new device" in query:
        response_text = (
            "Please send device details like this:\n\n"
            "device NAME, ENTITY_ID, TYPE\n\n"
            "Example:\n"
            "device kitchen fan, switch.kitchen_fan, switch\n\n"
            "Or say 'sync devices' to import everything from Home Assistant."
        )

    # =====================================================
    # SAVE DEVICE
    # =====================================================
    elif query.startswith("device"):
        try:
            cleaned = query.replace("device", "", 1).strip()
            parts = cleaned.split(",")
            name = parts[0].strip()
            entity_id = parts[1].strip()
            device_type = parts[2].strip()

            if "," in entity_id:
                entity_id = [x.strip() for x in entity_id.split(",")]

            add_device(name, entity_id, device_type)
            devices = load_devices()
            devices_updated = True
            response_text = f"{name} added successfully."
        except Exception as e:
            response_text = "Wrong format. Use: device NAME, ENTITY_ID, TYPE"

    # =====================================================
    # DEVICE CONTROL (longest name first, so "bedroom light 2" beats "bedroom light")
    # =====================================================
    elif any(device in query for device in devices):
        found = False
        for device_name in sorted(devices, key=len, reverse=True):
            if device_name in query:
                info = devices[device_name]
                found = True
                entity_id = info["entity_id"]
                device_type = info["type"]

                if device_type == "sensor":
                    value = get_sensor(entity_id)
                    response_text = f"{device_name} is {value}" if value else "Sensor read failed"
                    break

                elif device_type in ON_OFF_TYPES:
                    if "off" in query:
                        success = control_device(entity_id, device_type, "turn_off")
                        response_text = f"Turning off {device_name}" if success else "Failed to turn off device"
                    elif "on" in query:
                        success = control_device(entity_id, device_type, "turn_on")
                        response_text = f"Turning on {device_name}" if success else "Failed to turn on device"
                    break

                elif device_type == "climate":
                    if "off" in query:
                        success = control_climate(entity_id, "off")
                        response_text = f"Turning off {device_name}" if success else "Failed to turn off climate"
                    elif "on" in query:
                        success = control_climate(entity_id, "cool")
                        response_text = f"Turning on {device_name}" if success else "Failed to turn on climate"
                    break
        if not found:
            response_text = "Device not found."
        elif not response_text and USE_HA_ASSIST:
            # Named a device but not "on"/"off" (e.g. "set bedroom light to 50 percent")
            response_text = ha_assist(query) or "I found the device, but I'm not sure what to do with it."

    # =====================================================
    # HOME ASSISTANT ASSIST, THEN LOCAL AI (OLLAMA)
    # =====================================================
    else:
        assist_reply = ha_assist(query) if USE_HA_ASSIST else None
        response_text = assist_reply if assist_reply else ask_ollama(query)

    # =====================================================
    # DISCORD OUTBOUND PIPELINE DISPATCH
    # =====================================================
    if send_externally:
        dispatched = send_discord_message(response_text)
        if dispatched:
            response_text += " Then I have sent it to Discord for you to see."
        else:
            response_text += " [Failed to dispatch message packet to your Discord Channel API]"

    ret_data = {"response": response_text}
    if bank_updated:
        ret_data["bank"] = load_bank_data()
    if devices_updated:
        ret_data["devices_updated"] = True
    return jsonify(ret_data)

if __name__ == '__main__':
    # debug=True runs this file twice (a file-watcher + the real server).
    # Only sync once, in the real server.
    if AUTO_SYNC_ON_START and os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        threading.Thread(target=sync_ha_devices, daemon=True).start()
    app.run(
        host='0.0.0.0',
        port=5050,
        debug=True
    )
