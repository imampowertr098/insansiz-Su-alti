#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YER İSTASYONU (GROUND STATION) - ALICI ARAYÜZ İSKELETİ
==========================================================

Bu yazılım PC (Yer İstasyonu) üzerinde çalışarak aşağıdaki görevleri
eş zamanlı olarak gerçekleştirir:

1. ÇİFT VİDEO AKIŞI ALMA:
   - Jetson CSI kamerası  : UDP:5000 (RTP/H.264)
   - Pi CSI kamerası      : UDP:5001 (RTP/H.264, Jetson üzerinden yönlendirilmiş)
   Her iki akış da GStreamer → OpenCV pipeline ile alınır ve ekranda gösterilir.

2. JOYSTICK / KONTROLCÜ VERİSİ GÖNDERME:
   - pygame ile gamepad/joystick okunur
   - Veriler MessagePack ile paketlenir
   - UDP:6000 üzerinden Jetson'a gönderilir

3. TELEMETRİ VERİSİ ALMA:
   - Jetson'dan birleştirilmiş telemetri (UDP:7000) alınır
   - Ekranda OSD (On-Screen Display) olarak gösterilir

Mimari:
   - Thread 1: Jetson video alma ve gösterme
   - Thread 2: Pi video alma ve gösterme
   - Thread 3: Joystick okuma ve kontrol gönderme
   - Thread 4: Telemetri alma
   - Ana thread: OpenCV pencere güncellemesi (imshow, waitKey)

Gereksinimler:
   pip install opencv-python pygame msgpack numpy

   OpenCV'nin GStreamer desteğiyle derlenmiş olması gerekir.
   Kontrol: python -c "import cv2; print(cv2.getBuildInformation())" | grep GStreamer

   GStreamer desteği yoksa alternatif FFmpeg pipeline kullanılır.

Kullanım:
   python station.py

