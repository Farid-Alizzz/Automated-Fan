# main.py  -  Smart Fan v2  (Pico 2 W, MicroPython)
#
# MODES (same names on the terminal and the phone dashboard):
#   scan       servo sweeps, motor off. Looking for a target.
#   lock       aimed at the middle of the target, fan speed follows distance.
#   too close  } "range" mode: locked target left the usable range for longer than GRACE_MS.
#   too far    } too close: LED ON, fan at CLOSE_PCT, back to lock as soon as you step back.
#                too far: motor off, straight back to scan (FAR_HOLD_MS = 0).
#   stopped    paused from the dashboard.
#
# The sensor pings nonstop at a fixed rate (PING_PERIOD_MS) so scan steps are evenly timed.
# Wi-Fi: join "SmartFan" (pw smartfan123), open http://192.168.4.1
#
# Pins (label side facing you, USB on top):
#   RCWL Trig GP4 right #6      RCWL Echo GP5 right #7      (RCWL powered from 3V3, left #5)
#   Servo GP15 right #20        Motor PWM GP16 left #20 -> 330 ohm -> MOSFET gate
#   L298 IN1/IN2 GP17/GP18 (only if DRIVER = "l298")   2nd servo GP14 right #19 (only if SERVO2_PIN = 14)
import network, asyncio, json, time
from machine import Pin, PWM, time_pulse_us

# ======================= CONFIG (tune these) =======================
TRIG_PIN, ECHO_PIN = 4, 5
SERVO_PIN = 15
SERVO2_PIN = None            # fallback "old fan" layout: 14 mirrors a 2nd servo
MOTOR_PIN = 16
L298_IN1, L298_IN2 = 17, 18
DRIVER = "mosfet"            # "mosfet" or "l298"
MOTOR_PWM_HZ = 1000

USE_WIFI = True              # False = run the fan with NO Wi-Fi chip use at all (no dashboard, no LED)
SSID, PASSWORD = "SmartFan", "smartfan123"
AUTO_START = True
VERBOSE = True

# --- sensor ---
PING_PERIOD_MS = 40          # one ping every 40 ms (25/s), same pace whether or not something's there
ECHO_TIMEOUT_US = 20000      # ~3.4 m. The RCWL answers ~299 cm when it sees nothing
WINDOW = 5                   # pings kept for the rolling median
BLIND_CM = 21                # RCWL reports ~20.2 when something is closer than this
MAX_CM = 70                  # farther than this = "too far" (keep it shorter than your room)
NEAR_GUESS_CM = 25           # target vanished and the last real reading was this close -> "too close"

# --- fan speed ---
MIN_PCT = 20                 # speed at BLIND_CM, rising to 100 % at MAX_CM
CLOSE_PCT = 20               # speed while "too close"
FAR_PCT = None               # speed while "too far": None = keep the last speed
KICK_MS = 150                # full-power burst so the motor starts from rest
SMOOTH = 0.3                 # 0..1, how fast speed follows distance (lower = smoother)
GRACE_MS = 800               # lock survives this long with zero real echoes (clothes miss a lot)
FAR_HOLD_MS = 0              # "too far" -> straight back to scan (raise to linger a bit)
CLOSE_HOLD_MS = 1500         # "too close" with echoes gone: wait this long before scanning

# --- servo / scan ---
MIN_ANGLE, MAX_ANGLE, HOME = 20, 130, 78   # measured on the real fan: 78 = facing straight ahead
STEP = 3                     # degrees per scan step
SETTLE_MS = 60               # wait after each step before trusting pings
SCAN_PINGS = 3               # fresh pings per scan step
SCAN_MIN_HITS = 1            # real echoes needed out of SCAN_PINGS to count as a hit (2 = stricter)
LOCK_STYLE = "first"         # "first": lock where it first sees you (no rewind)
                             # "center": keep sweeping, then aim at the middle of where it saw you
                             #           (only makes sense once the sensor turns WITH the neck)
LEAD_DEG = 0                 # "first" only: nudge the aim this far past the first hit (wide-beam fix)
SERVO_MIN_US, SERVO_MAX_US = 500, 2500
ANGLE_OFFSET = 0
UNLOCK_IGNORE_MS = 2000      # dashboard "Unlock": sweep on and ignore the sensor this long
RELAX_ON_LOCK = True         # cut servo power once aimed: a stalled servo that keeps pushing overheats
APPROACH_DEG = 4             # always finish an aim moving the SAME way (upward) -> repeatable stop point
# ===================================================================

state = {"running": AUTO_START, "mode": "starting", "angle": None,
         "lock": None, "d": None, "speed": 0, "rescan": False, "skipping": False}
