/*
 * ESP32-CAM Tomato Leaf Capture & Wi-Fi Uploader
 * Board: AI-Thinker ESP32-CAM (Arduino IDE + C++)
 *
 * 1. Connects to your 2.4 GHz smartphone hotspot.
 * 2. Captures a JPEG photo of a tomato leaf (on trigger button press or interval).
 * 3. Sends the JPEG via HTTP/HTTPS POST to your Python/Render server (/api/esp32-upload).
 */

#include "esp_camera.h"
#include "soc/soc.h"
#include "soc/rtc_cntl_reg.h"
#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>

// ===== 1. Wi-Fi (Smartphone Hotspot - must be 2.4 GHz) =====
const char* WIFI_SSID = "TECNO SPARK 30C";
const char* WIFI_PASS = "connectko";

// ===== 2. Server Upload, LED & Robot Control Endpoints =====
// For Render (HTTPS):
const char* SERVER_URL = "https://tomato-leaf-inspector.onrender.com/api/esp32-upload";
const char* LED_STATUS_URL = "https://tomato-leaf-inspector.onrender.com/api/esp32-led";
const char* PREVIEW_URL = "https://tomato-leaf-inspector.onrender.com/api/esp32-preview";
const char* ROBOT_CMD_URL = "https://tomato-leaf-inspector.onrender.com/api/robot-cmd";
// For local laptop/PC testing (HTTP), replace with your PC's hotspot IP:
// const char* SERVER_URL = "http://10.41.239.149:9090/api/esp32-upload";
// const char* LED_STATUS_URL = "http://10.41.239.149:9090/api/esp32-led";
// const char* PREVIEW_URL = "http://10.41.239.149:9090/api/esp32-preview";
// const char* ROBOT_CMD_URL = "http://10.41.239.149:9090/api/robot-cmd";

// ===== 3. Capture, LED & Motor Driver (L298N) Pins =====
// Matches Makerlab ESP32-CAM-V0.3 header: 5V, GND, 12, 13, 14, 15, 33, 2
#define FLASH_LED_PIN 4
#define ENA_PIN 12   // L298N EN_A (or EN_B)
#define IN1_PIN 13   // L298N pin 1 (or 4)
#define IN2_PIN 14   // L298N pin 2 (or 3)
#define IN3_PIN 15   // L298N pin 3 (or 2)
#define IN4_PIN 33   // L298N pin 4 (or 1)
#define ENB_PIN 2    // L298N EN_B (or EN_A)

#define USE_FLASH_ON_CAPTURE false
const unsigned long AUTO_CAPTURE_MS = 0;      // 0 = capture only when Capture button is clicked
const unsigned long LED_POLL_MS = 1500;       // Poll web Capture, Live Preview & LED every 1.5s
const unsigned long ROBOT_POLL_MS = 180;      // Poll Robot D-Pad / WASD controller every 180ms
const unsigned long STEP_DURATION_MS = 250;   // 1-tap step duration
unsigned long lastCaptureTime = 0;
unsigned long lastLedPollTime = 0;
unsigned long lastRobotPollTime = 0;
long lastHandledSeq = -1;
bool webLedOn = false;
bool previewActive = false;

// AI-Thinker ESP32-CAM Pinout
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

bool initCamera() {
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 10000000;  // 10 MHz reduces horizontal interference lines
  config.pixel_format = PIXFORMAT_JPEG;
  config.fb_count = 1;

  if (psramFound()) {
    config.frame_size = FRAMESIZE_XGA;   // Allocate PSRAM buffer up to 1024x768 for sharp captures
    config.jpeg_quality = 10;            // Lower number = clearer JPEG
    config.fb_location = CAMERA_FB_IN_PSRAM;
  } else {
    config.frame_size = FRAMESIZE_VGA;   // 640x480
    config.jpeg_quality = 12;
    config.fb_location = CAMERA_FB_IN_DRAM;
  }

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("Camera init failed: 0x%x\n", err);
    return false;
  }

  // Tune OV2640 sensor: reduce horizontal lines/noise (180-deg flip handled in web UI)
  sensor_t* s = esp_camera_sensor_get();
  if (s) {
    if (psramFound()) {
      s->set_framesize(s, FRAMESIZE_SVGA);  // Default to fast 800x600 for live preview
    }
    s->set_vflip(s, 0);
    s->set_hmirror(s, 0);
    s->set_brightness(s, 0);
    s->set_contrast(s, 1);
    s->set_saturation(s, 1);
    s->set_whitebal(s, 1);
    s->set_awb_gain(s, 1);
    s->set_wb_mode(s, 0);
    s->set_exposure_ctrl(s, 1);
    s->set_aec2(s, 1);
    s->set_ae_level(s, 0);
    s->set_gain_ctrl(s, 1);
    s->set_gainceiling(s, (gainceiling_t)1);  // Limit ISO gain to reduce horizontal noise
    s->set_bpc(s, 1);
    s->set_wpc(s, 1);
  }

  // Warm-up frames so auto-exposure and white balance stabilize
  for (int i = 0; i < 4; i++) {
    camera_fb_t* warmup = esp_camera_fb_get();
    if (warmup) esp_camera_fb_return(warmup);
    delay(100);
  }
  return true;
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting to hotspot");
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nConnected! IP: %s\n", WiFi.localIP().toString().c_str());
}

