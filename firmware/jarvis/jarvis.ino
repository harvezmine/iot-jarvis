/*
  Jarvis — firmware asisten suara ESP32-S3 (N16R8) + INMP441 + MAX98357A

  Board package : esp32 by Espressif, versi 3.x (Arduino IDE 2.x)
  Board         : ESP32S3 Dev Module, PSRAM: "OPI PSRAM"
  Library luar  : tidak ada (I2S, Wi-Fi, TLS dari core)

  Alur satu giliran bicara:
    tekan tombol -> mulai rekam (PSRAM) + buka koneksi HTTPS ke server
    selama tombol ditahan -> audio 16 kHz dikirim bertahap (chunked) sambil merekam
    lepas tombol -> server: STT -> Claude -> TTS
    balasan PCM 24 kHz di-stream balik dan langsung diputar
    tekan tombol saat Jarvis bicara -> balasan dipotong, langsung rekam lagi

  Wiring (sesuai panduan):
    INMP441  : SCK=GPIO6  WS=GPIO5  SD=GPIO4  L/R=GND  VDD=3V3
    MAX98357A: BCLK=GPIO15 LRC=GPIO16 DIN=GPIO7  VIN=5V
    Tombol   : GPIO1 <-> GND
*/

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <strings.h>

#include "driver/i2s_std.h"
#include "esp_heap_caps.h"
#include "freertos/stream_buffer.h"

#if __has_include("config.h")
#include "config.h"
#else
#error "Salin config.example.h menjadi config.h, lalu isi WIFI_SSID, WIFI_PASS, SERVER_URL, DEVICE_KEY."
#endif
#include "certs.h"

#if !defined(ESP_ARDUINO_VERSION_MAJOR) || ESP_ARDUINO_VERSION_MAJOR < 3
#error "Butuh board package esp32 (Espressif) versi 3.x — update lewat Boards Manager."
#endif

// ---------------------------------------------------------------- defaults
#ifndef TLS_INSECURE
#define TLS_INSECURE 0
#endif
#ifndef SPEAKER_VOLUME
#define SPEAKER_VOLUME 70
#endif
#ifndef MIC_GAIN
#define MIC_GAIN 8
#endif
#ifndef MIC_USE_RIGHT_SLOT
#define MIC_USE_RIGHT_SLOT 0
#endif
#ifndef MAX_RECORD_SECONDS
#define MAX_RECORD_SECONDS 20
#endif
#ifndef EARCONS
#define EARCONS 1
#endif
#ifndef RGB_LED_PIN
#define RGB_LED_PIN 48
#endif

// ---------------------------------------------------------------- pins
#define PIN_BUTTON 1
#define PIN_MIC_SCK 6
#define PIN_MIC_WS 5
#define PIN_MIC_SD 4
#define PIN_SPK_BCLK 15
#define PIN_SPK_LRC 16
#define PIN_SPK_DIN 7

// ---------------------------------------------------------------- audio constants
static const uint32_t MIC_RATE = 16000;                       // upload: s16le mono 16 kHz
static const uint32_t SPK_RATE = 24000;                       // reply:  s16le mono 24 kHz
static const size_t UPLOAD_CHUNK = MIC_RATE * 2 / 10;         // send every ~100 ms of audio
static const size_t MIN_RECORD_BYTES = MIC_RATE * 2 * 3 / 10; // < 0.3 s = just a tap
static const size_t PLAY_BUF_BYTES = SPK_RATE * 2 * 4;        // 4 s jitter buffer (PSRAM)
static const size_t PREBUFFER_BYTES = SPK_RATE * 2 / 5;       // start playing after 200 ms buffered

// ---------------------------------------------------------------- state
static i2s_chan_handle_t micChan = nullptr;
static i2s_chan_handle_t spkChan = nullptr;

static uint8_t* recBuf = nullptr;  // PSRAM
static size_t recCap = 0;
static volatile size_t recLen = 0;
static volatile bool recording = false;

static StreamBufferHandle_t playBuf = nullptr;
static StaticStreamBuffer_t playBufStruct;
static volatile bool playPrebuffer = false;  // wait for PREBUFFER_BYTES before starting
static volatile bool playEnd = true;         // no more data coming for the current reply
static volatile bool playFlush = false;      // drop queued audio (barge-in)
static volatile bool playing = false;

