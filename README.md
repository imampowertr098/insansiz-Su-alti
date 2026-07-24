readme alttadır jetsonda bridge.py yer kontrolde station.py çalışmaktadır mini rovun elektronik altyapısı hazır olmadığından dolayı denenmemiştir



# 🌊 Teknofest ROV İletişim Sistemi

**İleri Kategori Otonom Su Altı Yarışması - Ağ Mimarisi & İletişim Yazılımı**

---

## 📋 Sistem Genel Bakışı

Bu proje, bir **Ana Araç (Main ROV)** ve bir **Minik Araç (Mini ROV)** arasında düşük gecikmeli, güvenilir iletişim sağlayan tam kapsamlı bir ağ altyapısı sunar.

### Hiyerarşi

```
┌─────────────┐       Ethernet (Alt Ağ 1)       ┌──────────────────┐       Ethernet (Alt Ağ 2)       ┌─────────────────┐
│  Yer        │  ◄──────────────────────────►    │  Ana Araç        │  ◄──────────────────────────►   │  Minik Araç     │
│  İstasyonu  │       192.168.1.0/24             │  (Jetson Nano)   │       192.168.2.0/24            │  (Pi Zero 2)    │
│  (PC)       │                                  │  ROUTER/BRIDGE   │                                 │                 │
│             │                                  │                  │                                 │                 │
│  IP: .1.10  │                                  │  eth0: .1.100    │                                 │  IP: .2.2       │
│             │                                  │  eth1: .2.1      │                                 │                 │
└─────────────┘                                  └──────────────────┘                                 └─────────────────┘
```

> **Kritik Kural:** Yer İstasyonu ve Minik Araç **ASLA** doğrudan haberleşemez. Tüm iletişim Ana Araç üzerinden geçer.

---

## 🔌 Port Atamaları

| Port | Protokol | Yön | Açıklama |
|------|----------|-----|----------|
| `5000` | UDP (RTP/H.264) | Jetson → PC | Jetson CSI kamera video akışı |
| `5001` | UDP (RTP/H.264) | Pi → *(iptables)* → PC | Pi CSI kamera video akışı (kernel seviyesi yönlendirme) |
| `6000` | UDP (MessagePack) | PC → Jetson | Kontrolcü/joystick komutları |
| `6001` | UDP (MessagePack) | Jetson → Pi | Minik araç kontrol komutları (iletilen) |
| `7000` | UDP (MessagePack) | Jetson → PC | Birleştirilmiş telemetri (Ana + Mini) |
| `7001` | UDP (MessagePack) | Pi → Jetson | Minik araç ham telemetrisi |

---

## 📦 Veri Akış Diyagramı

```
                    ╔═══════════════════════════════════════════════════════════════════╗
                    ║                    VERİ AKIŞ DİYAGRAMI                          ║
                    ╚═══════════════════════════════════════════════════════════════════╝

    ┌──── VİDEO AKIŞI (GStreamer RTP/H.264 over UDP) ────────────────────────────────────┐
    │                                                                                     │
    │  Jetson CSI Kamera ──[nvv4l2h264enc]──[rtph264pay]──► UDP:5000 ──────────► PC      │
    │                                                                                     │
    │  Pi CSI Kamera ──[libcamera-vid H.264]──[rtph264pay]──► UDP:5001 ──► Jetson eth1   │
    │                                                          │                          │
    │                                                    iptables DNAT                    │
    │                                                    (kernel space)                    │
    │                                                          │                          │
    │                                                          ▼                          │
    │                                                   Jetson eth0 ──► UDP:5001 ──► PC  │
    │                                                   (sıfır gecikme)                   │
    └─────────────────────────────────────────────────────────────────────────────────────┘

    ┌──── KONTROL VERİSİ (Aşağı Yönlü, MessagePack/UDP) ───────────────────────────────┐
    │                                                                                     │
    │  PC Joystick ──[msgpack]──► UDP:6000 ──► Jetson ──┬── "main" → Kendi motorları     │
    │                                                    │                                │
    │                                                    └── "mini" ──[msgpack]──►        │
    │                                                         UDP:6001 ──► Pi motorları   │
    └─────────────────────────────────────────────────────────────────────────────────────┘

    ┌──── TELEMETRİ VERİSİ (Yukarı Yönlü, MessagePack/UDP) ───────────────────────────┐
    │                                                                                     │
    │  Pi Sensörleri ──[msgpack]──► UDP:7001 ──► Jetson ──┐                              │
    │                                                      ├── Harmanlama                 │
    │  Jetson Sensörleri ──────────────────────────────────┘                              │
    │                                                      │                              │
    │                                                      ▼                              │
    │                                          Birleşik paket ──[msgpack]──►              │
    │                                          UDP:7000 ──► PC                            │
    └─────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 📁 Proje Yapısı

```
teknofest-rov-comms/
├── README.md                          # Bu dosya
├── common/
│   └── protocol.py                    # Ortak protokol tanımları (tüm cihazlara kopyalanır)
├── jetson/
│   ├── setup_network.sh               # Ağ yapılandırma & GStreamer kamera yayın betiği
│   └── bridge.py                      # Asenkron çift yönlü UDP köprü yazılımı
├── raspberry_pi/
│   └── setup_camera.sh                # Donanım hızlandırmalı video yayın betiği
└── ground_station/
    └── station.py                     # Yer istasyonu arayüz iskeleti
