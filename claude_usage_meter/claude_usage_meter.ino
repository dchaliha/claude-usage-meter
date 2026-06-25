/*
 * claude_usage_meter.ino — Arduino UNO R4 WiFi
 *
 * Physical Claude Code usage meter. Polls claude_usage_server.py on your Mac
 * and shows session + weekly usage % on a 1602 LCD and the onboard 12x8 LED
 * matrix (top 4 rows = session bar, bottom 4 rows = weekly bar).
 *
 * Wiring (already done): 1602 LCD in 4-bit mode on digital pins
 *   RS=12, E=11, D4=5, D5=4, D6=3, D7=2   (contrast via resistor divider)
 *
 * Libraries: WiFiS3 + Arduino_LED_Matrix + ArduinoGraphics (with the board core),
 *   LiquidCrystal (arduino-cli lib install LiquidCrystal). ArduinoGraphics MUST be
 *   included before Arduino_LED_Matrix for the scrolling-text API.
 *
 * The token LIMITS live in the Python server, not here, so you calibrate with
 * a server restart and never reflash this sketch for calibration.
 */

#include "WiFiS3.h"
#include <LiquidCrystal.h>
#include "ArduinoGraphics.h"
#include "Arduino_LED_Matrix.h"

// ---------------------------------------------------------------------------
// EDIT THESE THREE LINES
// ---------------------------------------------------------------------------
char WIFI_SSID[] = "YOUR_WIFI_SSID";
char WIFI_PASS[] = "YOUR_WIFI_PASSWORD";
const char* HOST = "192.168.1.100";    // your Mac's LAN IP (ipconfig getifaddr en0)
// ---------------------------------------------------------------------------

const uint16_t PORT     = 8754;
const char*    PATH     = "/usage";
const unsigned long POLL_MS    = 15000;   // poll server every 15s
const unsigned long HTTP_TO_MS = 6000;    // per-request read timeout

LiquidCrystal lcd(12, 11, 5, 4, 3, 2);
ArduinoLEDMatrix matrix;

unsigned long lastPoll = 0;
int lastSession = -1, lastWeekly = -1;
int pollCount = 0;

const int ALERT_PCT   = 80;   // flash a warning at/above this %
const int INTRO_EVERY = 480;  // replay the "Dev" intro every N polls (480 x 15s = ~2 hours)

// ---- LED matrix: dual horizontal bar --------------------------------------
void drawBars(int sPct, int wPct) {
  uint8_t frame[8][12];
  int sLit = constrain((sPct * 12 + 50) / 100, 0, 12);  // rounded
  int wLit = constrain((wPct * 12 + 50) / 100, 0, 12);
  for (int r = 0; r < 8; r++)
    for (int c = 0; c < 12; c++)
      frame[r][c] = ((r < 4) ? (c < sLit) : (c < wLit)) ? 1 : 0;
  matrix.renderBitmap(frame, 8, 12);
}

void drawGlyph(const uint8_t g[8][12]) {
  uint8_t frame[8][12];                      // renderBitmap needs a non-const array
  for (int r = 0; r < 8; r++)
    for (int c = 0; c < 12; c++) frame[r][c] = g[r][c];
  matrix.renderBitmap(frame, 8, 12);
}

// "no link" glyph: a hollow box with a slash
const uint8_t GLYPH_ERR[8][12] = {
  {0,0,0,0,0,0,0,0,0,0,0,0},
  {0,1,1,1,1,1,1,1,1,1,1,0},
  {0,1,0,0,0,0,0,0,0,1,1,0},
  {0,1,0,0,0,0,0,1,1,0,1,0},
  {0,1,0,1,1,0,0,0,0,0,1,0},
  {0,1,1,0,0,0,0,0,0,0,1,0},
  {0,1,1,1,1,1,1,1,1,1,1,0},
  {0,0,0,0,0,0,0,0,0,0,0,0},
};

// ---- tiny helpers ----------------------------------------------------------
String padLeft(int v, int width) {
  String s = String(v);
  while ((int)s.length() < width) s = " " + s;
  return s;
}