Yazar: Teknofest ROV Takımı
"""

import sys
import time
import socket
import threading
import signal
import logging
import json
import os
import argparse
from typing import Optional, Tuple, Dict, Any
from collections import deque

# ================================================================
#  BAĞIMLILIKLAR
# ================================================================

# FFmpeg RTP/UDP protokol whitelist'i (cv2 import'undan ÖNCE ayarlanmalı)
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
    "protocol_whitelist;file,crypto,data,rtp,udp"
    "|analyzeduration;1000000"
    "|probesize;1000000"
)

try:
    import cv2
    import numpy as np
except ImportError:
    print("[HATA] OpenCV bulunamadı! Kurulum: pip install opencv-python numpy")
    sys.exit(1)

try:
    import pygame
except ImportError:
    print("[UYARI] pygame bulunamadı. Joystick desteği devre dışı.")
    print("Kurulum: pip install pygame")
    pygame = None

try:
    import msgpack
except ImportError:
    print("[HATA] msgpack bulunamadı! Kurulum: pip install msgpack")
    sys.exit(1)

# ================================================================
#  OTOMATİK KEŞİF MODÜLÜ (Statik IP Kullanımı İçin Kapatıldı)
# ================================================================
DISCOVERY_AVAILABLE = False

# ================================================================
#  LOGLAMA
# ================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d [%(levelname)-5s] %(threadName)-16s │ %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("GroundStation")

# ================================================================
#  AĞ YAPILANDIRMASI
# ================================================================

# Fallback Hedef (Jetson Nano)
JETSON_IP = "192.168.137.196"

# Video portları (GStreamer RTP/UDP)
VIDEO_PORT_JETSON = 5000   # Jetson kamerası
VIDEO_PORT_PI     = 5001   # Pi kamerası (Jetson üzerinden yönlendirilmiş)

# Kontrol portu (PC → Jetson)
CONTROL_PORT = 6000

# Telemetri portu (Jetson → PC)
TELEMETRY_PORT = 7000

# Soket ayarları
UDP_BUFFER_SIZE = 65535
SOCKET_TIMEOUT  = 0.1

# Video ayarları
JETSON_VIDEO_WIDTH  = 1280
JETSON_VIDEO_HEIGHT = 720
PI_VIDEO_WIDTH      = 640
PI_VIDEO_HEIGHT     = 480

# Kontrol gönderim hızı
CONTROL_SEND_RATE = 0.05   # 50ms = 20 Hz

# Joystick eksenleri ve düğmeleri haritalama
# Bu değerler kullandığınız joystick/gamepad'e göre ayarlanmalıdır
AXIS_MAP = {
    "left_x":  {"id": 0, "inv": False},   # Sol analog X (yaw / sağa-sola dönüş)
    "left_y":  {"id": 1, "inv": False},   # Sol analog Y (ileri-geri)
    "right_x": {"id": 2, "inv": False},   # Sağ analog X (sağa-sola kayma)
    "right_y": {"id": 3, "inv": False},   # Sağ analog Y (yukarı-aşağı)
    "lt":      {"id": 4, "inv": False},   # Sol tetik
    "rt":      {"id": 5, "inv": False},   # Sağ tetik
}

BUTTON_MAP = {
    "arm":         0,  # A / X düğmesi
    "gripper":     1,  # B / O düğmesi
    "lights_up":   4,  # LB / L1
    "lights_down": 5,  # RB / R1
    "mini_arm":    2,  # X / Kare
    "mini_gripper":3,  # Y / Üçgen
}

# ================================================================
#  GSTREAMER PIPELINE OLUŞTURUCU
# ================================================================

def build_gst_receive_pipeline(port: int, width: int, height: int) -> str:
    """
    GStreamer alım pipeline'ı oluşturur.

    H.264 RTP akışını alır, çözer ve OpenCV'nin okuyabileceği
    BGR formatına dönüştürür.

    Args:
        port:   Dinlenecek UDP portu
        width:  Beklenen video genişliği
        height: Beklenen video yüksekliği

    Returns:
        GStreamer pipeline string'i
    """
    pipeline = (
        f"udpsrc port={port} "
        f'caps="application/x-rtp,media=video,encoding-name=H264,'
        f'clock-rate=90000,payload=96" '
        f"! rtpjitterbuffer latency=20 "          # 20ms jitter tamponu (düşük gecikme)
        f"! rtph264depay "                         # RTP paketlerini H.264 NAL'e çevir
        f"! h264parse "                            # H.264 ayrıştır
        f"! avdec_h264 "                           # FFmpeg ile H.264 çöz (yazılımsal)
        f"! videoconvert "                         # BGR'ye dönüştür
        f"! video/x-raw,format=BGR "               # OpenCV BGR formatı
        f"! appsink drop=true max-buffers=2 "      # Eski kareleri at (düşük gecikme)
        f"sync=false emit-signals=false"
    )
    return pipeline


def build_gst_receive_pipeline_fallback(port: int) -> str:
    """
    GStreamer desteği olmayan OpenCV için FFmpeg tabanlı alternatif.

    Bu pipeline doğrudan SDP tanımı üzerinden çalışır.
    """
    # FFmpeg/RTSP alternatifi – SDP dosyası gerektirir
    # Bu durumda doğrudan soket tabanlı alım kullanılır
    return f"udp://0.0.0.0:{port}"


# ================================================================
#  VİDEO ALICI SINIFI
# ================================================================

class VideoReceiver:
    """
    Tek bir GStreamer RTP/H.264 video akışını alır.

    Thread-safe: Kare verisi kilit (lock) altında paylaşılır.
    """

    def __init__(self, name: str, port: int, width: int, height: int):
        self.name = name
        self.port = port
        self.width = width
        self.height = height

        self._frame: Optional[np.ndarray] = None
        self._frame_lock = threading.Lock()
        self._running = threading.Event()
        self._running.set()

        self._cap: Optional[cv2.VideoCapture] = None
        self._fps_counter = deque(maxlen=30)
        self._connected = False

    def start(self):
        """Video alım thread'ini başlatır."""
        self._thread = threading.Thread(
            target=self._capture_loop,
            name=f"Video-{self.name}",
            daemon=True,
        )
        self._thread.start()

    def _capture_loop(self):
        """
        Ana yakalama döngüsü.
        GStreamer varsa GStreamer, yoksa ham UDP soket tabanlı alım kullanır.
        """
        logger.info(f"Video alımı başlatılıyor: {self.name} (UDP:{self.port})")

        # GStreamer desteğini kontrol et
        has_gstreamer = False
        try:
            build_info = cv2.getBuildInformation()
            for line in build_info.split('\n'):
                if 'GStreamer' in line and 'YES' in line.upper():
                    has_gstreamer = True
                    break
        except Exception:
            pass

        if has_gstreamer:
            self._capture_loop_gstreamer()
        else:
            logger.info(f"{self.name}: GStreamer yok, UDP soket tabanlı alım kullanılacak.")
            self._capture_loop_udp_socket()

    def _capture_loop_gstreamer(self):
        """GStreamer pipeline ile video alımı."""
        pipeline = build_gst_receive_pipeline(self.port, self.width, self.height)
        logger.info(f"GStreamer pipeline: {pipeline[:80]}...")

        retry_count = 0
        max_retries = 50

        while self._running.is_set() and retry_count < max_retries:
            try:
                self._cap = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)

                if not self._cap.isOpened():
                    retry_count += 1
                    if retry_count <= 3 or retry_count % 10 == 0:
                        logger.warning(
                            f"{self.name}: GStreamer açılamadı, "
                            f"yeniden deneniyor ({retry_count}/{max_retries})..."
                        )
                    time.sleep(2.0)
                    continue

                logger.info(f"✓ {self.name}: Video akışı bağlandı (GStreamer)")
                self._connected = True
                retry_count = 0

                while self._running.is_set():
                    ret, frame = self._cap.read()
                    if not ret:
                        logger.warning(f"{self.name}: Kare okunamadı, yeniden bağlanılıyor...")
                        self._connected = False
                        break
                    self._fps_counter.append(time.monotonic())
                    with self._frame_lock:
                        self._frame = frame

            except Exception as e:
                logger.error(f"{self.name}: GStreamer hatası: {e}")
                self._connected = False
                retry_count += 1
                time.sleep(2.0)
            finally:
                if self._cap is not None:
                    self._cap.release()
                    self._cap = None

        if retry_count >= max_retries:
            logger.error(f"{self.name}: GStreamer maksimum deneme sayısına ulaşıldı!")
        logger.info(f"{self.name}: Video alımı sonlandırıldı.")

    def _capture_loop_udp_socket(self):
        """
        Ham UDP soket ile RTP/H264 paketlerini alır ve PyAV ile decode eder.

        OpenCV'nin GStreamer veya FFmpeg backend'ine ihtiyaç duymaz.
        RTP paketlerindeki H264 NAL birimlerini birleştirip PyAV ile çözer.
        """
        import struct

        try:
            import av
        except ImportError:
            logger.error(f"{self.name}: PyAV kütüphanesi bulunamadı! Kurulum: pip install av")
            return

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)  # 1MB buffer
        sock.bind(("0.0.0.0", self.port))
        sock.settimeout(1.0)

        logger.info(f"✓ {self.name}: UDP soket dinleniyor: 0.0.0.0:{self.port}")

        # PyAV H264 codec context
        codec = av.CodecContext.create('h264', 'r')
        codec.thread_type = 'AUTO'

        # H264 NAL birleştirme tamponu
        nal_buffer = bytearray()
        frame_nals = bytearray()
        first_packet = True
        decoded_count = 0

        while self._running.is_set():
            try:
                data, addr = sock.recvfrom(65535)

                if first_packet:
                    logger.info(f"✓ {self.name}: İlk paket alındı ({addr[0]}:{addr[1]}), akış başlıyor...")
                    self._connected = True
                    first_packet = False

                if len(data) < 12:
                    continue  # Geçersiz RTP paketi

                # RTP başlığını ayrıştır (12 byte)
                rtp_header = struct.unpack("!BBHII", data[:12])
                marker_bit = (rtp_header[1] >> 7) & 1  # Frame sonu işareti
                payload_type = rtp_header[1] & 0x7F
                seq_num = rtp_header[2]

                # RTP payload (H264 verisi)
                payload = data[12:]
                if len(payload) < 1:
                    continue

                # NAL birim tipi
                nal_type = payload[0] & 0x1F

                if nal_type >= 1 and nal_type <= 23:
                    # Tek NAL birimi — başlangıç kodu ekleyip tampona yaz
                    frame_nals.extend(b'\x00\x00\x00\x01')
                    frame_nals.extend(payload)

                elif nal_type == 28:
                    # FU-A (Fragmentasyon Birimi) — büyük NAL birimleri parçalanmış
                    if len(payload) < 2:
                        continue

                    fu_indicator = payload[0]
                    fu_header = payload[1]
                    start_bit = (fu_header >> 7) & 1
                    end_bit = (fu_header >> 6) & 1
                    nal_type_inner = fu_header & 0x1F

                    if start_bit:
                        # İlk parça — NAL başlığını oluştur
                        nal_buffer = bytearray()
                        reconstructed_nal = (fu_indicator & 0xE0) | nal_type_inner
                        nal_buffer.append(reconstructed_nal)
                        nal_buffer.extend(payload[2:])
                    else:
                        # Devam parçası
                        nal_buffer.extend(payload[2:])

                    if end_bit:
                        # Son parça — tamponu frame_nals'a ekle
                        frame_nals.extend(b'\x00\x00\x00\x01')
                        frame_nals.extend(nal_buffer)
                        nal_buffer = bytearray()

                # Marker bit = 1 ise frame tamamlandı, decode et
                if marker_bit and len(frame_nals) > 0:
                    frame_data = bytes(frame_nals)
                    frame_nals = bytearray()

                    try:
                        # PyAV ile H264 decode
                        packet = av.Packet(frame_data)
                        frames = codec.decode(packet)
                        for video_frame in frames:
                            # BGR numpy array'e dönüştür
                            img = video_frame.to_ndarray(format='bgr24')
                            decoded_count += 1
                            if decoded_count == 1:
                                logger.info(f"✓ {self.name}: İlk kare decode edildi ({img.shape[1]}x{img.shape[0]})")
                            self._fps_counter.append(time.monotonic())
                            with self._frame_lock:
                                self._frame = img
                    except av.error.InvalidDataError:
                        # Keyframe eksik, bekle
                        pass
                    except Exception as e:
                        if decoded_count == 0:
                            pass  # İlk keyframe bekleniyor
                        else:
                            logger.warning(f"{self.name}: Decode hatası: {e}")

            except socket.timeout:
                continue
            except Exception as e:
                if self._running.is_set():
                    logger.error(f"{self.name}: UDP soket hatası: {e}")
                break

        sock.close()
        self._connected = False
        logger.info(f"{self.name}: Video alımı sonlandırıldı.")

    def get_frame(self) -> Optional[np.ndarray]:
        """Son alınan kareyi döndürür (thread-safe)."""
        with self._frame_lock:
            return self._frame.copy() if self._frame is not None else None

    def get_fps(self) -> float:
        """Anlık FPS değerini hesaplar."""
        if len(self._fps_counter) < 2:
            return 0.0
        elapsed = self._fps_counter[-1] - self._fps_counter[0]
        if elapsed <= 0:
            return 0.0
        return (len(self._fps_counter) - 1) / elapsed

    @property
    def is_connected(self) -> bool:
        return self._connected

    def stop(self):
        """Video alımını durdurur."""
        self._running.clear()
        if hasattr(self, "_thread"):
            self._thread.join(timeout=3.0)


# ================================================================
#  JOYSTICK KALİBRASYON MODÜLÜ
# ================================================================