```

---

## 🚀 Kurulum ve Çalıştırma

### 1. Jetson Nano (Ana Araç)

```bash
# Ağ yapılandırma ve kamera yayını (root gerektirir)
cd jetson/
chmod +x setup_network.sh
sudo ./setup_network.sh

# Köprü yazılımı (ayrı bir terminalde)
pip install msgpack
python3 bridge.py
```

### 2. Raspberry Pi Zero 2 (Minik Araç)

```bash
# Gerekli paketler
sudo apt install -y libcamera-apps gstreamer1.0-tools \
    gstreamer1.0-plugins-base gstreamer1.0-plugins-good

# Video yayını
cd raspberry_pi/
chmod +x setup_camera.sh
sudo ./setup_camera.sh
```

### 3. Yer İstasyonu (PC)

```bash
# Gerekli Python paketleri
pip install opencv-python pygame msgpack numpy

# Çalıştır
cd ground_station/
python station.py
```

> **Not:** OpenCV'nin GStreamer desteğiyle derlenmiş olması gerekir.
> Kontrol: `python -c "import cv2; print(cv2.getBuildInformation())" | findstr GStreamer`

---

## 🔧 Donanım Bağlantısı

### Fiziksel Topoloji

```
PC NIC ◄──── Cat5e/Cat6 Ethernet ────► Jetson eth0
                                        Jetson eth1 ◄──── Ethernet ────► Pi Zero 2
                                                                          (PP22/PP23 USB-to-Ethernet)
