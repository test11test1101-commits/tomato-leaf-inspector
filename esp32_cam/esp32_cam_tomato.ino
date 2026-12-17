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

// ===== 2. Server Upload & LED Control Endpoints =====
// For Render (HTTPS):
const char* SERVER_URL = "https://tomato-leaf-inspector.onrender.com/api/esp32-upload";
const char* LED_STATUS_URL = "https://tomato-leaf-inspector.onrender.com/api/esp32-led";
const char* PREVIEW_URL = "https://tomato-leaf-inspector.onrender.com/api/esp32-preview";
// For local laptop testing (HTTP), replace with your laptop's hotspot IP:
// const char* SERVER_URL = "http://192.168.43.100:9090/api/esp32-upload";
// const char* LED_STATUS_URL = "http://192.168.43.100:9090/api/esp32-led";
// const char* PREVIEW_URL = "http://192.168.43.100:9090/api/esp32-preview";

// ===== 3. Capture & LED Settings =====
// Connect a push button between GPIO 13 and GND (optional), or set AUTO_CAPTURE_MS > 0.
#define TRIGGER_PIN 13
#define FLASH_LED_PIN 4
#define USE_FLASH_ON_CAPTURE false  // true = flash briefly on capture even if web LED is OFF
const unsigned long AUTO_CAPTURE_MS = 0;      // 0 = capture only when Capture button is clicked (or GPIO 13 pressed)
const unsigned long LED_POLL_MS = 2000;       // Poll web Capture & LED buttons every 2s
unsigned long lastCaptureTime = 0;
unsigned long lastLedPollTime = 0;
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
    config.frame_size = FRAMESIZE_SVGA;  // 800x600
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

  if (USE_FLASH_ON_CAPTURE && !webLedOn) {
    digitalWrite(FLASH_LED_PIN, HIGH);
    delay(250);
  }

  // Flush 1 buffered frame so exposure matches current lighting
  camera_fb_t* stale = esp_camera_fb_get();
  if (stale) esp_camera_fb_return(stale);

  camera_fb_t* fb = esp_camera_fb_get();

  if (USE_FLASH_ON_CAPTURE && !webLedOn) {
    digitalWrite(FLASH_LED_PIN, LOW);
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

void setup() {
  WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);  // Prevent brownout resets during Wi-Fi TX
  Serial.begin(115200);
  pinMode(TRIGGER_PIN, INPUT_PULLUP);
  pinMode(FLASH_LED_PIN, OUTPUT);
  digitalWrite(FLASH_LED_PIN, LOW);

  if (!initCamera()) {
    Serial.println("Halting due to camera error.");
    while (true) delay(1000);
  }

  connectWiFi();
  syncLedFromServer();
  lastCaptureTime = millis();
  lastLedPollTime = millis();
}

void loop() {
  if (millis() - lastLedPollTime >= LED_POLL_MS) {
    syncLedFromServer();
    lastLedPollTime = millis();
  }

  bool buttonPressed = (digitalRead(TRIGGER_PIN) == LOW);
  bool autoDue = (AUTO_CAPTURE_MS > 0) && (millis() - lastCaptureTime >= AUTO_CAPTURE_MS);

  if (buttonPressed || autoDue) {
    captureAndSend();
    lastCaptureTime = millis();
    if (buttonPressed) delay(400);
  }
  delay(50);
}
