#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JETSON NANO - ASENKİŞİRK ÇİFT YÖNLÜ UDP KÖPRÜ YAZILIMI
==========================================================

Bu yazılım, Jetson Nano üzerinde çalışarak Ana Araç'ın "Router/Bridge"
görevini yerine getirir. Üç temel işlevi vardır:

1. AŞAĞI YÖNLÜ (Downstream) - Kontrol Yönlendirme:
   PC'den gelen kontrol paketlerini (UDP:6000) alır, içindeki "main"
   verisiyle kendi motorlarını/aktüatörlerini sürer, "mini" verisini
   ayırıp Minik Araç'a (UDP:6001) iletir.

2. YUKARI YÖNLÜ (Upstream) - Telemetri Harmanlama:
   Minik Araç'tan gelen ham telemetri verilerini (UDP:7001) alır,
   kendi sensör verileriyle birleştirip tek bir paket olarak
   PC'ye (UDP:7000) gönderir.

3. SAĞLIK İZLEME (Heartbeat):
   Her iki yöndeki bağlantıyı izler, bağlantı koptuğunda güvenli
   durma (failsafe) mekanizmasını devreye sokar.

Mimari:
   Tamamen threading tabanlı asenkron yapı. Her veri yolu için
   ayrı bir thread çalışır:
     - DownstreamThread : PC → Jetson → Pi (kontrol verileri)
     - UpstreamThread   : Pi → Jetson → PC (telemetri verileri)
     - HeartbeatThread  : Bağlantı sağlığı izleme

