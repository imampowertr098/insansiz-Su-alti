#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Teknofest ROV İletişim Sistemi - Ortak Protokol Tanımları
==========================================================
Bu modül, sistemdeki tüm cihazlar (Yer İstasyonu, Ana Araç, Minik Araç)
arasında paylaşılan ağ yapılandırmasını, port atamalarını ve MessagePack
tabanlı ikili (binary) paket serileştirme fonksiyonlarını tanımlar.

Her cihaza bu dosyanın bir kopyası konulmalıdır.

Ağ Topolojisi:
  PC (eth) <----> Jetson eth0 | Jetson eth1 <----> Pi eth0

  Alt Ağ 1 (PC <-> Jetson):  192.168.1.0/24
  Alt Ağ 2 (Jetson <-> Pi):  192.168.2.0/24

Yazar: Teknofest ROV Takımı
Tarih: 2026
"""

import time
import struct
from typing import Any

# ================================================================
#  ÜÇÜNCÜ PARTİ BAĞIMLILIK: MessagePack
#  Kurulum: pip install msgpack
# ================================================================
try:
    import msgpack
except ImportError:
    raise ImportError(
        "msgpack modülü bulunamadı. Lütfen kurun: pip install msgpack"
    )


# ================================================================
#  AĞ YAPILANDIRMASI (IP ADRESLERİ)
# ================================================================

# --- Yer İstasyonu (PC) ---
PC_IP = "192.168.137.1"

# --- Ana Araç (NVIDIA Jetson Nano) ---
# eth0: PC'ye bakan arayüz (Alt Ağ 1)
JETSON_IP_ETH0 = "192.168.137.146"
# eth1: Minik Araca bakan arayüz (Alt Ağ 2)
JETSON_IP_ETH1 = "192.168.2.1"

# --- Minik Araç (Raspberry Pi Zero 2 W) ---
PI_IP = "192.168.2.2"


# ================================================================
#  PORT ATAMALARI
# ================================================================

# ---------- Video Akışı (GStreamer RTP over UDP) ----------
# Jetson CSI kamerası  →  PC
VIDEO_PORT_JETSON = 5000
# Pi CSI kamerası      →  PC  (iptables DNAT ile Jetson üzerinden yönlendirilir)
VIDEO_PORT_PI     = 5001

# ---------- Kontrol Verileri (Aşağı yönlü: PC → Araçlar) ----------
# PC  →  Jetson  (Ana Araç komutları + Minik Araç komutları birlikte gelir)
CONTROL_PORT_MAIN = 6000
# Jetson  →  Pi   (Sadece Minik Araç'a ait komutlar iletilir)
CONTROL_PORT_MINI = 6001

# ---------- Telemetri Verileri (Yukarı yönlü: Araçlar → PC) ----------
# Pi  →  Jetson  (Minik Araç ham telemetrisi)
TELEMETRY_PORT_MINI     = 7001
# Jetson  →  PC  (Ana + Minik telemetri harmanlanmış tek paket)
TELEMETRY_PORT_COMBINED = 7000


# ================================================================
#  PAKET SERİLEŞTİRME / ÇÖZME (MessagePack Binary Format)
# ================================================================

def pack_message(data: dict) -> bytes:
    """
    Python dict'i MessagePack ikili formatına dönüştürür.

    Her pakete otomatik olarak nanosaniye hassasiyetinde bir
    zaman damgası (ts) eklenir. Bu sayede alıcı taraf gecikmeyi
    (latency) hesaplayabilir.

    Args:
        data: Gönderilecek veri sözlüğü.

    Returns:
        MessagePack ile serileştirilmiş bytes nesnesi.
    """
    # Python 3.6+ uyumluluğu için int(time.monotonic() * 1e9) kullanıyoruz
    try:
        data["ts"] = time.monotonic_ns()
    except AttributeError:
        data["ts"] = int(time.monotonic() * 1e9)
    return msgpack.packb(data, use_bin_type=True)



def unpack_message(raw: bytes) -> dict:
    """
    MessagePack ikili verisini Python dict'e dönüştürür.

    Args:
        raw: Alınan ham bytes verisi.

    Returns:
        Çözümlenmiş Python sözlüğü.

    Raises:
        msgpack.UnpackException: Geçersiz veri formatı.
    """
    return msgpack.unpackb(raw, raw=False)


# ================================================================
#  KONTROL PAKETİ ŞABLONU (PC → Araçlar)
# ================================================================
# PC bu yapıyı doldurarak Ana Araç'a gönderir.
# Ana Araç "mini" anahtarını ayırıp Minik Araç'a iletir.

CONTROL_TEMPLATE = {
    "main": {
        "thrust": [0, 0, 0, 0, 0, 0],   # 6 itici motor değeri (-100..+100)
        "gripper": 0,                     # Tutucu: 0=kapalı, 1=açık
        "lights": 0,                      # Işık şiddeti (0-100)
        "arm": 0,                         # Silahlanma: 0=disarm, 1=arm
        "mode": 0,                        # Çalışma modu: 0=manuel, 1=otonom
    },
    "mini": {
        "thrust": [0, 0, 0, 0],          # 4 itici motor değeri (-100..+100)
        "gripper": 0,
        "lights": 0,
        "arm": 0,
    },
    "seq": 0,                             # Paket sıra numarası (artan)
}


# ================================================================
#  TELEMETRİ PAKETİ ŞABLONU (Araçlar → PC)
# ================================================================
# Jetson, kendi telemetrisi ile Pi'den gelen telemtriyi
# birleştirip bu yapıda PC'ye gönderir.

TELEMETRY_TEMPLATE = {
    "main": {
        "depth": 0.0,          # Derinlik (metre)
        "heading": 0.0,        # Pusula yönü (derece, 0-360)
        "roll": 0.0,           # Yalpa açısı (derece)
        "pitch": 0.0,          # Yunuslama açısı (derece)
        "temp_water": 0.0,     # Su sıcaklığı (°C)
        "temp_internal": 0.0,  # İç sıcaklık (°C)
        "battery_v": 0.0,      # Batarya voltajı (V)
        "battery_pct": 0,      # Batarya yüzdesi (%)
        "leak": False,         # Su sızıntısı algılandı mı?
        "armed": False,        # Motorlar silahlanmış mı?
    },
    "mini": {
        "depth": 0.0,
        "heading": 0.0,
        "roll": 0.0,
        "pitch": 0.0,
        "temp_water": 0.0,
        "battery_v": 0.0,
        "leak": False,
        "armed": False,
    },
    "seq": 0,
}


# ================================================================
#  YARDIMCI SABİTLER
# ================================================================

# UDP soket tampon boyutu (64 KB – tek bir kontrol/telemetri paketi
# için fazlasıyla yeterli; MessagePack paketleri tipik olarak <1 KB)
UDP_BUFFER_SIZE = 65535

# GStreamer RTP payload tipi (H.264 için standart)
RTP_PAYLOAD_TYPE = 96

# Video çözünürlükleri
JETSON_VIDEO_WIDTH  = 1280
JETSON_VIDEO_HEIGHT = 720
JETSON_VIDEO_FPS    = 30
JETSON_VIDEO_BITRATE = 4_000_000   # 4 Mbps

PI_VIDEO_WIDTH  = 640
PI_VIDEO_HEIGHT = 480
PI_VIDEO_FPS    = 30
PI_VIDEO_BITRATE = 2_000_000      # 2 Mbps


# ================================================================
#  MODÜL TESTİ
# ================================================================
if __name__ == "__main__":
    import copy

    print("=== Protokol Modülü Testi ===\n")

    # Kontrol paketi oluştur ve çöz
    ctrl = copy.deepcopy(CONTROL_TEMPLATE)
    ctrl["main"]["thrust"] = [50, 50, -30, -30, 0, 0]
    ctrl["mini"]["thrust"] = [40, 40, 0, 0]
    ctrl["seq"] = 1

    packed = pack_message(ctrl)
    print(f"Kontrol paketi boyutu : {len(packed)} bytes")

    unpacked = unpack_message(packed)
    print(f"Çözümlenen veri       : {unpacked}\n")

    # Telemetri paketi oluştur ve çöz
    telem = copy.deepcopy(TELEMETRY_TEMPLATE)
    telem["main"]["depth"] = 3.5
    telem["main"]["heading"] = 172.4
    telem["main"]["battery_v"] = 14.8
    telem["mini"]["depth"] = 1.2
    telem["seq"] = 1

    packed_t = pack_message(telem)
    print(f"Telemetri paketi boyutu: {len(packed_t)} bytes")

    unpacked_t = unpack_message(packed_t)
    print(f"Çözümlenen veri        : {unpacked_t}\n")

    print("Tüm testler başarılı ✓")