struct ServerUrl {
  bool tls = true;
  String host;
  uint16_t port = 443;
  String path;
};
static ServerUrl server;
static WiFiClientSecure tlsClient;
static WiFiClient plainClient;

enum TurnResult { TURN_OK, TURN_SHORT, TURN_BARGE, TURN_ERROR };

static inline size_t minz(size_t a, size_t b) { return a < b ? a : b; }

// ---------------------------------------------------------------- LED + button

static void led(uint8_t r, uint8_t g, uint8_t b) {
#if RGB_LED_PIN >= 0
  rgbLedWrite(RGB_LED_PIN, r, g, b);
#endif
}
static void ledIdle() { led(0, 0, 3); }
static void ledRecording() { led(40, 0, 0); }
static void ledThinking() { led(0, 0, 40); }
static void ledSpeaking() { led(0, 30, 0); }
static void ledWifi() { led(30, 18, 0); }

static bool buttonDown() { return digitalRead(PIN_BUTTON) == LOW; }

static bool pressedDebounced() {
  if (!buttonDown()) return false;
  delay(25);
  return buttonDown();
}

// ---------------------------------------------------------------- I2S

static void initMic() {
  i2s_chan_config_t cc = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
  cc.dma_desc_num = 8;
  cc.dma_frame_num = 256;
  ESP_ERROR_CHECK(i2s_new_channel(&cc, nullptr, &micChan));

  i2s_std_config_t sc = {
    .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(MIC_RATE),
    // INMP441 sends 24-bit samples in 32-bit slots
    .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO),
    .gpio_cfg = {
      .mclk = I2S_GPIO_UNUSED,
      .bclk = (gpio_num_t)PIN_MIC_SCK,
      .ws = (gpio_num_t)PIN_MIC_WS,
      .dout = I2S_GPIO_UNUSED,
      .din = (gpio_num_t)PIN_MIC_SD,
      .invert_flags = { .mclk_inv = false, .bclk_inv = false, .ws_inv = false },
    },
  };
  sc.slot_cfg.slot_mask = MIC_USE_RIGHT_SLOT ? I2S_STD_SLOT_RIGHT : I2S_STD_SLOT_LEFT;
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(micChan, &sc));
  ESP_ERROR_CHECK(i2s_channel_enable(micChan));
}

static void initSpeaker() {
  i2s_chan_config_t cc = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
  cc.dma_desc_num = 6;
  cc.dma_frame_num = 480;  // 20 ms per descriptor
  cc.auto_clear = true;    // underrun -> silence (not a repeated buzz)
  ESP_ERROR_CHECK(i2s_new_channel(&cc, &spkChan, nullptr));

  i2s_std_config_t sc = {
    .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SPK_RATE),
    .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
    .gpio_cfg = {
      .mclk = I2S_GPIO_UNUSED,
      .bclk = (gpio_num_t)PIN_SPK_BCLK,
      .ws = (gpio_num_t)PIN_SPK_LRC,
      .dout = (gpio_num_t)PIN_SPK_DIN,
      .din = I2S_GPIO_UNUSED,
      .invert_flags = { .mclk_inv = false, .bclk_inv = false, .ws_inv = false },
    },
  };
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(spkChan, &sc));
  ESP_ERROR_CHECK(i2s_channel_enable(spkChan));
}