Performans:
   - MessagePack ikili format (JSON'dan ~5x küçük, ~10x hızlı)
   - UDP soketi (TCP'nin 3-way handshake gecikmesi yok)
   - Non-blocking soketler + kısa timeout
   - GIL etkisi minimum (I/O-bound işlemler)

Kullanım:
   python3 bridge.py

Gereksinimler:
   pip install msgpack

Yazar: Teknofest ROV Takımı
"""

import socket
import threading
import time
import signal
import sys
import copy
import logging
import subprocess
import shlex
from typing import Optional, Dict, Any

# ================================================================
#  ÜÇÜNCÜ PARTİ BAĞIMLILIK
# ================================================================
try:
    import msgpack
    from pymavlink import mavutil
except ImportError:
    print("[HATA] msgpack veya pymavlink modülü bulunamadı!")
    print("Kurulum: pip install msgpack pymavlink")
    sys.exit(1)

# ================================================================
#  OTOMATİK KEŞİF MODÜLÜ (Statik IP Kullanımı İçin Kapatıldı)
# ================================================================
DISCOVERY_AVAILABLE = False

# ================================================================
#  LOGLAMA YAPILANDIRMASI
# ================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d [%(levelname)-5s] %(threadName)-18s │ %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ROV-Bridge")

# ================================================================
#  AĞ YAPILANDIRMASI
# ================================================================
# Bu IP'ler sadece fallback (yedek) olarak kullanılır.
# Discovery modülü aktifse IP'ler otomatik keşfedilir.

# Fallback IP Adresleri (discovery bulamazsa bunlar kullanılır)
PC_IP           = "192.168.137.1"
JETSON_IP_ETH0  = "192.168.137.146"   # PC'ye bakan arayüz
JETSON_IP_ETH1  = "192.168.2.1"     # Pi'ye bakan arayüz
PI_IP           = "192.168.2.2"

# Port Atamaları
CONTROL_PORT_MAIN       = 6000      # PC → Jetson (kontrol)
CONTROL_PORT_MINI       = 6001      # Jetson → Pi (kontrol iletme)
TELEMETRY_PORT_MINI     = 7001      # Pi → Jetson (telemetri)
TELEMETRY_PORT_COMBINED = 7000      # Jetson → PC (birleşik telemetri)
VIDEO_PORT_JETSON       = 5000      # Jetson → PC (video akışı)

# Soket Ayarları
UDP_BUFFER_SIZE = 65535             # 64 KB alım tamponu
SOCKET_TIMEOUT  = 0.05             # 50ms soket zaman aşımı (non-blocking davranış)

# Heartbeat / Failsafe Ayarları
HEARTBEAT_INTERVAL  = 0.5          # 500ms kontrol aralığı
PC_TIMEOUT          = 2.0          # PC'den 2s veri gelmezse failsafe
MINI_TIMEOUT        = 3.0          # Pi'den 3s veri gelmezse bağlantı kopuk say
TELEMETRY_SEND_RATE = 0.05         # 50ms (20 Hz telemetri gönderim hızı)

# Video Akış Ayarları
VIDEO_WIDTH     = 1280
VIDEO_HEIGHT    = 720
VIDEO_FPS       = 30
VIDEO_BITRATE   = 4000000          # 4 Mbps


# ================================================================
#  PAKET SERİLEŞTİRME YARDIMCILARI
# ================================================================

def pack(data: dict) -> bytes:
    """Dict → MessagePack bytes."""
    try:
        data["ts"] = time.monotonic_ns()
    except AttributeError:
        data["ts"] = int(time.monotonic() * 1e9)
    return msgpack.packb(data, use_bin_type=True)

def unpack(raw: bytes) -> Optional[dict]:
    """MessagePack bytes → dict. Hatalı pakette None döner."""
    try:
        return msgpack.unpackb(raw, raw=False)
    except (msgpack.UnpackException, ValueError) as e:
        logger.warning(f"Paket çözümleme hatası: {e}")
        return None


# ================================================================
#  ANA KÖPRÜ SINIFI
# ================================================================

class ROVBridge:
    """
    Jetson Nano üzerinde çalışan çift yönlü UDP köprü.

    Thread güvenliği:
      - self._lock ile paylaşılan verilere erişim korunur
      - Her thread kendi soketini kullanır
      - Atomik bayraklar (self._running) ile temiz kapatma sağlanır
    """

    def __init__(self):
        """Köprü nesnesini başlat, soketleri ve paylaşılan durumu oluştur."""
        self._running = threading.Event()
        self._running.set()   # Başlangıçta çalışıyor

        self._lock = threading.Lock()

        # ─────────────────────────────────────────────
        #  OTOMATİK KEŞİF (Auto-Discovery)
        # ─────────────────────────────────────────────
        self._discovery = None
        self._dynamic_pc_ip = PC_IP      # Başlangıçta fallback IP
        self._dynamic_pi_ip = PI_IP      # Başlangıçta fallback IP

        if DISCOVERY_AVAILABLE:
            try:
                self._discovery = DeviceDiscovery(role="jetson")
                self._discovery.on_peer_found(self._on_peer_discovered)
                self._discovery.on_peer_lost(self._on_peer_lost)
                logger.info("Otomatik keşif modülü aktif ✓")
            except Exception as e:
                logger.warning(f"Discovery başlatılamadı: {e}. Statik IP kullanılacak.")
                self._discovery = None
        else:
            logger.info("Discovery modülü yok, statik IP'ler kullanılacak.")

        # ─────────────────────────────────────────────
        #  MAVLINK (Orange Cube) BAĞLANTISI
        # ─────────────────────────────────────────────
        self.mav = None
        try:
            logger.info("Orange Cube (Pixhawk) bağlantısı kuruluyor...")
            self.mav = mavutil.mavlink_connection('/dev/ttyACM0', baud=115200)
            self.mav.wait_heartbeat(timeout=3)
            logger.info("✓ Orange Cube bağlantısı başarılı!")
        except Exception as e:
            logger.error(f"Orange Cube'a bağlanılamadı: {e}")

        # ─────────────────────────────────────────────
        #  PAYLAŞILAN DURUM (thread-safe erişim)
        # ─────────────────────────────────────────────

        # PC'den en son alınan kontrol verisi
        self._last_control: Dict[str, Any] = {}

        # Pi'den en son alınan telemetri verisi
        self._last_mini_telemetry: Dict[str, Any] = {}

        # Ana Araç'ın kendi sensör verileri (bu örnekte simüle)
        self._main_telemetry: Dict[str, Any] = {
            "depth": 0.0,
            "heading": 0.0,
            "roll": 0.0,
            "pitch": 0.0,
            "temp_water": 0.0,
            "temp_internal": 0.0,
            "battery_v": 0.0,
            "battery_pct": 0,
            "leak": False,
            "armed": False,
        }

        # Bağlantı durumu zaman damgaları
        self._last_pc_packet_time: float = 0.0
        self._last_mini_packet_time: float = 0.0
        self._pc_connected: bool = False
        self._mini_connected: bool = False

        # İstatistikler
        self._stats = {
            "downstream_count": 0,
            "upstream_count": 0,
            "forwarded_to_mini": 0,
            "dropped_packets": 0,
        }

        # Telemetri sıra numarası
        self._telemetry_seq: int = 0

        # ─────────────────────────────────────────────
        #  UDP SOKETLERİ
        # ─────────────────────────────────────────────

        # Soket 1: PC'den kontrol verisi almak için (CONTROL_PORT_MAIN)
        self._sock_ctrl_recv = self._create_udp_socket(
            bind_ip="0.0.0.0",
            bind_port=CONTROL_PORT_MAIN,
            label="Kontrol Alıcı (PC→Jetson)"
        )

        # Soket 2: Pi'ye kontrol verisi göndermek için
        self._sock_ctrl_send = self._create_udp_socket(
            label="Kontrol Gönderici (Jetson→Pi)"
        )

        # Soket 3: Pi'den telemetri almak için (TELEMETRY_PORT_MINI)
        self._sock_telem_recv = self._create_udp_socket(
            bind_ip="0.0.0.0",
            bind_port=TELEMETRY_PORT_MINI,
            label="Telemetri Alıcı (Pi→Jetson)"
        )

        # Soket 4: PC'ye birleşik telemetri göndermek için
        self._sock_telem_send = self._create_udp_socket(
            label="Telemetri Gönderici (Jetson→PC)"
        )

    def _create_udp_socket(
        self,
        bind_ip: Optional[str] = None,
        bind_port: Optional[int] = None,
        label: str = ""
    ) -> socket.socket:
        """
        Yapılandırılmış bir UDP soketi oluşturur.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        # Adres yeniden kullanımına izin ver (hızlı yeniden başlatma)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        # Alım tamponu boyutunu artır (paket kaybını azalt)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)  # 256 KB
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)

        # Non-blocking timeout
        sock.settimeout(SOCKET_TIMEOUT)

        if bind_ip and bind_port:
            try:
                sock.bind((bind_ip, bind_port))
                logger.info(f"Soket bağlandı: {bind_ip}:{bind_port} [{label}]")
            except OSError as e:
                logger.error(f"Soket bağlama hatası {bind_ip}:{bind_port}: {e}")
                raise

        return sock

    # ────────────────────────────────────────────────
    #  THREAD 1: AŞAĞI YÖNLÜ (PC → Jetson → Pi)
    # ────────────────────────────────────────────────

    def _downstream_worker(self):
        """
        PC'den gelen kontrol paketlerini alır ve işler.
        """
        logger.info("Aşağı yönlü thread başlatıldı (PC → Jetson → Pi)")

        while self._running.is_set():
            try:
                # 1) UDP paketini al (timeout ile non-blocking)
                raw_data, addr = self._sock_ctrl_recv.recvfrom(UDP_BUFFER_SIZE)

            except socket.timeout:
                # Timeout: Veri yok, döngüye devam et
                continue
            except OSError as e:
                if self._running.is_set():
                    logger.error(f"Downstream soket hatası: {e}")
                break

            try:
                # 2) MessagePack çözümleme
                packet = unpack(raw_data)
                if packet is None:
                    self._stats["dropped_packets"] += 1
                    continue

                # Zaman damgasını güncelle (bağlantı izleme için)
                with self._lock:
                    # PC'nin IP adresini gelen paketten dinamik olarak öğren ve kaydet
                    if self._dynamic_pc_ip != addr[0]:
                        logger.info(f"PC IP adresi otomatik güncellendi: {self._dynamic_pc_ip} -> {addr[0]}")
                        self._dynamic_pc_ip = addr[0]
                        
                    self._last_pc_packet_time = time.monotonic()
                    self._last_control = packet
                    self._stats["downstream_count"] += 1

                # 3) Ana Araç komutlarını işle
                main_cmd = packet.get("main", {})
                self._process_main_commands(main_cmd)

                # 4) Minik Araç komutlarını ayır ve ilet
                mini_cmd = packet.get("mini")
                if mini_cmd is not None:
                    # Minik araç için bağımsız paket oluştur
                    mini_packet = {
                        "cmd": mini_cmd,
                        "seq": packet.get("seq", 0),
                    }
                    mini_bytes = pack(mini_packet)

                    # 5) Pi'ye gönder (fire-and-forget, UDP zaten güvenilmez)
                    try:
                        self._sock_ctrl_send.sendto(
                            mini_bytes,
                            (self._dynamic_pi_ip, CONTROL_PORT_MINI)
                        )
                        self._stats["forwarded_to_mini"] += 1
                    except OSError as e:
                        logger.warning(f"Pi'ye kontrol iletme hatası: {e}")

            except Exception as e:
                logger.error(f"Downstream işleme hatası: {e}", exc_info=True)
                self._stats["dropped_packets"] += 1

        logger.info("Aşağı yönlü thread sonlandırıldı.")

    def _process_main_commands(self, cmd: dict):
        """
        Ana Araç'ın kendi motor/aktüatör komutlarını işler.
        Mavlink üzerinden Orange Cube'a MANUAL_CONTROL mesajı gönderir.
        """
        if self.mav is None:
            return

        # 1. Olay (Event) Tabanlı Komutlar (Arm, Disarm, Modlar, vb.)
        if not hasattr(self, "_rc_states"):
            self._rc_states = {
                "lights": 1100,  # RC8: 1100=Kapalı, 1900=Tam Açık
                "camera": 1500,  # RC7: 1500=Merkez
                "relay_1": False,
                "relay_2": False
            }

        # --- Motor Testi ---
        motor_test = cmd.get("motor_test")
        if motor_test:
            logger.info(f"Motor Testi: Motor {motor_test['motor']} -> %{motor_test['throttle']}")
            
            # ArduSub DO_MOTOR_TEST sadece 0-100% destekler (Geri dönüş desteklemez)
            throttle = max(0, min(100, int(motor_test['throttle'])))
            
            self.mav.mav.command_long_send(
                self.mav.target_system, self.mav.target_component,
                mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST, 0,
                motor_test["motor"], 0, throttle, 2, 1, 0, 0
            )
            return

        # --- Parametre Ayarı (Motor Tersleme vb.) ---
        param_set = cmd.get("param_set")
        if param_set:
            param_id = param_set["param_id"].encode('utf-8')
            param_value = float(param_set["param_value"])
            logger.info(f"Parametre Ayarlanıyor: {param_set['param_id']} = {param_value}")
            self.mav.mav.param_set_send(
                self.mav.target_system, self.mav.target_component,
                param_id,
                param_value,
                mavutil.mavlink.MAV_PARAM_TYPE_REAL32
            )
            return

        # --- Arm / Disarm ---
        if cmd.get("arm"):
            logger.info("Araç ARM ediliyor...")
            self.mav.mav.command_long_send(
                self.mav.target_system, self.mav.target_component,
                mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0,
                1, 0, 0, 0, 0, 0, 0
            )
        elif cmd.get("disarm"):
            logger.info("Araç DISARM ediliyor...")
            self.mav.mav.command_long_send(
                self.mav.target_system, self.mav.target_component,
                mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0,
                0, 0, 0, 0, 0, 0, 0
            )

        # --- Uçuş Modları ---
        if cmd.get("mode_manual"):
            logger.info("Mod: MANUAL")
            self.mav.mav.set_mode_send(self.mav.target_system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 19)
        elif cmd.get("mode_stabilize"):
            logger.info("Mod: STABILIZE")
            self.mav.mav.set_mode_send(self.mav.target_system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 0)
        elif cmd.get("mode_depth_hold"):
            logger.info("Mod: DEPTH HOLD")
            self.mav.mav.set_mode_send(self.mav.target_system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 2)
        elif cmd.get("mode_acro"):
            logger.info("Mod: ACRO")
            self.mav.mav.set_mode_send(self.mav.target_system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 1)
        elif cmd.get("mode_auto"):
            logger.info("Mod: AUTO")
            self.mav.mav.set_mode_send(self.mav.target_system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 3)

        # --- Işık ve Kamera (RC Override ile) ---
        rc_changed = False
        if cmd.get("lights_brighter"):
            self._rc_states["lights"] = min(1900, self._rc_states["lights"] + 100)
            rc_changed = True
        elif cmd.get("lights_dimmer"):
            self._rc_states["lights"] = max(1100, self._rc_states["lights"] - 100)
            rc_changed = True

        if cmd.get("camera_tilt_up"):
            self._rc_states["camera"] = min(1900, self._rc_states["camera"] + 100)
            rc_changed = True
        elif cmd.get("camera_tilt_down"):
            self._rc_states["camera"] = max(1100, self._rc_states["camera"] - 100)
            rc_changed = True
        elif cmd.get("camera_center"):
            self._rc_states["camera"] = 1500
            rc_changed = True

        if rc_changed:
            # Işık: RC 8, Kamera: RC 7 varsayılan ArduSub ayarları
            self.mav.mav.rc_channels_override_send(
                self.mav.target_system, self.mav.target_component,
                65535, 65535, 65535, 65535, 65535, 65535,
                self._rc_states["camera"], # RC 7
                self._rc_states["lights"]  # RC 8
            )

        # --- Röleler ---
        if cmd.get("relay_1_toggle"):
            self._rc_states["relay_1"] = not self._rc_states["relay_1"]
            self.mav.mav.command_long_send(self.mav.target_system, self.mav.target_component, mavutil.mavlink.MAV_CMD_DO_SET_RELAY, 0, 0, 1 if self._rc_states["relay_1"] else 0, 0, 0, 0, 0, 0)
        if cmd.get("relay_2_toggle"):
            self._rc_states["relay_2"] = not self._rc_states["relay_2"]
            self.mav.mav.command_long_send(self.mav.target_system, self.mav.target_component, mavutil.mavlink.MAV_CMD_DO_SET_RELAY, 0, 1, 1 if self._rc_states["relay_2"] else 0, 0, 0, 0, 0, 0)

        # --- Tutucu (Gripper) ---
        if cmd.get("gripper_grab"):
            # MAV_CMD_DO_GRIPPER: param1=gripper no (1), param2=action (1=grab, 0=release)
            self.mav.mav.command_long_send(self.mav.target_system, self.mav.target_component, 211, 0, 1, 1, 0, 0, 0, 0, 0)
        elif cmd.get("gripper_release"):
            self.mav.mav.command_long_send(self.mav.target_system, self.mav.target_component, 211, 0, 1, 0, 0, 0, 0, 0, 0)


        # 2. Joystick Eksen Hareketleri (MANUAL_CONTROL)
        # x: pitch (ileri/geri), y: roll (sağ/sol), z: thrust (yukarı/aşağı), r: yaw (dönüş)
        # Değerler -1000 ile 1000 arasında olmalı. Thrust (Z) ArduSub'da 0-1000 veya -1000-1000 arası olabilir.
        x = cmd.get("x", 0)
        y = cmd.get("y", 0)
        z = cmd.get("z", 500)  # ArduSub için 500 genelde nötr derinlik (merkez) noktasıdır (throttle)
        r = cmd.get("r", 0)

        # MAVLink MANUAL_CONTROL buton maskesi kullanmıyoruz çünkü Ground Station'da handle ediyoruz
        buttons = 0

        self.mav.mav.manual_control_send(
            self.mav.target_system,
            x, y, z, r,
            buttons
        )

    # ────────────────────────────────────────────────
    #  THREAD 1.5: MAVLINK TELEMETRİ OKUYUCU
    # ────────────────────────────────────────────────
    def _mavlink_worker(self):
        """Orange Cube'dan MAVLink mesajlarını okur ve telemetriyi günceller."""
        logger.info("Mavlink okuyucu thread başlatıldı.")
        
        while self._running.is_set():
            if self.mav is None:
                time.sleep(1)
                continue

            try:
                msg = self.mav.recv_match(blocking=False)
            except Exception as e:
                # Pymavlink'in eski sürümlerinde (Python 3.6) görülen iç hataları atla
                time.sleep(0.01)
                continue

            if not msg:
                time.sleep(0.01)
                continue

            msg_type = msg.get_type()
            
            with self._lock:
                if msg_type == 'HEARTBEAT':
                    # Yalnızca otopilottan (ArduSub) gelen heartbeati dikkate al.
                    # QGC gibi GCS yazılımları veya companion computer heartbeati durumumuzu bozmasın.
                    if msg.autopilot != mavutil.mavlink.MAV_AUTOPILOT_INVALID:
                        # ArduSub base_mode üzerinde MAV_MODE_FLAG_SAFETY_ARMED flag'i
                        is_armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                        self._main_telemetry["armed"] = is_armed
                
                elif msg_type == 'VFR_HUD':
                    self._main_telemetry["heading"] = float(msg.heading)
                    # alt derinlik (negatif olabilir)
                    self._main_telemetry["depth"] = float(msg.alt)
                
                elif msg_type == 'ATTITUDE':
                    self._main_telemetry["roll"] = float(msg.roll)
                    self._main_telemetry["pitch"] = float(msg.pitch)
                
                elif msg_type == 'SYS_STATUS':
                    self._main_telemetry["battery_v"] = float(msg.voltage_battery) / 1000.0  # mV -> V
                    self._main_telemetry["battery_pct"] = int(msg.battery_remaining)

        logger.info("Mavlink okuyucu thread sonlandırıldı.")

    # ────────────────────────────────────────────────
    #  THREAD 2: YUKARI YÖNLÜ (Pi → Jetson → PC)
    # ────────────────────────────────────────────────

    def _upstream_worker(self):
        """
        Pi'den gelen telemetri verilerini alır, kendi verileriyle
        birleştirip PC'ye gönderir.
        """
        logger.info("Yukarı yönlü thread başlatıldı (Pi → Jetson → PC)")

        last_send_time = 0.0

        while self._running.is_set():
            # ── Pi'den Telemetri Al ──
            try:
                raw_data, addr = self._sock_telem_recv.recvfrom(UDP_BUFFER_SIZE)
                mini_packet = unpack(raw_data)

                if mini_packet is not None:
                    with self._lock:
                        self._last_mini_telemetry = mini_packet.get("telemetry", mini_packet)
                        self._last_mini_packet_time = time.monotonic()

            except socket.timeout:
                pass  # Veri yok, devam et
            except OSError as e:
                if self._running.is_set():
                    logger.error(f"Upstream soket hatası: {e}")
                break

            # ── Birleştirilmiş Telemetri Gönder ──
            now = time.monotonic()
            if (now - last_send_time) >= TELEMETRY_SEND_RATE:
                last_send_time = now

                try:
                    with self._lock:
                        # Ana araç sensörlerini oku
                        self._read_main_sensors()

                        # Birleştirilmiş paket oluştur
                        self._telemetry_seq += 1
                        combined = {
                            "main": copy.copy(self._main_telemetry),
                            "mini": copy.copy(self._last_mini_telemetry),
                            "mini_connected": self._mini_connected,
                            "seq": self._telemetry_seq,
                        }

                    combined_bytes = pack(combined)

                    self._sock_telem_send.sendto(
                        combined_bytes,
                        (self._dynamic_pc_ip, TELEMETRY_PORT_COMBINED)
                    )
                    self._stats["upstream_count"] += 1

                except OSError as e:
                    logger.warning(f"PC'ye telemetri gönderme hatası: {e}")
                except Exception as e:
                    logger.error(f"Upstream işleme hatası: {e}", exc_info=True)

        logger.info("Yukarı yönlü thread sonlandırıldı.")

    def _read_main_sensors(self):
        """
        Ana Araç'ın kendi sensörlerini okur.
        """
        pass  # Şimdilik boş (sensör entegrasyonu eklenecek)

    # ────────────────────────────────────────────────
    #  THREAD 3: SAĞLIK İZLEME (Heartbeat & Failsafe)
    # ────────────────────────────────────────────────

    def _heartbeat_worker(self):
        """
        Bağlantı durumunu izler ve güvenli durma mekanizmasını yönetir.
        """
        logger.info("Heartbeat thread başlatıldı")

        while self._running.is_set():
            now = time.monotonic()

            with self._lock:
                # PC bağlantı kontrolü
                if self._last_pc_packet_time > 0:
                    pc_elapsed = now - self._last_pc_packet_time
                    pc_was_connected = self._pc_connected
                    self._pc_connected = (pc_elapsed < PC_TIMEOUT)

                    if pc_was_connected and not self._pc_connected:
                        logger.warning(
                            f"⚠ PC BAĞLANTISI KOPTU! "
                            f"(Son paket: {pc_elapsed:.1f}s önce) "
                            f"→ FAILSAFE AKTİF"
                        )
                        self._activate_failsafe()

                    elif not pc_was_connected and self._pc_connected:
                        logger.info("✓ PC bağlantısı yeniden kuruldu")

                # Pi bağlantı kontrolü
                if self._last_mini_packet_time > 0:
                    mini_elapsed = now - self._last_mini_packet_time
                    mini_was_connected = self._mini_connected
                    self._mini_connected = (mini_elapsed < MINI_TIMEOUT)

                    if mini_was_connected and not self._mini_connected:
                        logger.warning(
                            f"⚠ MİNİK ARAÇ BAĞLANTISI KOPTU! "
                            f"(Son paket: {mini_elapsed:.1f}s önce)"
                        )

                    elif not mini_was_connected and self._mini_connected:
                        logger.info("✓ Minik araç bağlantısı yeniden kuruldu")

            time.sleep(HEARTBEAT_INTERVAL)

        logger.info("Heartbeat thread sonlandırıldı.")

    def _activate_failsafe(self):
        """
        Güvenli durma mekanizmasını devreye sokar.
        """
        logger.warning("🛑 FAILSAFE: Tüm motorlar durduruluyor!")

        # Ana aracı MAVLink üzerinden disarm et
        if self.mav:
            self.mav.mav.command_long_send(
                self.mav.target_system, self.mav.target_component,
                mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0,
                0, 0, 0, 0, 0, 0, 0
            )
            logger.info("Ana araca DISARM komutu gönderildi (Failsafe)")

        # Minik araca da durdurma komutu gönder
        try:
            failsafe_cmd = {
                "cmd": {
                    "thrust": [0, 0, 0, 0],
                    "gripper": 0,
                    "lights": 0,
                    "arm": 0,
                },
                "seq": -1,  # Failsafe sıra numarası
                "failsafe": True,
            }
            failsafe_bytes = pack(failsafe_cmd)
            self._sock_ctrl_send.sendto(
                failsafe_bytes,
                (self._dynamic_pi_ip, CONTROL_PORT_MINI)
            )
            logger.info("Minik araca failsafe komutu gönderildi")
        except OSError as e:
            logger.error(f"Minik araca failsafe gönderme hatası: {e}")

    # ────────────────────────────────────────────────
    #  THREAD 4: İSTATİSTİK RAPORLAMA (Opsiyonel)
    # ────────────────────────────────────────────────

    def _stats_worker(self):
        """Periyodik olarak istatistikleri loglar (her 10 saniyede bir)."""
        logger.info("İstatistik thread başlatıldı")

        while self._running.is_set():
            time.sleep(10.0)

            if not self._running.is_set():
                break

            with self._lock:
                stats = self._stats.copy()
                pc_conn = self._pc_connected
                mini_conn = self._mini_connected

            pc_icon = "🟢" if pc_conn else "🔴"
            mini_icon = "🟢" if mini_conn else "🔴"

            logger.info(
                f"📊 İstatistik │ "
                f"PC {pc_icon} │ "
                f"Mini {mini_icon} │ "
                f"Aşağı: {stats['downstream_count']} │ "
                f"Yukarı: {stats['upstream_count']} │ "
                f"İletilen: {stats['forwarded_to_mini']} │ "
                f"Düşen: {stats['dropped_packets']}"
            )

        logger.info("İstatistik thread sonlandırıldı.")

    # ────────────────────────────────────────────────
    #  BAŞLATMA VE KAPATMA
    # ────────────────────────────────────────────────

    def _on_peer_discovered(self, role, ip, info):
        """Yeni bir peer keşfedildiğinde IP adresini günceller."""
        if role == "pc":
            old_ip = self._dynamic_pc_ip
            self._dynamic_pc_ip = ip
            if old_ip != ip:
                logger.info(f"PC IP güncellendi: {old_ip} → {ip}")
        elif role == "pi":
            old_ip = self._dynamic_pi_ip
            self._dynamic_pi_ip = ip
            if old_ip != ip:
                logger.info(f"Pi IP güncellendi: {old_ip} → {ip}")

    def _on_peer_lost(self, role, last_ip):
        """Bir peer kaybolduğunda loglar."""
        logger.warning(f"Peer kayboldu: {role} (son IP: {last_ip})")

    # ────────────────────────────────────────────────
    #  THREAD 5: VİDEO AKIŞI (CSI Kamera → PC)
    # ────────────────────────────────────────────────

    def _video_stream_worker(self):
        """
        CSI kamerasından H264 kodlanmış video akışını PC'ye gönderir.

        GStreamer pipeline'ı subprocess olarak çalıştırılır:
          nvarguscamerasrc → nvv4l2h264enc → rtph264pay → udpsink

        PC'nin IP adresi değiştiğinde pipeline otomatik yeniden başlatılır.
        """
        logger.info("Video akış thread'i başlatıldı")
        self._video_process = None
        last_target_ip = None

        while self._running.is_set():
            # Hedef IP'yi al
            target_ip = self._dynamic_pc_ip

            # IP değişmişse veya process çalışmıyorsa pipeline'ı (yeniden) başlat
            if target_ip and (target_ip != last_target_ip or
                              self._video_process is None or
                              self._video_process.poll() is not None):

                # Eski process varsa durdur
                if self._video_process and self._video_process.poll() is None:
                    self._video_process.terminate()
                    try:
                        self._video_process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self._video_process.kill()
                    logger.info("Eski video pipeline durduruldu.")

                pipeline = (
                    f"nvarguscamerasrc sensor-id=0 ! "
                    f"video/x-raw(memory:NVMM), width=(int){VIDEO_WIDTH}, "
                    f"height=(int){VIDEO_HEIGHT}, framerate=(fraction){VIDEO_FPS}/1 ! "
                    f"nvv4l2h264enc insert-sps-pps=true bitrate={VIDEO_BITRATE} ! "
                    f"h264parse ! "
                    f"rtph264pay pt=96 ! "
                    f"udpsink host={target_ip} port={VIDEO_PORT_JETSON} sync=false async=false"
                )

                cmd = shlex.split(f"gst-launch-1.0 {pipeline}")

                try:
                    self._video_process = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    last_target_ip = target_ip
                    logger.info(f"🎥 Video akışı başlatıldı → {target_ip}:{VIDEO_PORT_JETSON}")
                except FileNotFoundError:
                    logger.error("gst-launch-1.0 bulunamadı! GStreamer kurulu mu?")
                    break
                except Exception as e:
                    logger.error(f"Video pipeline başlatma hatası: {e}")

            time.sleep(2.0)  # 2 saniyede bir kontrol et

        # Temizlik
        if self._video_process and self._video_process.poll() is None:
            self._video_process.terminate()
            try:
                self._video_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._video_process.kill()
        logger.info("Video akış thread'i sonlandırıldı.")

    # ────────────────────────────────────────────────
    #  BAŞLATMA VE KAPATMA
    # ────────────────────────────────────────────────

    def start(self):
        """Tüm thread'leri başlatır."""
        logger.info("=" * 60)
        logger.info("  ROV KÖPRÜ YAZILIMI BAŞLATILIYOR")
        logger.info("=" * 60)
        if self._discovery:
            logger.info("  Mod            : OTOMATİK KEŞİF (Auto-Discovery)")
        else:
            logger.info("  Mod            : STATİK IP")
        logger.info(f"  PC Adresi      : {self._dynamic_pc_ip} {'(keşif aktif)' if self._discovery else '(statik)'}")
        logger.info(f"  Pi Adresi      : {self._dynamic_pi_ip} {'(keşif aktif)' if self._discovery else '(statik)'}")
        logger.info(f"  Kontrol Portu  : {CONTROL_PORT_MAIN} (PC→Jetson)")
        logger.info(f"  İletme Portu   : {CONTROL_PORT_MINI} (Jetson→Pi)")
        logger.info(f"  Telemetri (Pi) : {TELEMETRY_PORT_MINI}")
        logger.info(f"  Telemetri (PC) : {TELEMETRY_PORT_COMBINED}")
        logger.info(f"  Video (Jetson) : {VIDEO_PORT_JETSON} (Jetson→PC)")
        logger.info("=" * 60)

        # Discovery'yi başlat
        if self._discovery:
            self._discovery.start()
            logger.info("Otomatik keşif başlatıldı, ağda PC ve Pi aranıyor...")

        # Thread'leri oluştur
        self._threads = []

        thread_configs = [
            ("Downstream", self._downstream_worker),
            ("Upstream", self._upstream_worker),
            ("Heartbeat", self._heartbeat_worker),
            ("Statistics", self._stats_worker),
            ("VideoStream", self._video_stream_worker),
        ]

        if self.mav is not None:
            thread_configs.append(("MavlinkTelem", self._mavlink_worker))

        for name, target in thread_configs:
            t = threading.Thread(
                target=target,
                name=name,
                daemon=True,
            )
            t.start()
            self._threads.append(t)
            logger.info(f"Thread başlatıldı: {name}")

        logger.info("")
        logger.info("🚀 Köprü yazılımı çalışıyor. Durdurmak için Ctrl+C.")
        logger.info("")

    def stop(self):
        """Tüm thread'leri ve soketleri temiz bir şekilde kapatır."""
        logger.info("")
        logger.info("Kapatma sinyali alındı, thread'ler durduruluyor...")

        # Çalışma bayrağını indir
        self._running.clear()

        # Thread'lerin bitmesini bekle (en fazla 2 saniye)
        for t in self._threads:
            t.join(timeout=2.0)
            if t.is_alive():
                logger.warning(f"Thread hâlâ çalışıyor: {t.name}")
            else:
                logger.info(f"Thread sonlandı: {t.name} ✓")

        # Discovery'yi durdur
        if self._discovery:
            self._discovery.stop()

        # Soketleri kapat
        for sock in [
            self._sock_ctrl_recv,
            self._sock_ctrl_send,
            self._sock_telem_recv,
            self._sock_telem_send,
        ]:
            try:
                sock.close()
            except Exception:
                pass

        logger.info("Tüm soketler kapatıldı ✓")
        logger.info("Köprü yazılımı sonlandırıldı.")

    def run_forever(self):
        """Köprüyü başlatır ve Ctrl+C ile durdurulana kadar çalıştırır."""
        self.start()

        try:
            # Ana thread'i uyutarak CPU kullanımını minimize et
            while self._running.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()


# ================================================================
#  ANA GİRİŞ NOKTASI
# ================================================================

def main():
    """Köprü yazılımını başlatır."""

    # Sinyal yakalama (SIGTERM ile temiz kapatma)
    bridge = ROVBridge()

    def signal_handler(signum, frame):
        logger.info(f"Sinyal alındı: {signum}")
        bridge.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Çalıştır
    bridge.run_forever()


if __name__ == "__main__":
    main()
