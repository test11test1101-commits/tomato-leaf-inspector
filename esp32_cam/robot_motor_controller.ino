/*
 * TomatoBot Motor Controller (ESP32 + L298N Motor Driver)
 *
 * Polls /api/robot-cmd from your Python/Render server:
 * - Short tap ("step"): moves 1 step (250 ms at medium speed) and stops.
 * - Long press ("hold"): runs continuously at full speed until released.
 */

#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>

// ===== 1. Wi-Fi (Same 2.4 GHz Hotspot) =====
const char* WIFI_SSID = "TECNO SPARK 30C";
const char* WIFI_PASS = "connectko";

// ===== 2. Server Robot Command Endpoint =====
// Local Windows/Linux PC example:
const char* ROBOT_CMD_URL = "http://10.41.239.149:9090/api/robot-cmd";
// Or Render (HTTPS):
// const char* ROBOT_CMD_URL = "https://tomato-leaf-inspector.onrender.com/api/robot-cmd";

// ===== 3. L298N Motor Driver Pins =====
#define ENA_PIN 25
#define IN1_PIN 26
#define IN2_PIN 27
#define IN3_PIN 14
#define IN4_PIN 12
#define ENB_PIN 13

const unsigned long POLL_MS = 150;
const unsigned long STEP_DURATION_MS = 250;
unsigned long lastPollTime = 0;
long lastHandledSeq = -1;

void stopMotors() {
  analogWrite(ENA_PIN, 0);
  analogWrite(ENB_PIN, 0);
  digitalWrite(IN1_PIN, LOW);
  digitalWrite(IN2_PIN, LOW);
  digitalWrite(IN3_PIN, LOW);
  digitalWrite(IN4_PIN, LOW);
}

void driveMotors(const String& dir, int speed) {
  speed = constrain(speed, 0, 255);
  analogWrite(ENA_PIN, speed);
  analogWrite(ENB_PIN, speed);

  if (dir == "forward") {
    digitalWrite(IN1_PIN, HIGH); digitalWrite(IN2_PIN, LOW);
    digitalWrite(IN3_PIN, HIGH); digitalWrite(IN4_PIN, LOW);
  } else if (dir == "backward") {
    digitalWrite(IN1_PIN, LOW); digitalWrite(IN2_PIN, HIGH);
    digitalWrite(IN3_PIN, LOW); digitalWrite(IN4_PIN, HIGH);
  } else if (dir == "left") {
    digitalWrite(IN1_PIN, LOW); digitalWrite(IN2_PIN, HIGH);
    digitalWrite(IN3_PIN, HIGH); digitalWrite(IN4_PIN, LOW);
  } else if (dir == "right") {
    digitalWrite(IN1_PIN, HIGH); digitalWrite(IN2_PIN, LOW);
    digitalWrite(IN3_PIN, LOW); digitalWrite(IN4_PIN, HIGH);
  } else {
    stopMotors();
  }
}

String extractJsonString(const String& json, const char* key) {
  String pattern = String("\"") + key + "\": \"";
  int start = json.indexOf(pattern);
  if (start < 0) {
    pattern = String("\"") + key + "\":\"";
    start = json.indexOf(pattern);
  }
  if (start < 0) return "";
  start += pattern.length();
  int end = json.indexOf("\"", start);
  return (end > start) ? json.substring(start, end) : "";
}

long extractJsonInt(const String& json, const char* key, long fallback) {
  String pattern = String("\"") + key + "\":";
  int start = json.indexOf(pattern);
  if (start < 0) return fallback;
  start += pattern.length();
  while (start < (int)json.length() && json[start] == ' ') start++;
  int end = start;
  while (end < (int)json.length() && isDigit(json[end])) end++;
  return (end > start) ? json.substring(start, end).toInt() : fallback;
}

void pollRobotCommand() {
  if (WiFi.status() != WL_CONNECTED) return;

  HTTPClient http;
  bool isHttps = String(ROBOT_CMD_URL).startsWith("https://");
  int code = -1;
  String body = "";

  if (isHttps) {
    WiFiClientSecure sc;
    sc.setInsecure();
    http.begin(sc, ROBOT_CMD_URL);
    http.setTimeout(3000);
    code = http.GET();
    if (code == 200) body = http.getString();
    http.end();
  } else {
    WiFiClient pc;
    http.begin(pc, ROBOT_CMD_URL);
    http.setTimeout(3000);
    code = http.GET();
    if (code == 200) body = http.getString();
    http.end();
  }

  if (code != 200) return;

  String dir = extractJsonString(body, "dir");
  String mode = extractJsonString(body, "mode");
  int speed = (int)extractJsonInt(body, "speed", 150);
  long seq = extractJsonInt(body, "seq", -1);

  if (dir == "stop" || mode == "stop" || dir.length() == 0) {
    stopMotors();
    return;
  }

  if (mode == "step") {
    if (seq != lastHandledSeq) {
      lastHandledSeq = seq;
      driveMotors(dir, speed);
      delay(STEP_DURATION_MS);
      stopMotors();
    }
  } else if (mode == "hold") {
    lastHandledSeq = seq;
    driveMotors(dir, speed);
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(ENA_PIN, OUTPUT);
  pinMode(IN1_PIN, OUTPUT);
  pinMode(IN2_PIN, OUTPUT);
  pinMode(IN3_PIN, OUTPUT);
  pinMode(IN4_PIN, OUTPUT);
  pinMode(ENB_PIN, OUTPUT);
  stopMotors();

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting to Wi-Fi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nConnected! IP: %s\n", WiFi.localIP().toString().c_str());
}

void loop() {
  if (millis() - lastPollTime >= POLL_MS) {
    pollRobotCommand();
    lastPollTime = millis();
  }
  delay(10);
}