class JoystickCalibrator:
    """
    Joystick/Gamepad eksen kalibrasyon yöneticisi.
    
    Özellikler:
    - Sıfır noktası (neutral center offset) kalibrasyonu
    - Ölü bölge (deadzone) filtresi
    - Eksen tersleme (axis inversion)
    - Yapılandırmayı 'joystick_config.json' dosyasına kaydetme / yükleme
    - İnteraktif konsol kalibrasyon sihirbazı
    """

    CONFIG_FILE = os.path.join(os.path.dirname(__file__), "joystick_config.json")

    def __init__(self):
        self.deadzone: float = 0.08
        self.center_offsets: Dict[str, float] = {
            "left_x": 0.0, "left_y": 0.0,
            "right_x": 0.0, "right_y": 0.0,
            "lt": -1.0, "rt": -1.0
        }
        self.load_config()

    def load_config(self) -> bool:
        """Ayarları JSON dosyasından yükler."""
        if not os.path.exists(self.CONFIG_FILE):
            logger.info("Kalibrasyon dosyası bulunamadı, varsayılan değerler kullanılacak.")
            return False

        try:
            with open(self.CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                self.deadzone = float(data.get("deadzone", 0.08))
                self.center_offsets.update(data.get("center_offsets", {}))
                
                if "buttons" in data:
                    global BUTTON_MAP
                    BUTTON_MAP.clear()
                    BUTTON_MAP.update(data["buttons"])
                
                if "axes" in data:
                    global AXIS_MAP
                    AXIS_MAP.clear()
                    AXIS_MAP.update(data["axes"])
                    
                logger.info(f"✓ Joystick kalibrasyon dosyası yüklendi: {self.CONFIG_FILE}")
                return True
        except Exception as e:
            logger.warning(f"Kalibrasyon dosyası okuma hatası: {e}")
            return False

    def save_config(self) -> bool:
        """Mevcut kalibrasyonu JSON dosyasına kaydeder."""
        try:
            data = {
                "deadzone": self.deadzone,
                "center_offsets": self.center_offsets,
                "buttons": BUTTON_MAP,
                "axes": AXIS_MAP,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
            }
            with open(self.CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            logger.info(f"✓ Joystick kalibrasyonu kaydedildi: {self.CONFIG_FILE}")
            return True
        except Exception as e:
            logger.error(f"Kalibrasyon kaydetme hatası: {e}")
            return False

    def calibrate_center(self, raw_axes: Dict[str, float]) -> bool:
        """
        Şu anki ham eksen değerlerini sıfır (merkez) noktası olarak kaydeder.
        Joystick serbest bırakılmış pozisyondayken çağrılmalıdır.
        """
        for name, val in raw_axes.items():
            if name in ("lt", "rt"):
                continue
            self.center_offsets[name] = round(val, 4)
        
        logger.info(f"★ Merkez Kalibrasyonu Tamamlandı: {self.center_offsets}")
        return self.save_config()

    def process_all_axes(self, raw_axes: Dict[str, float]) -> Dict[str, float]:
        """Ham eksen sözlüğünü alır, kalibre edilmiş ve filtrelenmiş değerleri döner."""
        processed = {}
        for name, raw_val in raw_axes.items():
            offset = self.center_offsets.get(name, 0.0)
            val = raw_val - offset

            if abs(val) < self.deadzone:
                val = 0.0
            else:
                sign = 1.0 if val > 0 else -1.0
                val = sign * (abs(val) - self.deadzone) / (1.0 - self.deadzone)

            if AXIS_MAP.get(name, {}).get("inv", False):
                val = -val

            processed[name] = max(-1.0, min(1.0, val))

        return processed

    def interactive_cli_calibration(self):
        """İnteraktif konsol kalibrasyon sihirbazı."""
        print("\n==================================================")
        print("  JOYSTICK İNTERAKTİF KALİBRASYON SİHİRBAZI")
        print("==================================================\n")

        global AXIS_MAP

        if pygame is None:
            print("HATA: pygame kütüphanesi kurulu değil!")
            return

        pygame.init()
        pygame.joystick.init()

        if pygame.joystick.get_count() == 0:
            print("HATA: Bağlı joystick bulunamadı! Lütfen bir gamepad bağlayın.")
            return

        js = pygame.joystick.Joystick(0)
        js.init()
        print(f"Cihaz Algılandı: {js.get_name()} (Eksen sayısı: {js.get_numaxes()})\n")

        print("1. Adım: Joystick'i SERBEST BIRAKIN (merkez pozisyonda).")
        input("Hazır olduğunuzda ENTER tuşuna basın...")

        pygame.event.pump()
        raw_axes = {}
        for name, axis_info in AXIS_MAP.items():
            axis_id = axis_info.get("id", 0)
            if axis_id < js.get_numaxes():
                raw_axes[name] = js.get_axis(axis_id)
            else:
                raw_axes[name] = 0.0

        self.calibrate_center(raw_axes)

        print("\n2. Adım: Ölü bölge (Deadzone) ayarı.")
        current_dz = self.deadzone
        val_input = input(f"Varsayılan deadzone [{current_dz}] (değiştirmek için değer girin veya ENTER): ").strip()
        if val_input:
            try:
                self.deadzone = float(val_input)
                print(f"Yeni deadzone: {self.deadzone}")
            except ValueError:
                print("Geçersiz değer, varsayılan korundu.")

        print("\n3. Adım: Eksen yönü (Invert) testi.")
        for name in AXIS_MAP.keys():
            ans = input(f"'{name}' ekseni ters çevrilsin mi? (e/h) [h]: ").strip().lower()
            if "inv" not in AXIS_MAP[name]:
                AXIS_MAP[name]["inv"] = False
            AXIS_MAP[name]["inv"] = (ans == 'e')

        self.save_config()
        print("\n✓ Kalibrasyon başarıyla tamamlandı ve kaydedildi!")
        print(f"Ayar dosyası: {self.CONFIG_FILE}\n")
        pygame.quit()


# ================================================================
#  JOYSTICK KONTROLCÜ SINIFI
# ================================================================

class JoystickController:
    """
    Gamepad/joystick verisi okur ve UDP üzerinden Jetson'a gönderir.

    Paket formatı (MessagePack):
    {
        "main": {
            "thrust": [t1, t2, t3, t4, t5, t6],
            "gripper": 0/1,
            "lights": 0-100,
            "arm": 0/1,
            "mode": 0/1
        },
        "mini": {
            "thrust": [t1, t2, t3, t4],
            "gripper": 0/1,
            "lights": 0-100,
            "arm": 0/1
        },
        "seq": <artan sıra numarası>
    }
    """

    def __init__(self):
        self._running = threading.Event()
        self._running.set()

        self._joystick: Optional[Any] = None
        self._sock: Optional[socket.socket] = None
        self._seq: int = 0

        # Kontrol durumu (Sadece Mini araç için yerel durum tutuluyor)
        self._mini_arm: bool = False
        self._mini_gripper: bool = False
        self._mini_lights: int = 0

        # Düğme basma kenar algılama (edge detection)
        self._prev_buttons: Dict[str, bool] = {}

        # Son gönderilen kontrol verisi (telemetri overlay için)
        self._last_sent: Dict[str, Any] = {}

        # Bekleyen özel komutlar (motor_test vb. için)
        self._pending_commands = []
        self._data_lock = threading.Lock()
        
        self.raw_buttons = [False] * 32  # UI ışıkları için
        self.raw_axes = [0.0] * 8        # UI bar grafikleri için (thread-safe okuma)
        
        # Hedef Jetson IP (Discovery tarafından güncellenebilir)
        self._thread = None
        self.target_ip = JETSON_IP
        self.calibrator = JoystickCalibrator()
        self.raw_buttons = [False] * 32  # UI ışıkları için tüm butonların anlık durumu

    def start(self):
        """Joystick thread'ini başlatır."""
        if pygame is None:
            logger.warning("pygame yüklü değil, joystick devre dışı.")
            return

        self._thread = threading.Thread(
            target=self._joystick_loop,
            name="Joystick",
            daemon=True,
        )
        self._thread.start()

    def _joystick_loop(self):
        """Joystick okuma ve kontrol gönderme ana döngüsü."""
        logger.info("Joystick thread başlatılıyor...")

        # pygame başlat (sadece joystick alt sistemi)
        pygame.init()
        pygame.joystick.init()

        # UDP soketi oluştur
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)

        # Joystick bağlantısını bekle
        while self._running.is_set():
            pygame.event.pump()  # Olay kuyruğunu güncelle

            if pygame.joystick.get_count() > 0:
                self._joystick = pygame.joystick.Joystick(0)
                self._joystick.init()
                logger.info(
                    f"✓ Joystick bulundu: {self._joystick.get_name()} "
                    f"(Eksen: {self._joystick.get_numaxes()}, "
                    f"Düğme: {self._joystick.get_numbuttons()})"
                )
                break

            logger.info("Joystick bekleniyor... (bağlayın ve tekrar deneyin)")
            time.sleep(2.0)

        if self._joystick is None:
            logger.warning("Joystick bulunamadı, thread sonlanıyor.")
            return

        # Ana kontrol döngüsü
        while self._running.is_set():
            loop_start = time.monotonic()

            try:
                pygame.event.pump()
                
                # Tüm düğme durumlarını kaydet (GUI ışıkları için)
                if self._joystick:
                    num_btns = min(self._joystick.get_numbuttons(), 32)
                    for i in range(num_btns):
                        self.raw_buttons[i] = bool(self._joystick.get_button(i))
                    
                    num_axes_total = min(self._joystick.get_numaxes(), 8)
                    for i in range(num_axes_total):
                        self.raw_axes[i] = float(self._joystick.get_axis(i))

                # Eksenleri oku
                axes = self._read_axes()

                # Düğmeleri oku (kenar algılamalı)
                buttons = self._read_buttons()

                # Motor değerlerini hesapla
                main_thrust = self._compute_main_thrust(axes)
                mini_thrust = self._compute_mini_thrust(axes)

                # Kontrol paketi oluştur
                self._seq += 1
                packet = {
                    "main": {
                        "thrust": main_thrust["motors"],
                        "x": main_thrust["x"],
                        "y": main_thrust["y"],
                        "z": main_thrust["z"],
                        "r": main_thrust["r"],
                    },
                    "mini": {
                        "thrust": mini_thrust,
                        "gripper": int(self._mini_gripper),
                        "lights": self._mini_lights,
                        "arm": int(self._mini_arm),
                    },
                    "seq": self._seq,
                    "ts": time.monotonic_ns() if hasattr(time, 'monotonic_ns') else int(time.monotonic() * 1e9),
                }

                # Tüm buton olaylarını (rising edge) "main" paketine ekle
                packet["main"].update(buttons)

                # Bekleyen özel komutlar varsa (örn: motor_test) pakete ekle
                with self._data_lock:
                    if self._pending_commands:
                        packet["main"].update(self._pending_commands.pop(0))

                # MessagePack ile paketle ve gönder
                raw = msgpack.packb(packet, use_bin_type=True)
                self._sock.sendto(raw, (self.target_ip, CONTROL_PORT))

                with self._data_lock:
                    self._last_sent = packet

            except pygame.error as e:
                logger.warning(f"Joystick hatası: {e}")
                time.sleep(1.0)
            except OSError as e:
                logger.error(f"UDP gönderim hatası: {e}")
                time.sleep(0.5)
            except Exception as e:
                logger.error(f"Joystick döngü hatası: {e}", exc_info=True)
                time.sleep(0.5)

            # Gönderim hızını koru
            elapsed = time.monotonic() - loop_start
            sleep_time = CONTROL_SEND_RATE - elapsed
            if sleep_time > 0:
                time.sleep(sleep_time)

        # Temizlik
        if self._sock:
            self._sock.close()
        pygame.joystick.quit()
        pygame.quit()
        logger.info("Joystick thread sonlandırıldı.")

    def calibrate_center(self) -> bool:
        """Mevcut joystick konumunu merkez sıfır noktası olarak kalibre eder."""
        if not self._joystick:
            return False
        pygame.event.pump()
        raw_axes = {}
        for name, axis_info in AXIS_MAP.items():
            axis_id = axis_info.get("id", 0)
            if axis_id < self._joystick.get_numaxes():
                raw_axes[name] = self._joystick.get_axis(axis_id)
            else:
                raw_axes[name] = 0.0
        return self.calibrator.calibrate_center(raw_axes)

    def send_motor_test(self, motor_id: int, throttle: float):
        """Motor test komutunu kuyruğa ekler."""
        with self._data_lock:
            self._pending_commands.append({"motor_test": {"motor": motor_id, "throttle": throttle}})

    def send_param_set(self, param_id: str, param_value: float):
        """Parametre ayar komutunu kuyruğa ekler."""
        with self._data_lock:
            self._pending_commands.append({"param_set": {"param_id": param_id, "param_value": param_value}})

    def send_button_event(self, func_name: str):
        """Düğme olaylarını (arm, disarm vb.) kuyruğa ekler."""
        with self._data_lock:
            self._pending_commands.append({func_name: True})

    def _read_axes(self) -> Dict[str, float]:
        """
        Joystick eksenlerini okur ve kalibrasyon modülünden geçirir.

        Returns:
            Eksen adı → değer (-1.0 .. +1.0) sözlüğü
        """
        raw_axes = {}
        for name, axis_info in AXIS_MAP.items():
            axis_id = axis_info.get("id", 0)
            if axis_id < self._joystick.get_numaxes():
                raw_axes[name] = self._joystick.get_axis(axis_id)
            else:
                raw_axes[name] = 0.0

        return self.calibrator.process_all_axes(raw_axes)

    def _read_buttons(self) -> Dict[str, bool]:
        """
        Düğmeleri okur ve kenar algılama (rising edge) uygular.

        Kenar algılama: Düğmeye basıldığı an (0→1 geçişi) tespit edilir.
        Bu sayede düğme basılı tutulduğunda sürekli tetiklenmez.
        """
        buttons = {}

        for name, btn_id in BUTTON_MAP.items():
            if btn_id < self._joystick.get_numbuttons():
                pressed = bool(self._joystick.get_button(btn_id))
                prev = self._prev_buttons.get(name, False)

                # Rising edge: Yeni basış mı?
                rising = pressed and not prev
                buttons[name] = rising

                self._prev_buttons[name] = pressed
            else:
                buttons[name] = False

        # Düğme olaylarını işle (sadece Mini araç için yerel toggle)
        if buttons.get("mini_arm"):
            self._mini_arm = not self._mini_arm
            logger.info(f"Minik Araç ARM: {'AKTİF' if self._mini_arm else 'PASİF'}")

        if buttons.get("mini_gripper"):
            self._mini_gripper = not self._mini_gripper
            logger.info(f"Mini Tutucu: {'AÇIK' if self._mini_gripper else 'KAPALI'}")

        return buttons

    def _compute_main_thrust(self, axes: Dict[str, float]) -> list:
        """
        Ana Araç motor değerlerini joystick eksenlerinden hesaplar.

        6 motorlu ROV konfigürasyonu (örnek):
          Motor 0,1: Yatay ileri/geri (sol/sağ)
          Motor 2,3: Yatay yandan (strafe sol/sağ)
          Motor 4,5: Dikey (yukarı/aşağı)

        Bu haritalama ROV'un fiziksel motor yerleşimine göre
        değiştirilmelidir.

        Args:
            axes: Joystick eksen değerleri

        Returns:
            6 elemanlı motor gücü listesi (-100..+100)
        """
        # Eksen değerlerini -100..+100 aralığına ölçekle
        forward = -axes.get("left_y", 0) * 100      # İleri (+) / Geri (-)
        yaw     =  axes.get("left_x", 0) * 100      # Sağa (+) / Sola (-)
        strafe  =  axes.get("right_x", 0) * 100     # Sağa (+) / Sola (-)
        vertical = -axes.get("right_y", 0) * 100     # Yukarı (+) / Aşağı (-)

        # Diferansiyel karıştırma (mixing)
        m0 = self._clamp(forward + yaw)    # Sol ileri motor
        m1 = self._clamp(forward - yaw)    # Sağ ileri motor
        m2 = self._clamp(strafe + yaw)     # Sol yan motor
        m3 = self._clamp(strafe - yaw)     # Sağ yan motor
        m4 = self._clamp(vertical)         # Sol dikey motor
        m5 = self._clamp(vertical)         # Sağ dikey motor
        
        # ArduSub (MAVLink MANUAL_CONTROL) için eksen değerlerini hesapla (-1000 .. +1000)
        mav_x = int(-axes.get("left_y", 0) * 1000)  # İleri/Geri
        mav_y = int(axes.get("right_x", 0) * 1000)  # Sağ/Sol Strafe
        # ArduSub Z ekseni (Throttle) 0 ile 1000 arasındadır (500 Merkez)
        # Joystick right_y: -1 (yukarı), +1 (aşağı) -> Z: 1000 (Yukarı), 0 (Aşağı)
        mav_z = int(-axes.get("right_y", 0) * 500) + 500 
        mav_r = int(axes.get("left_x", 0) * 1000)   # Dönüş (Yaw)

        return {
            "motors": [int(m0), int(m1), int(m2), int(m3), int(m4), int(m5)],
            "x": mav_x,
            "y": mav_y,
            "z": mav_z,
            "r": mav_r
        }

    def _compute_mini_thrust(self, axes: Dict[str, float]) -> list:
        """
        Minik Araç motor değerlerini hesaplar.

        4 motorlu basit konfigürasyon:
          Motor 0,1: Yatay (ileri/geri + yaw)
          Motor 2,3: Dikey

        Minik araç kontrolü tetikler (LT/RT) ile yapılabilir
        veya ayrı bir joystick modu uygulanabilir.

        Args:
            axes: Joystick eksen değerleri

        Returns:
            4 elemanlı motor gücü listesi (-100..+100)
        """
        # Tetikleri minik araç kontrolü için kullan
        # LT: Aşağı, RT: Yukarı (0..1 aralığında)
        lt = axes.get("lt", 0)
        rt = axes.get("rt", 0)

        # Tetikler -1..+1 aralığında gelebilir, 0..1'e normalize et
        lt_norm = (lt + 1) / 2  # 0..1
        rt_norm = (rt + 1) / 2  # 0..1

        mini_vertical = (rt_norm - lt_norm) * 100  # Yukarı - Aşağı

        # Basit mod: Minik araç sadece dikey hareket
        m0 = 0                                # Sol yatay
        m1 = 0                                # Sağ yatay
        m2 = int(self._clamp(mini_vertical))  # Sol dikey
        m3 = int(self._clamp(mini_vertical))  # Sağ dikey

        return [m0, m1, m2, m3]

    @staticmethod
    def _clamp(value: float, min_val: float = -100, max_val: float = 100) -> float:
        """Değeri belirtilen aralığa sıkıştırır."""
        return max(min_val, min(max_val, value))

    def get_last_sent(self) -> Dict[str, Any]:
        """Son gönderilen kontrol verisini döndürür (thread-safe)."""
        with self._data_lock:
            return self._last_sent.copy()

    def stop(self):
        """Joystick thread'ini durdurur."""
        self._running.clear()
        if hasattr(self, "_thread"):
            self._thread.join(timeout=3.0)


# ================================================================
#  TELEMETRİ ALICI SINIFI
# ================================================================

class TelemetryReceiver:
    """Jetson'dan gelen birleştirilmiş telemetri verilerini alır."""

    def __init__(self):
        self._running = threading.Event()
        self._running.set()

        self._data: Dict[str, Any] = {}
        self._data_lock = threading.Lock()
        self._connected: bool = False
        self._last_recv_time: float = 0

    def start(self):
        """Telemetri alım thread'ini başlatır."""
        self._thread = threading.Thread(
            target=self._receive_loop,
            name="Telemetry",
            daemon=True,
        )
        self._thread.start()

    def _receive_loop(self):
        """UDP soketinden telemetri paketlerini okur."""
        logger.info(f"Telemetri alımı başlatılıyor (UDP:{TELEMETRY_PORT})")

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(SOCKET_TIMEOUT)

        try:
            sock.bind(("0.0.0.0", TELEMETRY_PORT))
            logger.info(f"✓ Telemetri soketi dinleniyor: 0.0.0.0:{TELEMETRY_PORT}")
        except OSError as e:
            logger.error(f"Telemetri soket bağlama hatası: {e}")
            return

        while self._running.is_set():
            try:
                raw, addr = sock.recvfrom(UDP_BUFFER_SIZE)
                data = msgpack.unpackb(raw, raw=False)

                with self._data_lock:
                    self._data = data
                    self._last_recv_time = time.monotonic()
                    self._connected = True

            except socket.timeout:
                # Zaman aşımı kontrolü
                if (self._last_recv_time > 0 and
                    time.monotonic() - self._last_recv_time > 3.0):
                    self._connected = False
                continue
            except (msgpack.UnpackException, ValueError) as e:
                logger.warning(f"Telemetri çözümleme hatası: {e}")
            except OSError as e:
                if self._running.is_set():
                    logger.error(f"Telemetri soket hatası: {e}")
                break

        sock.close()
        logger.info("Telemetri alımı sonlandırıldı.")

    def get_data(self) -> Dict[str, Any]:
        """Son alınan telemetri verisini döndürür."""
        with self._data_lock:
            return self._data.copy()

    @property
    def is_connected(self) -> bool:
        return self._connected

    def stop(self):
        self._running.clear()
        if hasattr(self, "_thread"):
            self._thread.join(timeout=3.0)


# ================================================================
#  OSD (ON-SCREEN DISPLAY) - EKRAN ÜZERİ BİLGİ KATMANI
# ================================================================

class OSD:
    """
    Video karelerinin üzerine telemetri ve durum bilgisi çizer.

    Kullanılan OpenCV çizim fonksiyonları:
    - putText: Metin yazma
    - rectangle: Arka plan kutusu
    - line: Çizgi (pusula göstergesi vb.)
    """

    # Renk tanımları (BGR)
    COLOR_BG      = (0, 0, 0)
    COLOR_TEXT    = (255, 255, 255)
    COLOR_GREEN   = (0, 255, 0)
    COLOR_RED     = (0, 0, 255)
    COLOR_YELLOW  = (0, 255, 255)
    COLOR_CYAN    = (255, 255, 0)

    FONT = cv2.FONT_HERSHEY_SIMPLEX
    FONT_SCALE = 0.45
    THICKNESS = 1

    @classmethod
    def draw_telemetry(
        cls,
        frame: np.ndarray,
        telemetry: Dict[str, Any],
        label: str = "ANA",
        position: str = "left"
    ) -> np.ndarray:
        """
        Kare üzerine telemetri bilgisi çizer.

        Args:
            frame:     Video karesi (BGR)
            telemetry: Telemetri sözlüğü
            label:     Etiket ("ANA" veya "MİNİ")
            position:  Konum ("left" veya "right")

        Returns:
            Üzerine çizim yapılmış kare
        """
        if frame is None:
            return frame

        h, w = frame.shape[:2]
        x = 10 if position == "left" else w - 200
        y_start = 25

        # Yarı saydam arka plan kutusu
        overlay = frame.copy()
        box_w = 190
        box_h = 180
        cv2.rectangle(overlay, (x - 5, y_start - 18), (x + box_w, y_start + box_h),
                       cls.COLOR_BG, -1)
        cv2.addWeighted(overlay, 0.6, frame, 0.4, 0, frame)

        # Başlık
        cv2.putText(frame, f"[{label}]", (x, y_start),
                     cls.FONT, 0.55, cls.COLOR_CYAN, cls.THICKNESS)

        # Telemetri satırları
        lines = []
        if telemetry:
            lines = [
                f"Derinlik : {telemetry.get('depth', 0):.2f} m",
                f"Yon      : {telemetry.get('heading', 0):.1f} deg",
                f"Yalpa    : {telemetry.get('roll', 0):.1f} deg",
                f"Yunuslama: {telemetry.get('pitch', 0):.1f} deg",
                f"Su Sicak : {telemetry.get('temp_water', 0):.1f} C",
                f"Batarya  : {telemetry.get('battery_v', 0):.1f} V",
            ]

            # Sızıntı uyarısı
            if telemetry.get("leak", False):
                lines.append("!! SIZINTI ALGILANDI !!")

            # Silahlanma durumu
            armed = telemetry.get("armed", False)
            lines.append(f"Durum    : {'ARMED' if armed else 'DISARMED'}")
        else:
            lines.append("Telemetri bekleniyor...")

        for i, line in enumerate(lines):
            y = y_start + 22 + i * 18

            # Sızıntı uyarısı kırmızı, diğerleri beyaz
            color = cls.COLOR_RED if "SIZINTI" in line else cls.COLOR_TEXT
            if "ARMED" in line and "DIS" not in line:
                color = cls.COLOR_GREEN

            cv2.putText(frame, line, (x, y),
                         cls.FONT, cls.FONT_SCALE, color, cls.THICKNESS)

        return frame

    @classmethod
    def draw_status_bar(
        cls,
        frame: np.ndarray,
        fps: float,
        jetson_connected: bool,
        pi_connected: bool,
        telem_connected: bool,
        control_seq: int = 0,
    ) -> np.ndarray:
        """Alt durum çubuğu çizer."""
        if frame is None:
            return frame

        h, w = frame.shape[:2]

        # Arka plan
        overlay = frame.copy()
        cv2.rectangle(overlay, (0, h - 30), (w, h), cls.COLOR_BG, -1)
        cv2.addWeighted(overlay, 0.7, frame, 0.3, 0, frame)

        y = h - 10

        # FPS
        cv2.putText(frame, f"FPS: {fps:.0f}", (10, y),
                     cls.FONT, cls.FONT_SCALE, cls.COLOR_TEXT, cls.THICKNESS)

        # Bağlantı durumları
        jetson_icon = "JETSON:OK" if jetson_connected else "JETSON:--"
        jetson_color = cls.COLOR_GREEN if jetson_connected else cls.COLOR_RED
        cv2.putText(frame, jetson_icon, (100, y),
                     cls.FONT, cls.FONT_SCALE, jetson_color, cls.THICKNESS)

        pi_icon = "PI:OK" if pi_connected else "PI:--"
        pi_color = cls.COLOR_GREEN if pi_connected else cls.COLOR_RED
        cv2.putText(frame, pi_icon, (220, y),
                     cls.FONT, cls.FONT_SCALE, pi_color, cls.THICKNESS)

        telem_icon = "TELEM:OK" if telem_connected else "TELEM:--"
        telem_color = cls.COLOR_GREEN if telem_connected else cls.COLOR_RED
        cv2.putText(frame, telem_icon, (310, y),
                     cls.FONT, cls.FONT_SCALE, telem_color, cls.THICKNESS)

        # Kontrol sıra numarası
        cv2.putText(frame, f"SEQ: {control_seq}", (w - 120, y),
                     cls.FONT, cls.FONT_SCALE, cls.COLOR_YELLOW, cls.THICKNESS)

        return frame

    @classmethod
    def create_no_signal_frame(cls, width: int, height: int, label: str) -> np.ndarray:
        """Sinyal yokken gösterilecek 'NO SIGNAL' karesi oluşturur."""
        frame = np.zeros((height, width, 3), dtype=np.uint8)

        # Merkeze "NO SIGNAL" yaz
        text = f"NO SIGNAL - {label}"
        text_size = cv2.getTextSize(text, cls.FONT, 0.8, 2)[0]
        x = (width - text_size[0]) // 2
        y = (height + text_size[1]) // 2
        cv2.putText(frame, text, (x, y),
                     cls.FONT, 0.8, cls.COLOR_RED, 2)

        # Alt bilgi
        sub_text = "Video akisi bekleniyor..."
        sub_size = cv2.getTextSize(sub_text, cls.FONT, 0.5, 1)[0]
        x2 = (width - sub_size[0]) // 2
        cv2.putText(frame, sub_text, (x2, y + 30),
                     cls.FONT, 0.5, cls.COLOR_YELLOW, 1)

        return frame

    @classmethod
    def draw_notification(cls, frame: np.ndarray, text: str) -> np.ndarray:
        """Ekran üst ortasına bildirim kutusu çizer."""
        if frame is None or not text:
            return frame

        h, w = frame.shape[:2]
        overlay = frame.copy()
        text_size = cv2.getTextSize(text, cls.FONT, 0.65, 2)[0]
        x = (w - text_size[0]) // 2
        y = 45

        cv2.rectangle(overlay, (x - 15, y - 25), (x + text_size[0] + 15, y + 10), cls.COLOR_BG, -1)
        cv2.addWeighted(overlay, 0.75, frame, 0.25, 0, frame)
        cv2.rectangle(frame, (x - 15, y - 25), (x + text_size[0] + 15, y + 10), cls.COLOR_CYAN, 1)
        cv2.putText(frame, text, (x, y), cls.FONT, 0.65, cls.COLOR_YELLOW, 2)
        return frame


# ================================================================
#  ANA UYGULAMA
# ================================================================

class GroundStation:
    """
    Yer İstasyonu ana uygulaması.

    Tüm bileşenleri (video, joystick, telemetri) koordine eder
    ve OpenCV penceresinde birleştirilmiş görüntüyü sunar.
    """

    def __init__(self):
        self._running = True
        self.notification_msg: str = ""
        self.notification_time: float = 0.0

        # Bileşenleri oluştur
        self.video_jetson = VideoReceiver(
            "Jetson", VIDEO_PORT_JETSON,
            JETSON_VIDEO_WIDTH, JETSON_VIDEO_HEIGHT
        )
        self.video_pi = VideoReceiver(
            "Pi", VIDEO_PORT_PI,
            PI_VIDEO_WIDTH, PI_VIDEO_HEIGHT
        )
        self.joystick = JoystickController()
        self.telemetry = TelemetryReceiver()

        # Discovery modülü
        self._discovery = None
        if DISCOVERY_AVAILABLE:
            try:
                self._discovery = DeviceDiscovery(role="pc")
                self._discovery.on_peer_found(self._on_peer_discovered)
                self._discovery.on_peer_lost(self._on_peer_lost)
            except Exception as e:
                logger.warning(f"Discovery başlatılamadı: {e}. Statik IP kullanılacak.")

    def _on_peer_discovered(self, role, ip, info):
        if role == "jetson":
            old_ip = self.joystick.target_ip
            if old_ip != ip:
                self.joystick.target_ip = ip
                logger.info(f"Jetson IP güncellendi: {old_ip} → {ip}")

    def _on_peer_lost(self, role, last_ip):
        if role == "jetson":
            logger.warning(f"Jetson bağlantısı koptu (son IP: {last_ip})")

    def run(self):
        """Ana döngüyü başlatır."""

        logger.info("=" * 60)
        logger.info("  YER İSTASYONU BAŞLATILIYOR")
        logger.info("=" * 60)
        logger.info(f"  Jetson Video  : UDP:{VIDEO_PORT_JETSON}")
        logger.info(f"  Pi Video      : UDP:{VIDEO_PORT_PI}")
        if self._discovery:
            logger.info("  Mod           : OTOMATİK KEŞİF (Auto-Discovery)")
        else:
            logger.info("  Mod           : STATİK IP")
        logger.info(f"  Kontrol Hedef : {self.joystick.target_ip}:{CONTROL_PORT}")
        logger.info(f"  Telemetri     : UDP:{TELEMETRY_PORT}")
        logger.info("=" * 60)

        # Tüm bileşenleri başlat
        if self._discovery:
            self._discovery.start()
            
        self.video_jetson.start()
        self.video_pi.start()
        self.joystick.start()
        self.telemetry.start()

        # OpenCV pencere adları
        WINDOW_NAME = "ROV Yer Istasyonu - Teknofest"

        cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(WINDOW_NAME, 1920, 540)

        logger.info("")
        logger.info("Pencere acildi. Cikis icin 'q' veya ESC tusuna basin.")
        logger.info("")

        # "No Signal" kareleri (video gelmeden önce gösterilir)
        no_signal_jetson = OSD.create_no_signal_frame(
            JETSON_VIDEO_WIDTH, JETSON_VIDEO_HEIGHT, "JETSON CAM"
        )
        no_signal_pi = OSD.create_no_signal_frame(
            PI_VIDEO_WIDTH, PI_VIDEO_HEIGHT, "PI CAM"
        )

        try:
            while self._running:
                # ── Video karelerini al ──
                frame_jetson = self.video_jetson.get_frame()
                frame_pi = self.video_pi.get_frame()

                # Sinyal yoksa placeholder göster
                if frame_jetson is None:
                    frame_jetson = no_signal_jetson.copy()
                if frame_pi is None:
                    frame_pi = no_signal_pi.copy()

                # ── Telemetri verilerini al ──
                telem_data = self.telemetry.get_data()
                main_telem = telem_data.get("main", {})
                mini_telem = telem_data.get("mini", {})

                # ── OSD çiz ──
                # Jetson kamerasına ana araç telemetrisi
                frame_jetson = OSD.draw_telemetry(
                    frame_jetson, main_telem, "ANA ARAC", "left"
                )

                # Pi kamerasına minik araç telemetrisi
                frame_pi = OSD.draw_telemetry(
                    frame_pi, mini_telem, "MINIK ARAC", "left"
                )

                # ── Kareleri yan yana birleştir ──
                # Pi karesini Jetson boyutuna ölçekle
                frame_pi_resized = cv2.resize(
                    frame_pi,
                    (JETSON_VIDEO_WIDTH, JETSON_VIDEO_HEIGHT),
                    interpolation=cv2.INTER_LINEAR,
                )

                combined = np.hstack([frame_jetson, frame_pi_resized])

                # ── Alt durum çubuğu ──
                control_data = self.joystick.get_last_sent()
                combined = OSD.draw_status_bar(
                    combined,
                    fps=self.video_jetson.get_fps(),
                    jetson_connected=self.video_jetson.is_connected,
                    pi_connected=self.video_pi.is_connected,
                    telem_connected=self.telemetry.is_connected,
                    control_seq=control_data.get("seq", 0),
                )

                # ── Göster ──
                if self.notification_msg and (time.monotonic() - self.notification_time < 3.0):
                    combined = OSD.draw_notification(combined, self.notification_msg)
                else:
                    self.notification_msg = ""

                cv2.imshow(WINDOW_NAME, combined)

                # Her 5 saniyede bir terminale yaşadığını ve Jetson'u beklediğini yaz (Kullanıcı arayüzün donmadığını görsün)
                current_time = time.monotonic()
                if not hasattr(self, "_last_status_print"):
                    self._last_status_print = current_time
                elif current_time - self._last_status_print > 5.0:
                    if not self.telemetry.is_connected:
                        logger.info(f"Bekleniyor... Jetson'dan sinyal gelmiyor (Hedef IP: {self.joystick.target_ip})")
                    else:
                        logger.info("Jetson ile bağlantı aktif ✓")
                    self._last_status_print = current_time

                # Tuş kontrolü (1ms bekle – OpenCV pencere güncellemesi için zorunlu)
                key = cv2.waitKey(1) & 0xFF
                if key == ord('q') or key == 27:  # 'q' veya ESC
                    logger.info("Çıkış tuşu algılandı.")
                    break
                elif key == ord('c'):
                    if self.joystick.calibrate_center():
                        self.notification_msg = "✓ Joystick Sıfır Noktası Kalibre Edildi!"
                        self.notification_time = time.monotonic()
                        logger.info("Sıfır noktası kalibrasyonu yapıldı ve kaydedildi.")
                elif key == ord('s'):
                    logger.info("Ayarlar penceresi açılıyor...")
                    open_settings_window(self.joystick)
                    self.notification_msg = "✓ Ayarlar güncellendi!"
                    self.notification_time = time.monotonic()
                elif key == ord('m'):
                    logger.info("Motor Test arayüzü açılıyor...")
                    open_motor_test_window(self.joystick)
                    self.notification_msg = "✓ Motor Testi kapatıldı."
                    self.notification_time = time.monotonic()

        except KeyboardInterrupt:
            logger.info("Ctrl+C algılandı.")
        except Exception as e:
            logger.error(f"Ana döngü hatası: {e}", exc_info=True)
        finally:
            self._shutdown()

    def _shutdown(self):
        """Tüm bileşenleri temiz bir şekilde kapatır."""
        logger.info("Yer istasyonu kapatılıyor...")

        self._running = False

        if self._discovery:
            self._discovery.stop()

        self.video_jetson.stop()
        self.video_pi.stop()
        self.joystick.stop()
        self.telemetry.stop()

        cv2.destroyAllWindows()

        logger.info("Yer istasyonu kapatıldı ✓")


# ================================================================
#  GUI (TKINTER AYARLAR PENCERESİ)
# ================================================================

def open_settings_window(joystick_controller):
    """Tkinter tabanlı ayarlar penceresini açar."""
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Joystick Ayarları")
    root.geometry("400x600")
    
    # Pencereyi en üstte tut
    root.attributes('-topmost', True)
    root.focus_force()

    notebook = ttk.Notebook(root)
    notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

    # ==========================
    # 1. DÜĞMELER SEKMESİ
    # ==========================
    tab_buttons = ttk.Frame(notebook)
    notebook.add(tab_buttons, text="Düğmeler")

    func_names = [
        "-Boş-", 
        "arm", "disarm",
        "mode_manual", "mode_stabilize", "mode_depth_hold", "mode_acro", "mode_auto",
        "lights_brighter", "lights_dimmer", 
        "camera_tilt_up", "camera_tilt_down", "camera_center",
        "relay_1_toggle", "relay_2_toggle",
        "gripper_grab", "gripper_release"
    ]
    
    current_map = {}
    for func, btn_id in BUTTON_MAP.items():
        current_map[btn_id] = func

    vars_dict = {}

    lbl_info = tk.Label(tab_buttons, text="Düğme İşlevlerini Seçin", font=("Arial", 12, "bold"))
    lbl_info.pack(pady=5)

    btn_canvas = tk.Canvas(tab_buttons)
    btn_scrollbar = ttk.Scrollbar(tab_buttons, orient="vertical", command=btn_canvas.yview)
    btn_scrollable_frame = ttk.Frame(btn_canvas)

    btn_scrollable_frame.bind(
        "<Configure>",
        lambda e: btn_canvas.configure(scrollregion=btn_canvas.bbox("all"))
    )

    btn_canvas.create_window((0, 0), window=btn_scrollable_frame, anchor="nw")
    btn_canvas.configure(yscrollcommand=btn_scrollbar.set)

    btn_canvas.pack(side="left", fill="both", expand=True)
    btn_scrollbar.pack(side="right", fill="y")

    js = joystick_controller._joystick
    lights = {}

    for i in range(16):
        row = tk.Frame(btn_scrollable_frame)
        row.pack(fill=tk.X, pady=4)
        
        light = tk.Canvas(row, width=16, height=16, highlightthickness=0)
        light.pack(side=tk.LEFT, padx=5)
        circle = light.create_oval(2, 2, 14, 14, fill="gray")
        lights[i] = (light, circle)

        lbl = tk.Label(row, text=f"Düğme {i} :", width=10, anchor="e")
        lbl.pack(side=tk.LEFT, padx=5)
        
        var = tk.StringVar(value=current_map.get(i, "-Boş-"))
        vars_dict[i] = var
        
        cb = ttk.Combobox(row, textvariable=var, values=func_names, state="readonly", width=18)
        cb.pack(side=tk.LEFT, padx=5)

    # ==========================
    # 2. EKSENLER SEKMESİ
    # ==========================
    tab_axes = ttk.Frame(notebook)
    notebook.add(tab_axes, text="Eksenler")

    lbl_axes_info = tk.Label(tab_axes, text="Eksen Haritalaması", font=("Arial", 12, "bold"))
    lbl_axes_info.pack(pady=5)

    axes_vars = {}
    axes_inv_vars = {}
    axis_bars = {}

    axis_names = ["left_x", "left_y", "right_x", "right_y", "lt", "rt"]
    axis_labels = {
        "left_x": "Sol X (Sağ/Sol Dönüş)",
        "left_y": "Sol Y (İleri/Geri)",
        "right_x": "Sağ X (Yengeç Kayma)",
        "right_y": "Sağ Y (Derinlik İnip Çıkma)",
        "lt": "Sol Tetik (LT)",
        "rt": "Sağ Tetik (RT)"
    }
    axis_ids = [str(i) for i in range(8)]

    for name in axis_names:
        row = tk.Frame(tab_axes)
        row.pack(fill=tk.X, pady=8, padx=10)
        
        lbl = tk.Label(row, text=f"{axis_labels[name]}:", width=22, anchor="e")
        lbl.pack(side=tk.LEFT, padx=5)

        current_info = AXIS_MAP.get(name, {"id": 0, "inv": False})
        
        var_id = tk.StringVar(value=str(current_info.get("id", 0)))
        axes_vars[name] = var_id

        cb_axis = ttk.Combobox(row, textvariable=var_id, values=axis_ids, state="readonly", width=5)
        cb_axis.pack(side=tk.LEFT, padx=5)

        var_inv = tk.BooleanVar(value=current_info.get("inv", False))
        axes_inv_vars[name] = var_inv

        chk_inv = tk.Checkbutton(row, text="Ters Çevir", variable=var_inv)
        chk_inv.pack(side=tk.LEFT, padx=10)

        # Canlı değer barı (Canvas)
        cvs = tk.Canvas(row, width=100, height=15, bg="#2b2b2b", highlightthickness=1, highlightbackground="#555")
        cvs.pack(side=tk.LEFT, padx=10)
        # Merkez çizgisi
        cvs.create_line(50, 0, 50, 15, fill="gray", dash=(2, 2))
        bar = cvs.create_rectangle(50, 2, 50, 13, fill="lime green", width=0)
        axis_bars[name] = (cvs, bar)

    # ==========================
    # ORTAK IŞIK VE EKSEN GÜNCELLEME
    # ==========================
    def update_gui():
        if js is not None:
            # 1. Düğme Işıklarını Güncelle
            num_btns = js.get_numbuttons()
            for i in range(16):
                if i < num_btns:
                    pressed = joystick_controller.raw_buttons[i]
                    color = "lime green" if pressed else "gray"
                    lights[i][0].itemconfig(lights[i][1], fill=color)

            # 2. Eksen Barlarını Güncelle
            for name, (cvs, bar) in axis_bars.items():
                try:
                    axis_id = int(axes_vars[name].get())
                    if axis_id < 8:
                        val = joystick_controller.raw_axes[axis_id]
                        if axes_inv_vars[name].get():
                            val = -val
                        
                        # Piksel genişliğini hesapla (-1.0 -> 0px, 1.0 -> 100px)
                        px = int(50 + (val * 50))
                        color = "#00FF00" if abs(val) > 0.1 else "gray"
                        
                        if val > 0:
                            cvs.coords(bar, 50, 2, px, 13)
                        else:
                            cvs.coords(bar, px, 2, 50, 13)
                        cvs.itemconfig(bar, fill=color)
                except ValueError:
                    pass

        if root.winfo_exists():
            root.after(50, update_gui)

    update_gui()

    def save_and_close():
        global BUTTON_MAP, AXIS_MAP
        BUTTON_MAP.clear()
        for i in range(16):
            val = vars_dict[i].get()
            if val != "-Boş-":
                BUTTON_MAP[val] = i
        
        for name in axis_names:
            AXIS_MAP[name] = {
                "id": int(axes_vars[name].get()),
                "inv": axes_inv_vars[name].get()
            }
        
        joystick_controller.calibrator.save_config()
        root.destroy()

    btn_save = tk.Button(root, text="Kaydet", command=save_and_close, bg="#4CAF50", fg="white", font=("Arial", 12, "bold"))
    btn_save.pack(pady=10, fill=tk.X, padx=50)

    root.mainloop()


def open_motor_test_window(joystick_controller):
    """Tkinter tabanlı Motor Test ve Yön Ayar arayüzünü açar."""
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Gelişmiş Motor Test ve Ayar Arayüzü")
    root.geometry("600x450")
    root.attributes('-topmost', True)
    root.focus_force()

    lbl_warn = tk.Label(root, text="DİKKAT: Pervanelerin etrafından uzak durun!\nTest için aracın DISARM durumunda olması önerilir (Mavlink standardı).", 
                        fg="white", bg="red", font=("Arial", 11, "bold"), pady=10)
    lbl_warn.pack(fill=tk.X)

    frame_arm = tk.Frame(root)
    frame_arm.pack(pady=5)
    
    def do_arm():
        joystick_controller.send_button_event("arm")
        btn_arm.config(bg="lime green")
        btn_disarm.config(bg="SystemButtonFace")
        root.after(500, lambda: btn_arm.config(bg="SystemButtonFace"))

    def do_disarm():
        joystick_controller.send_button_event("disarm")
        btn_disarm.config(bg="red")
        btn_arm.config(bg="SystemButtonFace")
        root.after(500, lambda: btn_disarm.config(bg="SystemButtonFace"))

    btn_arm = tk.Button(frame_arm, text="🛡️ ARACI ARM ET", font=("Arial", 11, "bold"), command=do_arm)
    btn_arm.pack(side=tk.LEFT, padx=10)

    btn_disarm = tk.Button(frame_arm, text="🔒 ARACI DISARM ET", font=("Arial", 11, "bold"), command=do_disarm)
    btn_disarm.pack(side=tk.LEFT, padx=10)

    # Değişkenler
    selected_motor = tk.IntVar(value=1)
    throttle_var = tk.IntVar(value=0) # 0 ile 100 arası (Geri dönüş parametre ile yapılacak)
    inverted_vars = {i: tk.BooleanVar(value=False) for i in range(1, 9)}

    def on_throttle_change(val):
        throttle = int(float(val))
        motor = selected_motor.get()
        joystick_controller.send_motor_test(motor, throttle)

    def select_motor(m_id):
        selected_motor.set(m_id)
        # Motor değiştiğinde güvenlik için gücü sıfırla
        throttle_var.set(0)
        scale.set(0)
        joystick_controller.send_motor_test(m_id, 0)
        update_ui_colors()

    def stop_all():
        throttle_var.set(0)
        scale.set(0)
        for i in range(1, 9):
            joystick_controller.send_motor_test(i, 0)

    def update_ui_colors():
        for i, btn in motor_buttons.items():
            if i == selected_motor.get():
                btn.config(bg="lime green")
            else:
                btn.config(bg="SystemButtonFace")

    def save_inversion(m_id):
        # ArduSub'da MOT_X_DIRECTION parametresi: Normal = 1, Ters = -1
        is_inv = inverted_vars[m_id].get()
        param_val = -1.0 if is_inv else 1.0
        param_name = f"MOT_{m_id}_DIRECTION"
        joystick_controller.send_param_set(param_name, param_val)
        # Kaydedildiğini belirtmek için butonu anlık yeşil yap
        save_buttons[m_id].config(bg="lime green")
        root.after(500, lambda m=m_id: save_buttons[m].config(bg="SystemButtonFace"))

    frame_throttle = tk.Frame(root)
    frame_throttle.pack(pady=20)

    tk.Label(frame_throttle, text="Test Gücü (%):", font=("Arial", 12)).pack(side=tk.LEFT)
    # Scale from 0 to 100 (Reverse is done via Parameter save)
    scale = tk.Scale(frame_throttle, from_=0, to_=100, orient=tk.HORIZONTAL, variable=throttle_var, length=300, command=on_throttle_change)
    scale.pack(side=tk.LEFT, padx=10)
    
    btn_stop = tk.Button(frame_throttle, text="DURDUR (0%)", command=stop_all, bg="red", fg="white", font=("Arial", 10, "bold"))
    btn_stop.pack(side=tk.LEFT, padx=10)

    frame_motors = tk.Frame(root)
    frame_motors.pack(pady=10)

    motor_buttons = {}
    save_buttons = {}

    # Başlıklar
    tk.Label(frame_motors, text="Seç", font=("Arial", 10, "bold")).grid(row=0, column=0, padx=5)
    tk.Label(frame_motors, text="Motor Yönü", font=("Arial", 10, "bold")).grid(row=0, column=1, padx=5)
    
    tk.Label(frame_motors, text="Seç", font=("Arial", 10, "bold")).grid(row=0, column=3, padx=5)
    tk.Label(frame_motors, text="Motor Yönü", font=("Arial", 10, "bold")).grid(row=0, column=4, padx=5)

    for i in range(1, 9):
        # İki sütun halinde dizmek için offset (1-4 sol, 5-8 sağ)
        col_offset = 0 if i <= 4 else 3
        row = (i - 1) % 4 + 1
        
        btn = tk.Button(frame_motors, text=f"Motor {i}", font=("Arial", 11, "bold"), width=10, command=lambda m=i: select_motor(m))
        btn.grid(row=row, column=col_offset, padx=5, pady=5)
        motor_buttons[i] = btn
        
        frame_dir = tk.Frame(frame_motors)
        frame_dir.grid(row=row, column=col_offset+1, padx=5, pady=5)
        
        chk = tk.Checkbutton(frame_dir, text="Ters", variable=inverted_vars[i])
        chk.pack(side=tk.LEFT)
        
        btn_save = tk.Button(frame_dir, text="Kaydet", command=lambda m=i: save_inversion(m))
        btn_save.pack(side=tk.LEFT, padx=5)
        save_buttons[i] = btn_save

    update_ui_colors()

    # Pencere kapandığında tüm motorları durdur
    def on_close():
        stop_all()
        root.destroy()
        
    root.protocol("WM_DELETE_WINDOW", on_close)

    btn_close = tk.Button(root, text="Arayüzü Kapat", command=on_close, font=("Arial", 12))
    btn_close.pack(pady=10)

    root.mainloop()

# ================================================================
#  GİRİŞ NOKTASI
# ================================================================


def main():
    """Yer İstasyonu uygulamasını başlatır."""
    parser = argparse.ArgumentParser(description="Teknofest ROV Yer İstasyonu")
    parser.add_argument("--calibrate", action="store_true", help="Joystick kalibrasyon sihirbazını çalıştırır")
    args = parser.parse_args()

    if args.calibrate:
        calibrator = JoystickCalibrator()
        calibrator.interactive_cli_calibration()
        sys.exit(0)

    # Sinyal yakalama
    station = GroundStation()

    def signal_handler(signum, frame):
        logger.info(f"Sinyal alındı: {signum}")
        station._running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    station.run()


if __name__ == "__main__":
    main()