// Mic task: always drains the DMA; while `recording`, converts to 16-bit and appends to recBuf.
static void micTask(void*) {
  const size_t N = 256;
  static int32_t raw[N];
  float x1 = 0, y1 = 0;
  bool active = false;
  int32_t peak = 0;
  for (;;) {
    size_t got = 0;
    if (i2s_channel_read(micChan, raw, sizeof(raw), &got, pdMS_TO_TICKS(100)) != ESP_OK || got == 0) continue;
    if (!recording) {
      if (active) Serial.printf("[mic] peak level %ld / 32767\n", (long)peak);
      active = false;
      continue;
    }
    size_t n = got / sizeof(int32_t);
    if (!active) {  // new recording: reset DC blocker so it starts settled
      x1 = (float)(raw[0] >> 8);
      y1 = 0;
      peak = 0;
      active = true;
    }
    size_t len = recLen;
    size_t room = (recCap - len) / 2;
    if (n > room) n = room;
    int16_t* out = (int16_t*)(recBuf + len);
    for (size_t i = 0; i < n; i++) {
      float x = (float)(raw[i] >> 8);    // 24-bit sample
      float y = x - x1 + 0.995f * y1;    // DC blocker (INMP441 has an offset)
      x1 = x;
      y1 = y;
      int32_t v = (int32_t)(y * (MIC_GAIN / 256.0f));  // 24 -> 16 bit, with gain
      if (v > 32767) v = 32767;
      if (v < -32768) v = -32768;
      out[i] = (int16_t)v;
      int32_t a = v < 0 ? -v : v;
      if (a > peak) peak = a;
    }
    recLen = len + n * 2;
  }
}