// pull an integer value for "key" out of a JSON body (server-controlled format)
long jsonInt(const String& body, const char* key, long defVal) {
  String k = String("\"") + key + "\"";
  int i = body.indexOf(k);
  if (i < 0) return defVal;
  i += k.length();
  while (i < (int)body.length() && (body[i] == ':' || body[i] == ' ')) i++;
  bool neg = false;
  if (i < (int)body.length() && body[i] == '-') { neg = true; i++; }
  long v = 0; bool any = false;
  while (i < (int)body.length() && body[i] >= '0' && body[i] <= '9') {
    v = v * 10 + (body[i] - '0'); i++; any = true;
  }
  if (!any) return defVal;
  return neg ? -v : v;
}

// ---- LCD -------------------------------------------------------------------
void showLine(int row, const String& text) {
  String t = text;
  while (t.length() < 16) t += " ";
  if (t.length() > 16) t = t.substring(0, 16);
  lcd.setCursor(0, row);
  lcd.print(t);
}

void showUsage(int sPct, int wPct, long resetMin, long weeklyResetMin) {
  String tag = "";
  if (resetMin >= 0) {
    long h = resetMin / 60, m = resetMin % 60;
    String mm = padLeft((int)m, 2); mm.replace(" ", "0");   // "05" not " 5"
    tag = " " + String(h) + ":" + mm;                       // e.g. " 3:55"
  }
  if (weeklyResetMin >= 0) {
    long days = (weeklyResetMin + 720) / 1440;              // days to weekly reset, rounded
    tag += " " + String(days) + "d";                        // e.g. " 1d"
  }
  showLine(0, "Sess" + padLeft(sPct, 3) + "%" + tag);
  bool alert = (sPct >= ALERT_PCT || wPct >= ALERT_PCT);
  showLine(1, "Week" + padLeft(wPct, 3) + (alert ? "% >80%!" : "% CLAUDE"));
  drawBars(sPct, wPct);
}

// exclamation-mark glyph for the 80% alert
const uint8_t GLYPH_BANG[8][12] = {
  {0,0,0,0,0,1,1,0,0,0,0,0},
  {0,0,0,0,0,1,1,0,0,0,0,0},
  {0,0,0,0,0,1,1,0,0,0,0,0},
  {0,0,0,0,0,1,1,0,0,0,0,0},
  {0,0,0,0,0,1,1,0,0,0,0,0},
  {0,0,0,0,0,0,0,0,0,0,0,0},
  {0,0,0,0,0,1,1,0,0,0,0,0},
  {0,0,0,0,0,0,0,0,0,0,0,0},
};

// scroll a message across the LED matrix (ArduinoGraphics)
void scrollMessage(const char* msg) {
  matrix.beginDraw();
  matrix.stroke(0xFFFFFFFF);
  matrix.textScrollSpeed(70);
  matrix.textFont(Font_5x7);
  matrix.beginText(0, 1, 0xFFFFFF);
  matrix.print(msg);
  matrix.endText(SCROLL_LEFT);
  matrix.endDraw();
}

// "Dev" intro: a wipe-in/out sweep, then a scrolling greeting
void playIntro() {
  uint8_t f[8][12] = {0};
  for (int c = 0; c < 12; c++) {                 // wipe in from the left
    for (int r = 0; r < 8; r++) f[r][c] = 1;
    matrix.renderBitmap(f, 8, 12);
    delay(35);
  }
  for (int c = 0; c < 12; c++) {                 // wipe back out
    for (int r = 0; r < 8; r++) f[r][c] = 0;
    matrix.renderBitmap(f, 8, 12);
    delay(25);
  }
  showLine(0, "   Hello Dev!");
  showLine(1, "  Claude Meter");
  scrollMessage("  HELLO DEV  -  CLAUDE METER  ");
}

// 80% alert: blink the exclamation against a full-matrix flash
void flashAlert(int sPct, int wPct) {
  uint8_t full[8][12];
  for (int r = 0; r < 8; r++) for (int c = 0; c < 12; c++) full[r][c] = 1;
  for (int i = 0; i < 5; i++) {
    drawGlyph(GLYPH_BANG);             delay(150);
    matrix.renderBitmap(full, 8, 12);  delay(120);
  }
  drawBars(sPct, wPct);                // restore the bars
}

