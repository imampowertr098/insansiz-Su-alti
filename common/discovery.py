#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
UDP BROADCAST OTOMATİK KEŞİF MODÜLÜ (Auto-Discovery)
======================================================

Bu modül, sistemdeki tüm cihazların (PC, Jetson, Pi) birbirini
statik IP adresi tanımlamadan, otomatik olarak bulmasını sağlar.

Çalışma prensibi:
  1. Her cihaz belirli aralıklarla (varsayılan 1 saniye) UDP broadcast
     paketi gönderir: "Ben buradayım, rolüm X, IP'im Y"
  2. Diğer cihazlar bu broadcast'leri dinleyerek bir "peer tablosu" oluşturur.
  3. Peer tablosundan hedef cihazın güncel IP adresi sorgulanabilir.

Avantajları:
  - Statik IP gerektirmez (DHCP, hotspot, herhangi bir ağ çalışır)
  - Cihaz IP'si değişirse otomatik güncellenir
  - Ağ topolojisinden bağımsızdır
  - Ek yazılım kurulumu gerektirmez (sadece standart UDP soketi)

Broadcast Paket Formatı (MessagePack):
  {
      "role": "jetson" | "pc" | "pi",
      "hostname": "jetson-nano",
      "ports": {
          "video": 5000,
          "control": 6000,
          "telemetry": 7000
      },
      "version": "1.0"
  }

Kullanım:
  from discovery import DeviceDiscovery

  discovery = DeviceDiscovery(role="jetson")
  discovery.start()

  # Diğer cihazların IP'lerini al
  pc_ip = discovery.get_peer_ip("pc")           # → "192.168.137.1" veya None
  pi_ip = discovery.get_peer_ip("pi")           # → "192.168.2.2" veya None

  # Tüm bulunan cihazları listele
  peers = discovery.get_all_peers()
  # → {"pc": {"ip": "192.168.137.1", ...}, "pi": {"ip": "192.168.2.2", ...}}

Yazar: Teknofest ROV Takımı
"""

import socket
import threading
import time
import logging
from typing import Optional, Dict, Any

try:
    import msgpack
except ImportError:
    raise ImportError("msgpack modülü bulunamadı. Lütfen kurun: pip install msgpack")

logger = logging.getLogger("Discovery")

# ================================================================
#  SABİTLER
# ================================================================

# Keşif broadcast portu (tüm cihazlar bu portu dinler ve bu porta gönderir)
DISCOVERY_PORT = 9999

# Broadcast adresi (aynı alt ağdaki tüm cihazlara ulaşır)
BROADCAST_ADDR = "255.255.255.255"

# Duyuru aralığı (saniye)
ANNOUNCE_INTERVAL = 1.0

# Peer zaman aşımı: Bu süre içinde duyuru gelmezse peer "çevrimdışı" sayılır
PEER_TIMEOUT = 5.0

# Soket tampon boyutu
BUFFER_SIZE = 4096

# ================================================================
#  ROL TANIMLARI VE VARSAYILAN PORTLAR
# ================================================================

ROLE_PORTS = {
    "pc": {
        "video_jetson": 5000,
        "video_pi": 5001,
        "control_send": 6000,
        "telemetry_recv": 7000,
    },
    "jetson": {
        "video_send": 5000,
        "control_recv": 6000,
        "control_fwd": 6001,
        "telemetry_recv_mini": 7001,
        "telemetry_send": 7000,
    },
    "pi": {
        "video_send": 5001,
        "control_recv": 6001,
        "telemetry_send": 7001,
    },
}


# ================================================================
#  YARDIMCI: YEREL IP ADRESİ TESPİTİ
# ================================================================

def get_local_ip() -> str:
    """
    Bu cihazın ağdaki gerçek IP adresini tespit eder.

    Yöntem: Geçici bir UDP soketi açıp uzak bir adrese (8.8.8.8)
    "bağlanma" isteği gönderir. Aslında veri gitmez, sadece
    işletim sisteminin hangi arayüzü seçtiğini öğrenmek için kullanılır.

    Eğer ağ bağlantısı yoksa "127.0.0.1" döner.
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.1)
        # Gerçekte bağlanmaz, sadece OS'un seçeceği kaynak IP'yi öğreniriz
        sock.connect(("8.8.8.8", 80))
        local_ip = sock.getsockname()[0]
        sock.close()
        return local_ip
    except (OSError, socket.error):
        return "127.0.0.1"


