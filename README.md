# Jarvis — asisten suara ESP32-S3

Tekan dan tahan tombol, bicara, lepas, lalu Jarvis menjawab lewat speaker dalam bahasa Indonesia yang santai.

```
ESP32-S3 ──HTTPS, PCM 16 kHz (dikirim sambil merekam)──▶ server Jarvis
   ▲                                                      1. STT    Gemini 3.5 Flash Lite (OpenRouter)
   │                                                      2. Otak   Claude Haiku 5.5 (OpenRouter), di-stream
   └──────────── PCM 24 kHz di-stream balik ◀──────────── 3. Suara  gpt-audio-mini → edge-tts (cadangan)
```

Hal-hal yang membuatnya cepat:
- Audio dikirim ke server **selagi tombol masih ditahan**, dan koneksi HTTPS dibuka saat tombol ditekan. Jadi begitu tombol dilepas, hampir tidak ada yang tersisa untuk diupload.
- Jawaban Claude dipotong per klausa/kalimat. Kalimat pertama langsung dijadikan suara selagi Claude masih menulis, dan kalimat berikutnya disiapkan sambil kalimat sebelumnya diputar.
- Balasan berupa PCM mentah, jadi ESP32 tidak perlu decode MP3 dan tidak butuh library audio tambahan.

Latensi terukur di laptop dari "tombol dilepas" sampai "suara pertama keluar": **sekitar 3,0–3,2 detik** (STT ~1,2 dtk, Claude ~0,8 dtk, suara ~0,8 dtk). Dengan suara `edge` dari server, latensinya sekitar 0,4 dtk lebih cepat.

## Struktur

| Folder | Isi |
|---|---|
| `server/` | Server FastAPI, simulator web, test (`pytest`), Dockerfile |
| `server/tools/fake_device.py` | Klien yang meniru ESP32, untuk uji end-to-end tanpa hardware |
| `firmware/jarvis/` | Sketch Arduino untuk ESP32-S3 |

## Menjalankan server di laptop

```bash
cd server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-asyncio
# isi ../.env (lihat ../.env.example); minimal OPENROUTER_APIKEY
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8787
```

- Buka **http://localhost:8787** untuk simulator: tahan tombol mic (atau Spasi), bicara, lalu lepas. Di halaman yang sama ada pilihan suara dengan tombol ▶ untuk preview, model Claude, catatan persona, dan log percakapan beserta rincian latensinya.
- Kalau `DEVICE_KEYS` dan `ADMIN_KEY` kosong, server berjalan **tanpa autentikasi**. Itu hanya aman di laptop sendiri.
- Uji tanpa mic: `.venv/bin/python tools/fake_device.py pertanyaan.wav` (WAV 16 kHz mono), atau `--text "Halo"`.
- Test: `.venv/bin/python -m pytest -q`
- `ffmpeg` harus terpasang, karena dipakai oleh suara `edge`.

## Firmware (untuk rekan hardware)

**Wiring** (sama dengan panduan PDF):

| Komponen | Pin modul | ESP32-S3 |
|---|---|---|
| INMP441 | VDD / GND / L/R | 3V3 / GND / GND |
| | SD / WS / SCK | GPIO4 / GPIO5 / GPIO6 |
| MAX98357A | VIN / GND | 5V / GND |
| | DIN / BCLK / LRC | GPIO7 / GPIO15 / GPIO16 |
| Tombol | satu kaki / seberangnya | GPIO1 / GND |

**Flash:**
1. Buka Arduino IDE 2.x. Di Boards Manager, pasang **esp32 by Espressif versi 3.x**.
2. Pilih board **ESP32S3 Dev Module**, lalu set **Tools → PSRAM → OPI PSRAM** (wajib untuk N16R8).
3. Salin `firmware/jarvis/config.example.h` menjadi `config.h`, lalu isi Wi-Fi, `SERVER_URL`, dan `DEVICE_KEY`.
4. Buka `firmware/jarvis/jarvis.ino`, lalu Upload. Tidak perlu library tambahan.
5. Buka Serial Monitor di 115200 baud. Setelah Wi-Fi tersambung, terdengar dua nada naik.