// Player task: moves PCM from the stream buffer to the speaker, applying volume.
static void playerTask(void*) {
  static int16_t buf[512];
  uint8_t carry = 0;
  bool hasCarry = false;
  for (;;) {
    if (playFlush) {
      while (xStreamBufferReceive(playBuf, buf, sizeof(buf), 0) > 0) {}
      hasCarry = false;
      playing = false;
      playFlush = false;
      continue;
    }
    if (playPrebuffer) {
      if (!playEnd && xStreamBufferBytesAvailable(playBuf) < PREBUFFER_BYTES) {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
      playPrebuffer = false;
    }
    uint8_t* p = (uint8_t*)buf;
    size_t off = 0;
    if (hasCarry) {
      p[0] = carry;
      off = 1;
      hasCarry = false;
    }
    size_t n = off + xStreamBufferReceive(playBuf, p + off, sizeof(buf) - off, pdMS_TO_TICKS(20));
    if (n & 1) {  // keep 16-bit samples aligned
      carry = p[n - 1];
      hasCarry = true;
      n--;
    }
    if (n == 0) {
      if (playEnd && xStreamBufferBytesAvailable(playBuf) == 0) playing = false;
      continue;
    }
    playing = true;
    const int vol = SPEAKER_VOLUME;
    for (size_t i = 0; i < n / 2; i++) buf[i] = (int16_t)((int32_t)buf[i] * vol / 100);
    size_t written = 0;
    i2s_channel_write(spkChan, buf, n, &written, portMAX_DELAY);
  }
}

static void beginReplyAudio() {
  playFlush = false;
  playEnd = false;
  playPrebuffer = true;
}

static void beep(float freq, int ms, int amp = 5000) {
#if EARCONS
  static int16_t tone[SPK_RATE / 10];  // max 100 ms
  size_t n = minz((size_t)SPK_RATE * ms / 1000, sizeof(tone) / 2);
  size_t fade = SPK_RATE / 200;  // 5 ms fade in/out, no clicks
  for (size_t i = 0; i < n; i++) {
    float env = 1.0f;
    if (i < fade) env = (float)i / fade;
    if (n - i < fade) env = (float)(n - i) / fade;
    tone[i] = (int16_t)(amp * env * sinf(2.0f * PI * freq * i / SPK_RATE));
  }
  playFlush = false;
  playPrebuffer = false;
  playEnd = false;
  xStreamBufferSend(playBuf, tone, n * 2, pdMS_TO_TICKS(100));
  playEnd = true;
#endif
}

static void errorSignal() {
  for (int i = 0; i < 2; i++) {
    led(60, 0, 0);
    beep(330, 90);
    delay(160);
    led(0, 0, 0);
    delay(120);
  }
}

// ---------------------------------------------------------------- networking

static bool parseServerUrl(const char* url) {
  String s(url);
  if (s.startsWith("https://")) {
    server.tls = true;
    server.port = 443;
    s = s.substring(8);
  } else if (s.startsWith("http://")) {
    server.tls = false;
    server.port = 80;
    s = s.substring(7);
  } else {
    return false;
  }
  int slash = s.indexOf('/');
  String hostport = slash < 0 ? s : s.substring(0, slash);
  server.path = slash < 0 ? "" : s.substring(slash);
  while (server.path.endsWith("/")) server.path.remove(server.path.length() - 1);
  int colon = hostport.indexOf(':');
  if (colon >= 0) {
    server.host = hostport.substring(0, colon);
    server.port = (uint16_t)hostport.substring(colon + 1).toInt();
  } else {
    server.host = hostport;
  }
  return server.host.length() > 0;
}

static Client* net() { return server.tls ? (Client*)&tlsClient : (Client*)&plainClient; }

static bool connectServer() {
  uint32_t t = millis();
  bool ok = net()->connect(server.host.c_str(), server.port);
  Serial.printf("[net] connect %s:%u %s (%lu ms)\n", server.host.c_str(), server.port, ok ? "ok" : "GAGAL", (unsigned long)(millis() - t));
  return ok;
}

static bool writeAll(Client* c, const uint8_t* d, size_t n) {
  uint32_t start = millis();
  while (n) {
    size_t w = c->write(d, n);
    if (w == 0) {
      if (!c->connected() || millis() - start > 10000) return false;
      delay(2);
      continue;
    }
    d += w;
    n -= w;
    start = millis();
  }
  return true;
}

static bool writeChunk(Client* c, const uint8_t* d, size_t n) {
  char head[12];
  int h = snprintf(head, sizeof(head), "%X\r\n", (unsigned)n);
  return writeAll(c, (const uint8_t*)head, h) && writeAll(c, d, n) && writeAll(c, (const uint8_t*)"\r\n", 2);
}

static bool sendRequestHead(Client* c) {
  String h;
  h.reserve(320);
  h += "POST ";
  h += server.path;
  h += "/v1/converse HTTP/1.1\r\nHost: ";
  h += server.host;
  if ((server.tls && server.port != 443) || (!server.tls && server.port != 80)) {
    h += ":";
    h += String(server.port);
  }
  h += "\r\nUser-Agent: jarvis-esp32/1.0\r\n";
  h += "X-Device-Key: " DEVICE_KEY "\r\n";
  h += "Content-Type: audio/L16; rate=16000; channels=1\r\n";
  h += "Transfer-Encoding: chunked\r\n";
  h += "Connection: close\r\n\r\n";
  return writeAll(c, (const uint8_t*)h.c_str(), h.length());
}

// Returns >=0 byte, -1 closed, -2 timeout, -3 button pressed (barge-in).
static int waitData(Client* c, uint32_t timeoutMs) {
  uint32_t t = millis();
  while (!c->available()) {
    if (!c->connected()) return -1;
    if (millis() - t > timeoutMs) return -2;
    if (pressedDebounced()) return -3;
    delay(2);
  }
  return 0;
}

static int readLine(Client* c, char* out, size_t max, uint32_t timeoutMs) {
  size_t n = 0;
  for (;;) {
    int w = waitData(c, timeoutMs);
    if (w < 0) return w;
    int ch = c->read();
    if (ch < 0) continue;
    if (ch == '\n') break;
    if (ch != '\r' && n + 1 < max) out[n++] = (char)ch;
  }
  out[n] = 0;
  return (int)n;
}

static int readSome(Client* c, uint8_t* buf, size_t max, uint32_t timeoutMs) {
  int w = waitData(c, timeoutMs);
  if (w < 0) return w;
  size_t avail = (size_t)c->available();
  return c->read(buf, minz(max, avail ? avail : 1));
}

static String urlDecode(const char* s) {
  String o;
  while (*s) {
    if (s[0] == '%' && isxdigit((unsigned char)s[1]) && isxdigit((unsigned char)s[2])) {
      char hex[3] = {s[1], s[2], 0};
      o += (char)strtol(hex, nullptr, 16);
      s += 3;
    } else {
      o += *s++;
    }
  }
  return o;
}

// Queue audio for the player. Returns false if the user pressed the button.
static bool pushAudio(const uint8_t* d, size_t n) {
  while (n) {
    size_t sent = xStreamBufferSend(playBuf, d, n, pdMS_TO_TICKS(40));
    d += sent;
    n -= sent;
    if (n && pressedDebounced()) return false;
  }
  return true;
}

// Read the HTTP response and play the streamed PCM.
static TurnResult receiveReply(Client* c, uint32_t releasedAt) {
  static char line[768];
  int r = readLine(c, line, sizeof(line), 30000);  // STT + first TTS chunk
  if (r == -3) return TURN_BARGE;
  if (r < 0) {
    Serial.printf("[net] tidak ada balasan (%d)\n", r);
    return TURN_ERROR;
  }
  int status = 0;
  sscanf(line, "HTTP/%*s %d", &status);

  bool chunked = false;
  long contentLength = -1;
  for (;;) {
    r = readLine(c, line, sizeof(line), 10000);
    if (r == -3) return TURN_BARGE;
    if (r < 0) return TURN_ERROR;
    if (r == 0) break;
    if (strncasecmp(line, "transfer-encoding:", 18) == 0) {
      for (char* p = line; *p; p++) *p = (char)tolower((unsigned char)*p);
      chunked = strstr(line, "chunked") != nullptr;
    } else if (strncasecmp(line, "content-length:", 15) == 0) {
      contentLength = atol(line + 15);
    } else if (strncasecmp(line, "x-transcript:", 13) == 0) {
      Serial.printf("[kamu] %s\n", urlDecode(line + 13).c_str());
    }
  }
  if (status != 200) {
    Serial.printf("[net] HTTP %d%s\n", status, status == 401 ? " — DEVICE_KEY salah?" : "");
    return TURN_ERROR;
  }

  static uint8_t buf[2048];
  bool barge = false;
  bool first = true;
  beginReplyAudio();

  auto consume = [&](size_t want) -> long {  // read+queue up to `want` bytes; <0 on error/barge
    int n = readSome(c, buf, minz(want, sizeof(buf)), 15000);
    if (n == -3) {
      barge = true;
      return -1;
    }
    if (n <= 0) return -1;
    if (first) {
      first = false;
      ledSpeaking();
      Serial.printf("[jarvis] suara pertama %lu ms setelah tombol dilepas\n", (unsigned long)(millis() - releasedAt));
    }
    if (!pushAudio(buf, (size_t)n)) {
      barge = true;
      return -1;
    }
    return n;
  };

  if (chunked) {
    bool done = false;
    while (!done) {
      r = readLine(c, line, sizeof(line), 15000);
      if (r < 0) {
        barge = (r == -3);
        break;
      }
      long size = strtol(line, nullptr, 16);
      if (size <= 0) break;  // last chunk
      while (size > 0) {
        long n = consume((size_t)size);
        if (n < 0) {
          done = true;
          break;
        }
        size -= n;
      }
      if (!done) readLine(c, line, sizeof(line), 5000);  // CRLF after chunk data
    }
  } else {
    long remaining = contentLength;
    while (remaining != 0) {
      long n = consume(remaining > 0 ? (size_t)remaining : sizeof(buf));
      if (n < 0) break;
      if (remaining > 0) remaining -= n;
    }
  }
  playEnd = true;
  c->stop();

  if (barge) {
    playFlush = true;
    return TURN_BARGE;
  }
  // Let the reply finish; a press interrupts it.
  while (playing || xStreamBufferBytesAvailable(playBuf) > 0) {
    if (pressedDebounced()) {
      playFlush = true;
      return TURN_BARGE;
    }
    delay(10);
  }
  return first ? TURN_ERROR : TURN_OK;
}

// One push-to-talk exchange. Called when the button goes down.
static TurnResult runTurn() {
  uint32_t flushWait = millis();
  while (playFlush && millis() - flushWait < 200) delay(1);  // let a barge-in finish dropping the old reply

  recLen = 0;
  recording = true;  // start capturing right away; the connection is opened in parallel
  ledRecording();
  beep(880, 50, 3000);

  Client* c = net();
  bool ok = WiFi.status() == WL_CONNECTED && connectServer() && sendRequestHead(c);
  size_t sent = 0;
  uint32_t lastDown = millis();
  uint32_t releasedAt = millis();

  for (;;) {
    if (buttonDown()) lastDown = millis();
    if (recording && ((millis() - lastDown > 60) || recLen >= recCap)) {
      recording = false;
      releasedAt = millis();
      if (recLen >= recCap) Serial.println("[mic] batas waktu rekam tercapai");
    }
    size_t avail = recLen;
    if (ok && avail > sent && (avail - sent >= UPLOAD_CHUNK || !recording)) {
      size_t n = minz(avail - sent, 4096);
      ok = writeChunk(c, recBuf + sent, n);
      sent += n;
      continue;
    }
    if (!recording && (!ok || sent >= recLen)) break;
    delay(5);
  }

  size_t total = recLen;
  Serial.printf("[mic] rekaman %.1f detik\n", total / (2.0f * MIC_RATE));
  if (total < MIN_RECORD_BYTES) {  // just a tap (also how you stop a reply)
    c->stop();
    return TURN_SHORT;
  }
  if (!ok) {  // connection failed mid-way: one retry with the whole recording
    c->stop();
    ok = WiFi.status() == WL_CONNECTED && connectServer() && sendRequestHead(c);
    for (size_t off = 0; ok && off < total; off += 4096) ok = writeChunk(c, recBuf + off, minz(4096, total - off));
  }
  if (ok) ok = writeAll(c, (const uint8_t*)"0\r\n\r\n", 5);
  if (!ok) {
    c->stop();
    Serial.println("[net] gagal mengirim rekaman");
    return TURN_ERROR;
  }
  ledThinking();
  return receiveReply(c, releasedAt);
}

// ---------------------------------------------------------------- setup / loop

static void connectWifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("[wifi] menghubungkan ke %s", WIFI_SSID);
  uint32_t t = millis();
  while (WiFi.status() != WL_CONNECTED) {
    led((millis() / 250) % 2 ? 30 : 0, (millis() / 250) % 2 ? 18 : 0, 0);
    delay(250);
    Serial.print(".");
    if (millis() - t > 20000) {
      Serial.println(" belum tersambung, coba lagi");
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASS);
      t = millis();
    }
  }
  Serial.printf("\n[wifi] tersambung, IP %s, RSSI %d dBm\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\n=== Jarvis ESP32-S3 ===");
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  ledWifi();

  if (!psramFound()) {
    Serial.println("[err] PSRAM tidak terdeteksi. Arduino IDE: Tools > PSRAM > \"OPI PSRAM\".");
    for (;;) errorSignal();
  }
  recCap = (size_t)MIC_RATE * 2 * MAX_RECORD_SECONDS;
  recBuf = (uint8_t*)heap_caps_malloc(recCap, MALLOC_CAP_SPIRAM);
  uint8_t* playStorage = (uint8_t*)heap_caps_malloc(PLAY_BUF_BYTES + 1, MALLOC_CAP_SPIRAM);
  if (!recBuf || !playStorage) {
    Serial.println("[err] gagal alokasi memori PSRAM");
    for (;;) errorSignal();
  }
  playBuf = xStreamBufferCreateStatic(PLAY_BUF_BYTES, 1, playStorage, &playBufStruct);

  if (!parseServerUrl(SERVER_URL)) {
    Serial.println("[err] SERVER_URL harus diawali http:// atau https://");
    for (;;) errorSignal();
  }
