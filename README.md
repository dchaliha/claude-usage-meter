# Claude usage meter

A little physical desk gadget that shows my Claude Code usage in real time — session and weekly limits — on an Arduino with an LCD and an LED bar graph. No more typing `/usage` to see how close I am to running out.

```
┌────────────────┐
│Sess 42%   3:55 │   ← LCD: session %, time to reset, weekly %, days to reset
│Week 18% CLAUDE │
└────────────────┘
   ▓▓▓▓▓░░░░░░░    ← LED matrix: top 4 rows = session, bottom 4 = weekly
   ▓▓░░░░░░░░░░
```

## The story

I dug up some old Arduino parts and a breadboard that could barely fit my wires, and figured the most useful thing I could build with them was something to stop me from blowing through my Claude limits without noticing. So instead of typing `/usage` all the time, I get a glance-able meter sitting on my desk.

## How it works

Two pieces:

1. **`claude_usage_server.py`** — a tiny stdlib HTTP server that runs on your Mac. It reads your real Claude usage and serves it as JSON at `http://<your-mac-ip>:8754/usage`.
   - Pulls the **exact** numbers from claude.ai's internal usage API when a session cookie is available (the same percentages `/usage` shows in Claude Code).
   - Falls back to estimating from [`ccusage`](https://github.com/ryoppippi/ccusage) token counts if the cookie is missing or expired.
   - Caches results in a background thread so the Arduino's short HTTP polls never block.

2. **`claude_usage_meter/claude_usage_meter.ino`** — the Arduino sketch. It polls the server every 15s and renders session + weekly usage on a 1602 LCD and the onboard 12×8 LED matrix. Flashes a warning at 80%.

## Hardware

- Arduino UNO R4 WiFi (the LED matrix is onboard)
- 1602 LCD in 4-bit mode — pins `RS=12, E=11, D4=5, D5=4, D6=3, D7=2` (contrast via a resistor divider)

## Setup

**Server (on your Mac):**

```bash
python3 claude_usage_server.py          # starts on 0.0.0.0:8754
python3 claude_usage_server.py --once   # print the JSON once and exit
```

For exact numbers, drop your claude.ai `sessionKey` cookie into `~/.claude-session-key` and install `curl_cffi` (`pip install curl_cffi`). Without it, the server estimates from `ccusage` — calibrate the token limits with:

```bash
python3 claude_usage_server.py --calibrate <session%> <weekly%>
```

passing the percentages Claude Code's `/usage` shows right now, then paste the suggested limits into the top of the file.

**Arduino:**

Edit the three config lines at the top of the `.ino` — your WiFi SSID, WiFi password, and your Mac's LAN IP (`ipconfig getifaddr en0`) — then flash it.

Libraries: `WiFiS3`, `Arduino_LED_Matrix`, `ArduinoGraphics` (ship with the R4 board core) and `LiquidCrystal` (`arduino-cli lib install LiquidCrystal`).

## Notes

- Usage % is computed from **non-cache** tokens (input + output) so the meter tracks your real limit consumption instead of swinging with cache behavior.
- Token limits live in the Python server, not the sketch — so you calibrate with a server restart and never have to reflash.