**Pemakaian dan arti LED:**
- **Kuning berkedip:** sedang menyambung Wi-Fi.
- **Merah:** merekam. Mulai saat tombol ditahan.
- **Biru:** berpikir. Mulai saat tombol dilepas.
- **Hijau:** Jarvis sedang bicara.
- **Tekan tombol saat Jarvis bicara:** jawaban dipotong. Tekan singkat untuk sekadar menghentikan, atau tahan untuk langsung bertanya lagi.
- **Dua nada rendah + merah:** ada error. Lihat Serial Monitor.

**Kalau ada masalah:**
- **Selalu dijawab "nggak kedengeran":** lihat baris `[mic] peak level` di Serial Monitor. Kalau mendekati 0, cek kabel SD/WS/SCK atau coba `MIC_USE_RIGHT_SLOT 1`. Kalau terlalu pelan (di bawah 2000), naikkan `MIC_GAIN`.
- **Suara pecah:** turunkan `SPEAKER_VOLUME`, atau beri daya VIN amplifier dari 5V yang stabil.
- **`connect ... GAGAL` ke https:** cek jam/jaringan. Untuk diagnosis sementara, set `TLS_INSECURE 1`.
- **`HTTP 401`:** `DEVICE_KEY` tidak cocok dengan `DEVICE_KEYS` di server.
- **Uji di jaringan lokal tanpa internet publik:** set `SERVER_URL "http://IP-LAPTOP:8787"` dan jalankan server dengan `--host 0.0.0.0`.

## Pilihan suara

| Provider | Kualitas | Suara pertama | Catatan |
|---|---|---|---|
| `openai_audio` (gpt-audio-mini, voice `sage`) | paling natural dari yang bisa dipakai sekarang | ~0,75 dtk | Ini model chat, jadi server memastikan ia membaca teks persis. Dari uji 24 kalimat sulit, semuanya dibaca persis setelah prompt dituning, dan ada pengaman tambahan. |
| `edge` (Gadis/Ardi) | jelas, agak seperti penyiar | ~0,4 dtk dari server | Gratis dan selalu membaca persis |
| `elevenlabs` | terbaik | ~0,3–0,5 dtk | **Saat ini ditolak** karena akun ElevenLabs berstatus `payment_required` (tagihan belum lunas). Setelah lunas, pilih "ElevenLabs → …" di simulator, misalnya dengan voice Indonesia "Leya". |

Kalau sebuah provider gagal, server otomatis pindah ke provider berikutnya. Error akun/billing membuat provider itu diistirahatkan selama 10 menit.

## Deploy

Saat ini berjalan di **https://bca.ai.id/jarvis/** (server `harvez`, folder `~/iot-jarvis`).

- Jalur request: Cloudflare → tunnel `portalio` → container nginx `bca-placeholder` (halaman "Under Construction" di `/`) → path `/jarvis` diteruskan ke container `iot-jarvis:8000`. Keduanya ada di network Docker `portalio_default`.
- Config nginx-nya ada di [`deploy/bca-placeholder.conf`](deploy/bca-placeholder.conf). Config ini disalin ke dalam container, jadi **kalau `bca-placeholder` dibuat ulang, jalankan lagi perintah install di bagian atas file itu**. Config bawaan disimpan di `/etc/nginx/conf.d/default.conf.orig` di dalam container.
- `~/iot-jarvis/.env` berisi kunci provider, `DEVICE_KEYS`, `ADMIN_KEY`, dan `BASE_PATH=/jarvis`. File ini tidak ada di git. Untuk melihat admin key: `grep ADMIN_KEY ~/iot-jarvis/.env`.
- Update setelah push ke GitHub:
  ```bash
  cd ~/iot-jarvis && git pull && cd server && docker compose up -d --build
  ```
- Log: `docker logs -f iot-jarvis`. Cek kesehatan dari server: `curl localhost:8787/healthz`.