class _NoLed:                  # stand-in when Wi-Fi is off: the W's LED lives on the Wi-Fi chip
    def value(self, v=None): pass
    def on(self): pass
    def off(self): pass
led = Pin("LED", Pin.OUT) if USE_WIFI else _NoLed()   # ON only in range mode
ignore_until = time.ticks_ms()   # scan ignores hits until this time (set by Unlock)

def ignoring():
    return time.ticks_diff(ignore_until, time.ticks_ms()) > 0

def set_mode(m):
    if state["mode"] != m:
        print("MODE ->", m)
        state["mode"] = m
    led.value(1 if m in ("too close", "too far") else 0)

def median(v):
    v = sorted(v)
    return v[len(v) // 2]

# ---------------- ultrasonic (background) ----------------
trig = Pin(TRIG_PIN, Pin.OUT, value=0)
echo = Pin(ECHO_PIN, Pin.IN)
readings = []                # last WINDOW results: cm, or None for no echo
seq = 0                      # counts completed pings

def ping_cm():
    if echo.value():                      # sensor still busy with the last ping:
        return "busy"                     # don't trigger, or we'd time a leftover pulse
    trig.value(1); time.sleep_us(20); trig.value(0)
    t = time_pulse_us(echo, 1, ECHO_TIMEOUT_US)
    return None if t < 0 else t * 0.0343 / 2

async def sensor_task():
    global seq
    while True:
        t0 = time.ticks_ms()
        r = ping_cm()
        if r != "busy":
            readings.append(r)
            if len(readings) > WINDOW:
                readings.pop(0)
            seq += 1
        spent = time.ticks_diff(time.ticks_ms(), t0)
        await asyncio.sleep_ms(max(5, PING_PERIOD_MS - spent))

def classify(window, need=1):
    """-> (kind, cm). kind: 'in' (usable target), 'close' (inside blind zone), or 'gone'.
    'gone' = fewer than `need` real echoes (silence and the RCWL's ~299 cm "nothing" don't count).
    Clothes reflect weakly, so ONE real echo is enough: misses are common, fake echoes are rare."""
    vals = [x for x in window if x is not None and x <= MAX_CM]
    if len(vals) < max(1, need):
        far = [x for x in window if x is not None]
        return "gone", (round(median(far), 1) if far else None)
    d = round(median(vals), 1)
    return ("close" if d <= BLIND_CM else "in"), d

async def fresh(n):
    """Wait for n pings that happened entirely after now (+ settle time)."""
    await asyncio.sleep_ms(SETTLE_MS)
    s0, t0 = seq, time.ticks_ms()
    while seq - s0 < n:
        if time.ticks_diff(time.ticks_ms(), t0) > 500:   # sensor stuck/unplugged: don't hang
            print("sensor not answering - check RCWL wiring")
            return []
        await asyncio.sleep_ms(5)
    return readings[-n:]

# ---------------- servo ----------------
servo = PWM(Pin(SERVO_PIN)); servo.freq(50)
servo2 = None
if SERVO2_PIN is not None:
    servo2 = PWM(Pin(SERVO2_PIN)); servo2.freq(50)
angle_now = None

def servo_write(a):
    global angle_now
    a = max(0, min(180, int(a)))
    us = SERVO_MIN_US + (SERVO_MAX_US - SERVO_MIN_US) * a / 180
    duty = int(us * 65535 / 20000)
    servo.duty_u16(duty)
    if servo2:
        servo2.duty_u16(duty)
    angle_now = a
    state["angle"] = a

def servo_relax():
    servo.duty_u16(0)
    if servo2:
        servo2.duty_u16(0)

async def servo_aim(target):
    """Aim moves (home, lock) always end with a short upward move, so gear slack and
    friction leave the same small error every time instead of a different one per direction."""
    target = int(target)
    if APPROACH_DEG and angle_now is not None and angle_now > target:
        await servo_glide(max(0, target - APPROACH_DEG))
    await servo_glide(target)

async def servo_glide(target, ms_per_deg=15):
    target = int(target)
    if angle_now is None:
        servo_write(target); await asyncio.sleep_ms(500); return
    a = angle_now
    while a != target:
        a += 1 if target > a else -1
        servo_write(a)
        await asyncio.sleep_ms(ms_per_deg)

# ---------------- motor ----------------
motor = PWM(Pin(MOTOR_PIN)); motor.freq(MOTOR_PWM_HZ); motor.duty_u16(0)
if DRIVER == "l298":
    Pin(L298_IN1, Pin.OUT, value=1); Pin(L298_IN2, Pin.OUT, value=0)
motor_pct = 0

def motor_set(pct):
    global motor_pct
    pct = max(0, min(100, pct))
    motor.duty_u16(int(pct * 65535 / 100))
    motor_pct = pct
    state["speed"] = round(pct)

async def motor_to(pct):
    if motor_pct == 0 and pct > 0:
        motor_set(100); await asyncio.sleep_ms(KICK_MS)
    motor_set(pct)

def speed_for(d):
    d = min(max(d, BLIND_CM), MAX_CM)
    return MIN_PCT + (d - BLIND_CM) / (MAX_CM - BLIND_CM) * (100 - MIN_PCT)

# ---------------- SCAN mode ----------------
scan_dir = 1

async def scan():
    """Sweep until a target arc is found; return the angle at its middle (None if stopped)."""
    global scan_dir
    a = angle_now if angle_now is not None else HOME
    arc_start = None
    last_hit = 0
    gap = 0
    while state["running"] and not state["rescan"]:
        await servo_glide(a, ms_per_deg=12)   # 1-degree sub-steps: smoother than a 3-degree jump
        kind, d = classify(await fresh(SCAN_PINGS), SCAN_MIN_HITS)
        state["d"] = d
        hit = kind in ("in", "close")
        skip = hit and ignoring()
        if skip:
            hit = False                   # manual unlock: sweep past whatever is here
        state["skipping"] = ignoring()
        if VERBOSE:
            print("scan %3d deg  %s" % (a, ("%.1f cm (ignored)" % d) if skip else
                                        ("%.1f cm" % d) if hit else "-"))
        if hit and LOCK_STYLE == "first":
            return max(MIN_ANGLE, min(MAX_ANGLE, a + LEAD_DEG * scan_dir))
        if hit:
            if arc_start is None:
                arc_start = a
            last_hit, gap = a, 0
        elif arc_start is not None:
            gap += 1
            if gap >= 2:                      # 2 empty steps in a row = end of the target
                return round((arc_start + last_hit) / 2)
        nxt = a + STEP * scan_dir
        if nxt > MAX_ANGLE or nxt < MIN_ANGLE:
            if arc_start is not None:
                return round((arc_start + last_hit) / 2)
            scan_dir = -scan_dir
            nxt = a + STEP * scan_dir
        a = nxt
    return None

# ---------------- LOCK + range modes ----------------
async def follow():
    """lock + range modes. Returns when it's time to scan again."""
    last_seen = time.ticks_ms()           # last time a real target was in front
    last_d = None
    range_kind = None                     # "too close"/"too far", decided once per dropout
    last_print = 0
    while state["running"] and not state["rescan"]:
        kind, d = classify(readings)
        state["d"] = d
        now = time.ticks_ms()
        if kind == "in":
            last_seen, last_d, range_kind = now, d, None
            set_mode("lock")
            target = speed_for(d)
            await motor_to(target if motor_pct == 0 else motor_pct + SMOOTH * (target - motor_pct))
        elif kind == "close":
            last_seen, last_d, range_kind = now, d, None
            set_mode("too close")
            await motor_to(CLOSE_PCT)
        else:                             # gone
            away = time.ticks_diff(now, last_seen)
            if away > GRACE_MS:           # short dropouts change nothing
                if range_kind is None:
                    near = last_d is not None and last_d <= NEAR_GUESS_CM
                    range_kind = "too close" if near else "too far"
                hold = CLOSE_HOLD_MS if range_kind == "too close" else FAR_HOLD_MS
                if away > GRACE_MS + hold:
                    print("%s -> scan" % range_kind)
                    return
                set_mode(range_kind)
                if range_kind == "too close":
                    await motor_to(CLOSE_PCT)
                elif FAR_PCT is not None:
                    await motor_to(FAR_PCT)
        if VERBOSE and time.ticks_diff(now, last_print) > 300:
            last_print = now
            print("%-9s %3d deg  %s  speed %d %%" % (state["mode"], state["lock"],
                  "-" if d is None else "%.1f cm" % d, motor_pct))
        await asyncio.sleep_ms(40)

async def control_task():
    await servo_aim(HOME)
    while True:
        if not state["running"]:
            motor_set(0); set_mode("stopped")
            await asyncio.sleep_ms(200)
            continue
        state.update(lock=None, rescan=False)
        motor_set(0); set_mode("scan")
        lock = await scan()
        if lock is None:
            continue
        lock = max(0, min(180, lock + ANGLE_OFFSET))
        state["lock"] = lock
        print("LOCKED at", lock, "deg")
        set_mode("lock")
        await servo_aim(lock)             # "first": already there (only LEAD_DEG/OFFSET move it)
        if RELAX_ON_LOCK:
            await asyncio.sleep_ms(80)    # finish the last step, then cut the signal
            servo_relax()
        await follow()
        motor_set(0)

# ---------------- web dashboard ----------------
PAGE = """<!doctype html><html><head><meta name=viewport content="width=device-width,initial-scale=1">
<title>Smart Fan</title><style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:20px;text-align:center}
.m{font-size:24px;font-weight:700;margin:8px 0 18px;color:#9cf}.g{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.c{background:#222;border-radius:12px;padding:12px}.c b{display:block;font-size:30px;margin-top:4px}
.bar{height:14px;background:#333;border-radius:7px;margin:18px 0;overflow:hidden}
#sp{height:100%;width:0;background:#2a7;transition:width .3s}
button{font-size:20px;padding:14px 0;width:48%;border:0;border-radius:12px;color:#fff;margin-top:8px}
</style></head><body><h2>Smart Fan</h2><div class=m id=mode>connecting...</div>
<div class=g><div class=c>Distance<b id=d>--</b></div><div class=c>Fan speed<b id=s>--</b></div>
<div class=c>Neck angle<b id=a>--</b></div><div class=c>Locked at<b id=l>--</b></div></div>
<div class=bar><div id=sp></div></div>
<button id=go style="background:#2a7" onclick="fetch('/toggle')">Start/Stop</button>
<button id=ul style="background:#557" onclick="fetch('/unlock')">Unlock</button>
<script>
const $=i=>document.getElementById(i);
const col={'scan':'#9cf','lock':'#4d8','too close':'#fb4','too far':'#fb4','stopped':'#888'};
async function t(){try{const j=await (await fetch('/data')).json();
$('mode').textContent=j.mode.toUpperCase()+(j.skipping?' (UNLOCKED)':'');$('ul').style.background=j.skipping?'#b6f':'#557';$('mode').style.color=col[j.mode]||'#9cf';
$('d').textContent=j.d===null?'--':j.d+' cm';
$('s').textContent=j.speed+' %';$('sp').style.width=j.speed+'%';
$('a').textContent=j.angle===null?'--':j.angle+'\\u00b0';$('l').textContent=j.lock===null?'--':j.lock+'\\u00b0';
$('go').textContent=j.running?'Stop':'Start';$('go').style.background=j.running?'#a33':'#2a7';}
catch(e){$('mode').textContent='lost connection';$('mode').style.color='#888';}}
setInterval(t,300);t();
</script></body></html>"""

async def handle(reader, writer):
    global ignore_until
    try:
        parts = (await reader.readline()).split()
        path = parts[1] if len(parts) > 1 else b"/"
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        if path == b"/toggle":
            state["running"] = not state["running"]
            print("web:", "START" if state["running"] else "STOP")
            body, ctype = "ok", "text/plain"
        elif path in (b"/unlock", b"/rescan"):
            ignore_until = time.ticks_add(time.ticks_ms(), UNLOCK_IGNORE_MS)
            state["rescan"] = True        # leave lock/range mode right now
            print("web: UNLOCK - ignoring sensor for %d ms" % UNLOCK_IGNORE_MS)
            body, ctype = "ok", "text/plain"
        elif path == b"/data":
            body, ctype = json.dumps(state), "application/json"
        else:
            body, ctype = PAGE, "text/html"
        writer.write("HTTP/1.0 200 OK\r\nContent-Type: %s\r\nCache-Control: no-store\r\n\r\n" % ctype)
        writer.write(body)
        await writer.drain()
    except Exception as e:
        print("http error:", e)
    finally:
        writer.close()
        await writer.wait_closed()

async def main():
    motor_set(0); led.off()
    if USE_WIFI:
        ap = network.WLAN(network.AP_IF)
        ap.config(ssid=SSID, password=PASSWORD)
        ap.active(True)
        while not ap.active():
            await asyncio.sleep_ms(100)
        print("Wi-Fi up:", SSID, "-> http://%s" % ap.ifconfig()[0])
    else:
        print("Wi-Fi OFF: running without dashboard (Stop/Start only from VS Code)")
    asyncio.create_task(sensor_task())
    asyncio.create_task(control_task())
    if USE_WIFI:
        await asyncio.start_server(handle, "0.0.0.0", 80)
    while True:
        await asyncio.sleep(60)

try:
    asyncio.run(main())
finally:
    motor.duty_u16(0)       # whatever happens (Stop button, crash), the fan stops
    led.off()
    servo.deinit()
    if servo2:
        servo2.deinit()