void postJpegToUrl(const char* url, uint8_t* buf, size_t len, int timeoutMs, bool logResult) {
  HTTPClient http;
  bool isHttps = String(url).startsWith("https://");

  if (isHttps) {
    WiFiClientSecure* secureClient = new WiFiClientSecure();
    secureClient->setInsecure();
    http.begin(*secureClient, url);
    http.addHeader("Content-Type", "image/jpeg");
    http.setTimeout(timeoutMs);
    int httpCode = http.POST(buf, len);
    if (logResult) {
      if (httpCode > 0) {
        Serial.printf("Server HTTP %d: %s\n", httpCode, http.getString().c_str());
      } else {
        Serial.printf("Upload failed: %s\n", http.errorToString(httpCode).c_str());
      }
    }
    http.end();
    delete secureClient;
  } else {
    WiFiClient plainClient;
    http.begin(plainClient, url);
    http.addHeader("Content-Type", "image/jpeg");
    http.setTimeout(timeoutMs);
    int httpCode = http.POST(buf, len);
    if (logResult) {
      if (httpCode > 0) {
        Serial.printf("Server HTTP %d: %s\n", httpCode, http.getString().c_str());
      } else {
        Serial.printf("Upload failed: %s\n", http.errorToString(httpCode).c_str());
      }
    }
    http.end();
  }
}

void sendPreviewFrame() {
  if (WiFi.status() != WL_CONNECTED) return;
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) return;

  size_t len = fb->len;
  uint8_t* imgCopy = (uint8_t*)ps_malloc(len);
  if (!imgCopy) imgCopy = (uint8_t*)malloc(len);
  if (!imgCopy) {
    esp_camera_fb_return(fb);
    return;
  }
  memcpy(imgCopy, fb->buf, len);
  esp_camera_fb_return(fb);

  postJpegToUrl(PREVIEW_URL, imgCopy, len, 6000, false);
  free(imgCopy);
}

void syncLedFromServer() {
  if (WiFi.status() != WL_CONNECTED) return;

  HTTPClient http;
  bool isHttps = String(LED_STATUS_URL).startsWith("https://");
  int code = -1;
  String body = "";

  if (isHttps) {
    WiFiClientSecure* sc = new WiFiClientSecure();
    sc->setInsecure();
    http.begin(*sc, LED_STATUS_URL);
    http.setTimeout(5000);
    code = http.GET();
    if (code == 200) body = http.getString();
    http.end();
    delete sc;
  } else {
    WiFiClient pc;
    http.begin(pc, LED_STATUS_URL);
    http.setTimeout(5000);
    code = http.GET();
    if (code == 200) body = http.getString();
    http.end();
  }

  if (code == 200) {
    bool nextLed = (body.indexOf("\"led\": true") >= 0) || (body.indexOf("\"led\":true") >= 0);
    if (nextLed != webLedOn) {
      webLedOn = nextLed;
      digitalWrite(FLASH_LED_PIN, webLedOn ? HIGH : LOW);
      Serial.printf("LED switched %s from web UI\n", webLedOn ? "ON" : "OFF");
    }

    previewActive = (body.indexOf("\"preview\": true") >= 0) || (body.indexOf("\"preview\":true") >= 0);

    bool shouldCapture = (body.indexOf("\"capture\": true") >= 0) || (body.indexOf("\"capture\":true") >= 0);
    if (shouldCapture) {
      Serial.println("Capture button clicked from web UI!");
      captureAndSend();
    } else if (previewActive) {
      sendPreviewFrame();
    }
  }
}

