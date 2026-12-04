# Smart Fan v2

A desk fan that finds you and adjusts its own speed. A servo sweeps an ultrasonic sensor across the room. When it picks up a person it locks on and sets the fan speed by distance: slower when you're close, faster as you move away. It runs on a Raspberry Pi Pico 2 W in MicroPython, with a phone dashboard served over the Pico's own Wi-Fi.

Built for my Mechatronics course (Spring 2026), where I was electronics lead.

![Fan blade and grille](photos/fan-blade-and-grille.jpg)

## How it works

| Mode | What the fan does |
|---|---|
| **Scan** | The servo sweeps 20° to 130° in 3° steps with the motor off, pinging at every step. |
| **Lock** | Aims at the target and sets fan speed from distance: 20% at 21 cm, rising to 100% at 70 cm. |
| **Too close** | The target is inside the sensor's ~21 cm blind zone. The fan drops to 20% and the LED turns on. |
| **Too far** | The target moved past 70 cm. The motor shuts off and the fan goes back to scanning. |
| **Stopped** | Paused from the dashboard. |

## Hardware

- Raspberry Pi Pico 2 W
- RCWL ultrasonic distance sensor in a 3D-printed mount
- SG90 servo for the neck
- PMDC motor switched by a MOSFET with 1 kHz PWM (L298 driver also supported)
- 3D-printed blade, grille, stem and base

![Pico, servo and sensor wiring](photos/fan-pico-servo-wiring.jpg)

| Signal | Pico pin |
|---|---|
| Ultrasonic Trig / Echo | GP4 / GP5 |
| Servo | GP15 |
| Motor PWM (to MOSFET gate through 330 Ω) | GP16 |
| L298 IN1 / IN2 (optional) | GP17 / GP18 |

## Problems I had to solve

- **Noisy readings from clothing.** Fabric reflects ultrasound weakly, so a lot of pings miss. The sensor pings at a steady 25 times a second, the code takes the median of the last 5 readings, and a lock survives 800 ms of silence before it's dropped.
- **Motor wouldn't start at low speed.** It now gets a 150 ms full-power kick from rest, then eases to the target speed so it doesn't jump around.
- **Servo stopping in a slightly different spot each time.** Gear slack made the final angle depend on which way it came from. Every aim now finishes with a short move in the same direction, so it stops in the same place every time.
- **Servo overheating while locked.** It kept pushing against its load. Once the fan is aimed, the code cuts the servo signal.
- **Fail-safe stop.** If the program stops or crashes, the motor is switched off.

## Phone dashboard

The Pico creates its own Wi-Fi network. Connect to it and open `http://192.168.4.1` to see the mode, distance, fan speed and neck angle live. It also has buttons for Start/Stop and Unlock, which makes the fan ignore the current target and keep scanning.

![Base and motor wiring](photos/fan-base-motor-wiring.jpg)

## Running it

1. Flash MicroPython onto a Pico 2 W.
2. Copy `main.py` to the board.
3. Change the settings at the top of `main.py` (distances, speeds, servo angles, Wi-Fi on or off) to fit your build.