# ================================================================
#  ANA SINIF: DeviceDiscovery
# ================================================================

class DeviceDiscovery:
    """
    UDP broadcast tabanlı otomatik cihaz keşif sistemi.

    Her cihaz ağda kendini duyurur ve diğer cihazları otomatik bulur.
    Thread-safe tasarım: Tüm paylaşılan verilere kilit ile erişilir.
    """

    def __init__(self, role: str, custom_ports: Optional[Dict] = None):
        """
        Args:
            role:         Bu cihazın rolü ("pc", "jetson" veya "pi")
            custom_ports: Varsayılan portları değiştirmek için sözlük (opsiyonel)
        """
        if role not in ROLE_PORTS:
            raise ValueError(f"Geçersiz rol: '{role}'. Geçerli roller: {list(ROLE_PORTS.keys())}")

        self.role = role
        self.hostname = socket.gethostname()
        self.local_ip = get_local_ip()
        self.ports = ROLE_PORTS[role].copy()

        if custom_ports:
            self.ports.update(custom_ports)

        # ─── Peer Tablosu (thread-safe) ───
        self._peers: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

        # ─── Kontrol Bayrakları ───
        self._running = threading.Event()
        self._running.set()

        # ─── Callback (opsiyonel) ───
        self._on_peer_found = None
        self._on_peer_lost = None

        logger.info(f"Discovery başlatıldı: rol={self.role}, IP={self.local_ip}, hostname={self.hostname}")

    def on_peer_found(self, callback):
        """Yeni bir peer bulunduğunda çağrılacak fonksiyonu ayarlar.
        Callback imzası: callback(role: str, ip: str, info: dict)"""
        self._on_peer_found = callback

    def on_peer_lost(self, callback):
        """Bir peer kaybolduğunda çağrılacak fonksiyonu ayarlar.
        Callback imzası: callback(role: str, last_ip: str)"""
        self._on_peer_lost = callback

    # ────────────────────────────────────────────────
    #  BAŞLATMA / DURDURMA
    # ────────────────────────────────────────────────

    def start(self):
        """Duyuru ve dinleme thread'lerini başlatır."""
        # Duyuru thread'i: Periyodik olarak "ben buradayım" yayınlar
        self._announce_thread = threading.Thread(
            target=self._announce_loop,
            name=f"Discovery-Announce-{self.role}",
            daemon=True,
        )
        self._announce_thread.start()

        # Dinleme thread'i: Diğer cihazların duyurularını dinler
        self._listen_thread = threading.Thread(
            target=self._listen_loop,
            name=f"Discovery-Listen-{self.role}",
            daemon=True,
        )
        self._listen_thread.start()

        # Temizlik thread'i: Zaman aşımına uğrayan peer'ları kaldırır
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop,
            name=f"Discovery-Cleanup-{self.role}",
            daemon=True,
        )
        self._cleanup_thread.start()

        logger.info("Discovery thread'leri başlatıldı ✓")

    def stop(self):
        """Tüm thread'leri durdurur."""
        self._running.clear()
        for t in [self._announce_thread, self._listen_thread, self._cleanup_thread]:
            if hasattr(self, t.name.split('-')[1].lower() + '_thread'):
                t.join(timeout=2.0)
        logger.info("Discovery durduruldu.")

    # ────────────────────────────────────────────────
    #  DUYURU (ANNOUNCE) - "Ben buradayım"
    # ────────────────────────────────────────────────

    def _announce_loop(self):
        """
        Periyodik olarak broadcast paketi gönderir.

        Paket tüm ağdaki cihazlara ulaşır (255.255.255.255).
        Her pakette bu cihazın rolü, IP'si ve port bilgileri bulunur.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(1.0)

        while self._running.is_set():
            try:
                # IP adresini her döngüde güncelle (DHCP değişikliğine karşı)
                self.local_ip = get_local_ip()

                packet = {
                    "role": self.role,
                    "hostname": self.hostname,
                    "ports": self.ports,
                    "version": "1.0",
                }
                raw = msgpack.packb(packet, use_bin_type=True)

                sock.sendto(raw, (BROADCAST_ADDR, DISCOVERY_PORT))

            except OSError as e:
                logger.debug(f"Broadcast gönderim hatası: {e}")
            except Exception as e:
                logger.warning(f"Announce hatası: {e}")

            time.sleep(ANNOUNCE_INTERVAL)

        sock.close()

    # ────────────────────────────────────────────────
    #  DİNLEME (LISTEN) - Diğer cihazları bul
    # ────────────────────────────────────────────────

    def _listen_loop(self):
        """
        Broadcast paketlerini dinler ve peer tablosunu günceller.

        Gelen paketin kaynak IP adresi (addr[0]) otomatik olarak
        o cihazın gerçek IP'sidir — bu sayede IP hardcode gerekmez.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        # Bazı platformlarda SO_REUSEPORT gerekebilir
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass  # Windows'ta SO_REUSEPORT yok, sorun değil

        sock.bind(("0.0.0.0", DISCOVERY_PORT))
        sock.settimeout(1.0)

        logger.info(f"Discovery dinleniyor: 0.0.0.0:{DISCOVERY_PORT}")

        while self._running.is_set():
            try:
                raw, addr = sock.recvfrom(BUFFER_SIZE)
                sender_ip = addr[0]

                # Kendi paketimizi yoksay
                if sender_ip == self.local_ip:
                    continue

                packet = msgpack.unpackb(raw, raw=False)
                peer_role = packet.get("role", "unknown")

                # Kendi rolümüzle aynı rolü yoksay (aynı cihaz türünden birden fazla varsa)
                if peer_role == self.role:
                    continue

                # Peer tablosunu güncelle
                with self._lock:
                    is_new = peer_role not in self._peers
                    ip_changed = (not is_new and self._peers[peer_role].get("ip") != sender_ip)

                    self._peers[peer_role] = {
                        "ip": sender_ip,
                        "hostname": packet.get("hostname", "unknown"),
                        "ports": packet.get("ports", {}),
                        "version": packet.get("version", "?"),
                        "last_seen": time.monotonic(),
                    }

                # Yeni peer bulundu callback'i
                if is_new or ip_changed:
                    status = "YENİ" if is_new else "IP DEĞİŞTİ"
                    logger.info(
                        f"✓ Peer bulundu [{status}]: "
                        f"rol={peer_role}, IP={sender_ip}, "
                        f"hostname={packet.get('hostname', '?')}"
                    )
                    if self._on_peer_found:
                        try:
                            self._on_peer_found(peer_role, sender_ip, self._peers[peer_role])
                        except Exception as e:
                            logger.error(f"on_peer_found callback hatası: {e}")

            except socket.timeout:
                continue
            except (msgpack.UnpackException, ValueError):
                pass  # Geçersiz paket, yoksay
            except OSError as e:
                if self._running.is_set():
                    logger.error(f"Listen soket hatası: {e}")
                break

        sock.close()

    # ────────────────────────────────────────────────
    #  TEMİZLİK - Zaman aşımına uğrayan peer'ları kaldır
    # ────────────────────────────────────────────────

    def _cleanup_loop(self):
        """Belirli süre duyuru göndermeyen peer'ları çevrimdışı olarak işaretler."""
        while self._running.is_set():
            now = time.monotonic()
            lost_peers = []

            with self._lock:
                for role, info in list(self._peers.items()):
                    elapsed = now - info.get("last_seen", 0)
                    if elapsed > PEER_TIMEOUT:
                        lost_peers.append((role, info.get("ip", "?")))
                        del self._peers[role]

            for role, ip in lost_peers:
                logger.warning(f"⚠ Peer kayboldu: rol={role}, son IP={ip}")
                if self._on_peer_lost:
                    try:
                        self._on_peer_lost(role, ip)
                    except Exception as e:
                        logger.error(f"on_peer_lost callback hatası: {e}")

            time.sleep(2.0)

    # ────────────────────────────────────────────────
    #  SORGULAMA API'SI
    # ────────────────────────────────────────────────

    def get_peer_ip(self, role: str, timeout: float = 0) -> Optional[str]:
        """
        Belirtilen roldeki cihazın IP adresini döndürür.

        Args:
            role:    Aranan cihaz rolü ("pc", "jetson" veya "pi")
            timeout: Eğer henüz bulunamadıysa kaç saniye beklensin (0=bekleme)

        Returns:
            IP adresi string'i veya None (bulunamadıysa)
        """
        # Hemen kontrol et
        with self._lock:
            peer = self._peers.get(role)
            if peer:
                return peer["ip"]

        if timeout <= 0:
            return None

        # Belirtilen süre kadar bekle
        start = time.monotonic()
        while (time.monotonic() - start) < timeout:
            time.sleep(0.2)
            with self._lock:
                peer = self._peers.get(role)
                if peer:
                    return peer["ip"]

        return None

    def get_peer_info(self, role: str) -> Optional[Dict]:
        """Belirtilen roldeki cihazın tüm bilgilerini döndürür."""
        with self._lock:
            peer = self._peers.get(role)
            return peer.copy() if peer else None

    def get_all_peers(self) -> Dict[str, Dict]:
        """Tüm bulunan peer'ları döndürür."""
        with self._lock:
            return {role: info.copy() for role, info in self._peers.items()}

    def is_peer_online(self, role: str) -> bool:
        """Belirtilen peer çevrimiçi mi?"""
        with self._lock:
            return role in self._peers

    def wait_for_peer(self, role: str, timeout: float = 30.0) -> Optional[str]:
        """
        Belirtilen peer bulunana kadar bekler.

        Args:
            role:    Beklenen cihaz rolü
            timeout: Maksimum bekleme süresi (saniye)

        Returns:
            IP adresi veya None (zaman aşımı)
        """
        logger.info(f"'{role}' bekleniyor (maks {timeout:.0f}s)...")
        ip = self.get_peer_ip(role, timeout=timeout)
        if ip:
            logger.info(f"✓ '{role}' bulundu: {ip}")
        else:
            logger.warning(f"⚠ '{role}' bulunamadı ({timeout:.0f}s zaman aşımı)")
        return ip


