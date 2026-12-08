// Salin file ini menjadi config.h (di folder yang sama), lalu isi nilainya.
// config.h tidak ikut di-commit ke git.
#pragma once

// ---- Wi-Fi (2.4 GHz)
#define WIFI_SSID "NAMA_WIFI"
#define WIFI_PASS "PASSWORD_WIFI"

// ---- Server Jarvis (tanpa garis miring di akhir)
// Produksi:  "https://bca.ai.id/jarvis"
// Uji lokal: "http://192.168.1.15:8787"  (IP laptop yang menjalankan server)
#define SERVER_URL "https://bca.ai.id/jarvis"
#define DEVICE_KEY "ISI_DEVICE_KEY_DARI_SERVER"

// 1 = lewati verifikasi sertifikat TLS (hanya untuk debugging!)
#define TLS_INSECURE 0

// ---- Audio
#define SPEAKER_VOLUME 70        // 0-100, volume digital
#define MIC_GAIN 8               // penguatan mikrofon (8 = +18 dB). Naikkan kalau suara terlalu pelan.
#define MIC_USE_RIGHT_SLOT 0     // 1 jika mic hanya terbaca di kanal kanan (pin L/R ke 3V3)
#define MAX_RECORD_SECONDS 20
#define EARCONS 1                // bunyi "tit" saat mulai merekam / error

// ---- LED RGB bawaan board (GPIO48 di DevKitC-1 v1.0, GPIO38 di v1.1). -1 = tidak dipakai.
#define RGB_LED_PIN 48