// ---- WiFi ------------------------------------------------------------------
void connectWiFi() {
  showLine(0, "Claude Usage");
  showLine(1, "WiFi connecting");
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 20000) {
    delay(400);
  }
  if (WiFi.status() == WL_CONNECTED) {
    IPAddress ip = WiFi.localIP();
    Serial.print("WiFi OK ip="); Serial.print(ip);
    Serial.print(" gw="); Serial.print(WiFi.gatewayIP());
    Serial.print(" rssi="); Serial.println(WiFi.RSSI());
    showLine(0, "WiFi OK");
    showLine(1, ip.toString());
    delay(1500);
  } else {
    Serial.print("WiFi FAILED status="); Serial.println(WiFi.status());
    showLine(0, "WiFi FAILED");
    showLine(1, "check SSID/pass");
    drawGlyph(GLYPH_ERR);
    delay(2000);
  }
}

// ---- HTTP fetch ------------------------------------------------------------
bool fetchUsage(String& body) {
  WiFiClient client;
  Serial.print("connecting "); Serial.print(HOST); Serial.print(":"); Serial.println(PORT);
  if (!client.connect(HOST, PORT)) { Serial.println("  connect() FAILED"); return false; }
  Serial.println("  connected, sending GET");
  client.print(String("GET ") + PATH + " HTTP/1.1\r\n" +
               "Host: " + HOST + "\r\n" +
               "User-Agent: claude-meter-r4\r\n" +
               "Connection: close\r\n\r\n");

  String resp;
  unsigned long start = millis();
  while (millis() - start < HTTP_TO_MS) {
    while (client.available()) { resp += (char)client.read(); start = millis(); }
    if (!client.connected() && !client.available()) break;
    delay(5);
  }
  client.stop();

  int sep = resp.indexOf("\r\n\r\n");
  Serial.print("  resp bytes="); Serial.println(resp.length());
  if (sep < 0) return false;
  body = resp.substring(sep + 4);
  return body.indexOf("\"ok\": true") >= 0 || body.indexOf("\"ok\":true") >= 0;
}

// ---- main ------------------------------------------------------------------
void setup() {
  Serial.begin(115200);
  lcd.begin(16, 2);
  matrix.begin();
  // brief self-test: light the whole matrix
  uint8_t full[8][12];
  for (int r = 0; r < 8; r++) for (int c = 0; c < 12; c++) full[r][c] = 1;
  matrix.renderBitmap(full, 8, 12);
  showLine(0, "Claude Usage");
  showLine(1, "Meter  v1");
  delay(800);
  connectWiFi();
  playIntro();                    // boot animation + "Hello Dev"
  lastPoll = millis() - POLL_MS;  // poll immediately
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    showLine(0, "WiFi lost");
    showLine(1, "reconnecting");
    drawGlyph(GLYPH_ERR);
    WiFi.disconnect();
    connectWiFi();
    lastPoll = millis() - POLL_MS;
  }

  if (millis() - lastPoll >= POLL_MS) {
    lastPoll = millis();
    Serial.print("ip="); Serial.print(WiFi.localIP());
    Serial.print(" gw="); Serial.print(WiFi.gatewayIP());
    Serial.print(" mask="); Serial.print(WiFi.subnetMask());
    Serial.print(" rssi="); Serial.println(WiFi.RSSI());
    String body;
    if (fetchUsage(body)) {
      int sPct = (int)jsonInt(body, "session_pct", 0);
      int wPct = (int)jsonInt(body, "weekly_pct", 0);
      long resetMin = jsonInt(body, "session_reset_minutes", -1);
      long weeklyResetMin = jsonInt(body, "weekly_reset_minutes", -1);
      lastSession = sPct; lastWeekly = wPct;
      showUsage(sPct, wPct, resetMin, weeklyResetMin);
      if (sPct >= ALERT_PCT || wPct >= ALERT_PCT) flashAlert(sPct, wPct);
      Serial.print("session="); Serial.print(sPct);
      Serial.print("% weekly="); Serial.print(wPct); Serial.println("%");
      if (++pollCount % INTRO_EVERY == 0) {
        playIntro();
        lastPoll = millis() - POLL_MS;   // re-poll now to restore the readout
      }
    } else {
      showLine(0, "server no link");
      showLine(1, String(HOST) + ":" + PORT);
      drawGlyph(GLYPH_ERR);
      Serial.println("fetch failed");
    }
  }

  delay(50);
}