# ================================================================
#  MODÜL TESTİ
# ================================================================

if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s.%(msecs)03d [%(levelname)-5s] %(name)-12s │ %(message)s",
        datefmt="%H:%M:%S",
    )

    # Kullanım: python3 discovery.py <rol>
    # Örnek:    python3 discovery.py jetson
    #           python3 discovery.py pc
    #           python3 discovery.py pi
    role = sys.argv[1] if len(sys.argv) > 1 else "pc"

    print(f"=== Otomatik Keşif Testi (Rol: {role}) ===\n")

    discovery = DeviceDiscovery(role=role)

    # Callback tanımla
    def on_found(r, ip, info):
        print(f"\n  ★ YENİ CİHAZ: {r} @ {ip} (hostname: {info.get('hostname', '?')})\n")

    def on_lost(r, ip):
        print(f"\n  ✕ CİHAZ KAYBOLDU: {r} (son IP: {ip})\n")

    discovery.on_peer_found(on_found)
    discovery.on_peer_lost(on_lost)
    discovery.start()

    print("Ağda cihaz aranıyor... Çıkmak için Ctrl+C\n")

    try:
        while True:
            peers = discovery.get_all_peers()
            if peers:
                print(f"  Bulunan cihazlar: ", end="")
                for r, info in peers.items():
                    print(f"{r}={info['ip']}  ", end="")
                print("", flush=True)
            else:
                print("  Henüz cihaz bulunamadı...", flush=True)
            time.sleep(3.0)
    except KeyboardInterrupt:
        print("\n\nDurduruldu.")
        discovery.stop()