```

### Pi Zero 2 USB-to-Ethernet Bağlantısı

Raspberry Pi Zero 2 üzerinde standart Ethernet portu yoktur. Alt taraftaki
test pinlerine (PP22 = USB D+, PP23 = USB D-) lehimlenen bir USB-to-Ethernet
çipi (örn: ENC28J60, AX88772) kullanılır.

---

## ⚡ Gecikme Optimizasyonları

| Optimizasyon | Açıklama |
|-------------|----------|
| **UDP Protokolü** | TCP'nin 3-way handshake, ACK, yeniden iletim gecikmesi yok |
| **MessagePack** | JSON'dan ~5x küçük, ~10x hızlı serileştirme |
| **iptables DNAT** | Video yönlendirme kernel space'de, user space gecikmesi yok |
| **H.264 Donanımsal Kodlama** | Jetson: NVENC, Pi: VideoCore GPU |
| **GStreamer sync=false** | Saat senkronizasyonu devre dışı, kare anında gönderilir |
| **appsink drop=true** | Eski kareler atılır, her zaman en güncel kare gösterilir |
| **Non-blocking Soketler** | Thread'ler bloke olmaz, 50ms timeout ile döner |
| **UltraFastEncode** | Jetson'da en düşük gecikme kodlama preset'i |
| **Baseline Profile** | Pi'de en basit H.264 profili, minimum kodlama gecikmesi |

---

## 🛡️ Güvenlik Mekanizmaları

### Failsafe (Güvenli Durma)

- PC'den **2 saniye** boyunca kontrol paketi gelmezse:
  - Tüm motorlar otomatik olarak durur
  - Tutucu kilitlenir
  - Minik araca da durdurma komutu gönderilir

### Bağlantı İzleme (Heartbeat)

- Her 500ms'de bağlantı durumu kontrol edilir
- Bağlantı kopma/yeniden bağlanma loglanır
- İstatistikler her 10 saniyede raporlanır

### İstisna Yönetimi (Exception Handling)

Tüm thread'ler:
- `socket.timeout` → Normal, döngüye devam
- `OSError` → Soket hatası, loglama + yeniden deneme
- `msgpack.UnpackException` → Bozuk paket, atla
- `Exception` (genel) → Logla, çökmeyi önle
- `KeyboardInterrupt` → Temiz kapatma

---

## 📊 MessagePack Paket Formatı

### Kontrol Paketi (PC → Jetson, ~80 bytes)

```python
{
    "main": {
        "thrust": [50, 50, -30, -30, 0, 0],  # 6 motor (-100..+100)
        "gripper": 0,                          # 0=kapalı, 1=açık
        "lights": 80,                          # 0-100
        "arm": 1,                              # 0=disarm, 1=arm
        "mode": 0                              # 0=manuel, 1=otonom
    },
    "mini": {
        "thrust": [0, 0, 40, 40],             # 4 motor (-100..+100)
        "gripper": 0,
        "lights": 0,
        "arm": 1
    },
    "seq": 12345,                              # Sıra numarası
    "ts": 1234567890123456789                  # Nanosaniye zaman damgası
}
```

### Telemetri Paketi (Jetson → PC, ~120 bytes)

```python
{
    "main": {
        "depth": 3.5,           # metre
        "heading": 172.4,       # derece (0-360)
        "roll": -1.2,           # derece
        "pitch": 0.8,           # derece
        "temp_water": 18.5,     # °C
        "temp_internal": 42.3,  # °C
        "battery_v": 14.8,      # Volt
        "battery_pct": 85,      # %
        "leak": false,
        "armed": true
    },
    "mini": {
        "depth": 1.2,
        "heading": 168.0,
        "roll": 0.3,
        "pitch": -0.1,
        "temp_water": 18.5,
        "battery_v": 11.1,
        "leak": false,
        "armed": true
    },
    "mini_connected": true,
    "seq": 67890,
    "ts": 1234567890123456789
}
```

---

## 🖥️ Yer İstasyonu Ekran Düzeni

```
┌─────────────────────────────────────┬─────────────────────────────────────┐
│                                     │                                     │
│   JETSON KAMERA (1280x720)          │   PI KAMERA (640x480 → 1280x720)   │
│                                     │                                     │
│   ┌──────────────────┐              │   ┌──────────────────┐              │
│   │ [ANA ARAÇ]       │              │   │ [MİNİK ARAÇ]     │              │
│   │ Derinlik: 3.50 m │              │   │ Derinlik: 1.20 m │              │
│   │ Yön     : 172.4° │              │   │ Yön     : 168.0° │              │
│   │ Batarya : 14.8 V │              │   │ Batarya : 11.1 V │              │
│   │ Durum   : ARMED  │              │   │ Durum   : ARMED  │              │
│   └──────────────────┘              │   └──────────────────┘              │
│                                     │                                     │
├─────────────────────────────────────┴─────────────────────────────────────┤
│ FPS: 30  JETSON:OK  PI:OK  TELEM:OK                          SEQ: 12345 │
└───────────────────────────────────────────────────────────────────────────┘
```

---

## 🎮 Joystick Kontrolleri

| Kontrol | İşlev |
|---------|-------|
| Sol Analog Y | Ana araç ileri/geri |
| Sol Analog X | Ana araç sağa/sola dönüş (yaw) |
| Sağ Analog X | Ana araç yanal kayma (strafe) |
| Sağ Analog Y | Ana araç yukarı/aşağı |
| LT / RT | Minik araç yukarı/aşağı |
| A düğmesi | Ana araç ARM/DISARM (toggle) |
| B düğmesi | Ana araç tutucu aç/kapat |
| X düğmesi | Minik araç ARM/DISARM |
| Y düğmesi | Minik araç tutucu aç/kapat |
| LB / RB | Ana araç ışık artır/azalt |

---

## 📝 Lisans

Bu proje Teknofest yarışması için geliştirilmiştir.