void captureAndSend() {
  if (WiFi.status() != WL_CONNECTED) {
    connectWiFi();
  }

  sensor_t* s = esp_camera_sensor_get();
  bool switchedToXga = false;
  if (s && psramFound()) {
    s->set_framesize(s, FRAMESIZE_XGA);  // 1024x768 sharp capture
    switchedToXga = true;
  }

  if (USE_FLASH_ON_CAPTURE && !webLedOn) {
    digitalWrite(FLASH_LED_PIN, HIGH);
    delay(250);
  }

  // Flush 2 buffered frames so XGA exposure matches current lighting
  for (int i = 0; i < 2; i++) {
    camera_fb_t* stale = esp_camera_fb_get();
    if (stale) esp_camera_fb_return(stale);
    delay(60);
  }

  camera_fb_t* fb = esp_camera_fb_get();

  if (USE_FLASH_ON_CAPTURE && !webLedOn) {
    digitalWrite(FLASH_LED_PIN, LOW);
  }

  if (switchedToXga && s) {
    s->set_framesize(s, FRAMESIZE_SVGA);  // Restore fast 800x600 for live preview
  }

  if (!fb) {
    Serial.println("Camera capture failed!");
    return;
  }

  // Copy to PSRAM/heap and return frame buffer immediately so TLS has clean memory
  size_t len = fb->len;
  uint8_t* imgCopy = (uint8_t*)ps_malloc(len);
  if (!imgCopy) imgCopy = (uint8_t*)malloc(len);
  if (!imgCopy) {
    Serial.println("Out of memory copying frame!");
    esp_camera_fb_return(fb);
    return;
  }
  memcpy(imgCopy, fb->buf, len);
  esp_camera_fb_return(fb);

  Serial.printf("Captured %u bytes (free heap: %u), uploading...\n", len, ESP.getFreeHeap());
  postJpegToUrl(SERVER_URL, imgCopy, len, 30000, true);
  free(imgCopy);
}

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
    digitalWrite(IN1_PIN, LOW); digitalWrite(IN2_PIN, HIGH);
    digitalWrite(IN3_PIN, LOW); digitalWrite(IN4_PIN, HIGH);
  } else if (dir == "backward") {
    digitalWrite(IN1_PIN, HIGH); digitalWrite(IN2_PIN, LOW);
    digitalWrite(IN3_PIN, HIGH); digitalWrite(IN4_PIN, LOW);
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
    WiFiClientSecure* sc = new WiFiClientSecure();
    sc->setInsecure();
    http.begin(*sc, ROBOT_CMD_URL);
    http.setTimeout(3000);
    code = http.GET();
    if (code == 200) body = http.getString();
    http.end();
    delete sc;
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
      Serial.printf("Robot STEP: dir=%s speed=%d\n", dir.c_str(), speed);
      driveMotors(dir, speed);
      delay(STEP_DURATION_MS);
      stopMotors();
    }
  } else if (mode == "hold") {
    lastHandledSeq = seq;
    Serial.printf("Robot HOLD: dir=%s speed=%d\n", dir.c_str(), speed);
    driveMotors(dir, speed);
  }
}

void setup() {
  WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);  // Prevent brownout resets during Wi-Fi TX
  Serial.begin(115200);
  pinMode(FLASH_LED_PIN, OUTPUT);
  digitalWrite(FLASH_LED_PIN, LOW);

  pinMode(ENA_PIN, OUTPUT);
  pinMode(ENB_PIN, OUTPUT);
  pinMode(IN1_PIN, OUTPUT);
  pinMode(IN2_PIN, OUTPUT);
  pinMode(IN3_PIN, OUTPUT);
  pinMode(IN4_PIN, OUTPUT);
  stopMotors();

  if (!initCamera()) {
    Serial.println("Halting due to camera error.");
    while (true) delay(1000);
  }

  connectWiFi();
  syncLedFromServer();
  lastCaptureTime = millis();
  lastLedPollTime = millis();
  lastRobotPollTime = millis();
}

void loop() {
  if (millis() - lastRobotPollTime >= ROBOT_POLL_MS) {
    pollRobotCommand();
    lastRobotPollTime = millis();
  }

  if (millis() - lastLedPollTime >= LED_POLL_MS) {
    syncLedFromServer();
    lastLedPollTime = millis();
  }

  bool autoDue = (AUTO_CAPTURE_MS > 0) && (millis() - lastCaptureTime >= AUTO_CAPTURE_MS);
  if (autoDue) {
    captureAndSend();
    lastCaptureTime = millis();
  }
  delay(10);
}