#if TLS_INSECURE
  tlsClient.setInsecure();
  Serial.println("[warn] TLS_INSECURE=1: sertifikat server TIDAK diverifikasi");
#else
  tlsClient.setCACert(ROOT_CA_BUNDLE);
#endif
  tlsClient.setHandshakeTimeout(10);

  initSpeaker();
  initMic();
  xTaskCreatePinnedToCore(micTask, "mic", 4096, nullptr, 5, nullptr, 1);
  xTaskCreatePinnedToCore(playerTask, "player", 4096, nullptr, 4, nullptr, 1);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // modem sleep adds latency to every packet
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  connectWifi();

  Serial.printf("[ok] server %s://%s:%u%s — tahan tombol untuk bicara\n", server.tls ? "https" : "http", server.host.c_str(), server.port,
                server.path.c_str());
  beep(660, 60, 3000);
  delay(90);
  beep(990, 80, 3000);
  ledIdle();
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    connectWifi();
    ledIdle();
  }
  if (!pressedDebounced()) {
    delay(10);
    return;
  }
  TurnResult r;
  do {
    r = runTurn();  // a press during a reply starts the next turn immediately
  } while (r == TURN_BARGE);
  if (r == TURN_ERROR) errorSignal();
  while (buttonDown()) delay(10);  // wait for release after a tap
  ledIdle();
}
