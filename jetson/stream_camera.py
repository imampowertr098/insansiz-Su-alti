import cv2
import time
import socket
import logging
from threading import Thread

import sys
import os

# Discovery modülünü kullanabilmek için yolları ekleyelim
current_dir = os.path.dirname(os.path.abspath(__file__))
if os.path.exists(os.path.join(current_dir, '..', 'common')):
    sys.path.insert(0, os.path.join(current_dir, '..', 'common'))
elif os.path.exists(os.path.join(current_dir, 'common')):
    sys.path.insert(0, os.path.join(current_dir, 'common'))
else:
    sys.path.insert(0, current_dir)

try:
    from discovery import DeviceDiscovery
except ImportError:
    print("[HATA] discovery modülü (DeviceDiscovery) bulunamadı!")
    sys.exit(1)

# Loglama ayarları
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)-7s] %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("VideoStream")

class JetsonVideoStream:
    def __init__(self, port=5000):
        self.port = port
        self.pc_ip = None
        self.discovery = DeviceDiscovery(role="jetson")
        self.running = False
        
    def _find_pc(self):
        """Yer istasyonunun (PC) IP adresini otomatik olarak keşfeder."""
        logger.info("Ağda Yer İstasyonu (PC) aranıyor...")
        self.discovery.start()
        
        # wait_for_peer ile PC bulunana kadar bekle (60 saniye timeout)
        pc_ip = self.discovery.wait_for_peer("pc", timeout=60.0)
        if pc_ip:
            self.pc_ip = pc_ip
            logger.info(f"✓ Yer İstasyonu Bulundu: {self.pc_ip}")
        else:
            logger.error("PC bulunamadı! 60 saniye beklendi.")
            self.discovery.stop()
            raise RuntimeError("Yer istasyonu (PC) ağda bulunamadı.")

    def _get_pipeline(self):
        """Jetson CSI kamerası için H264 UDP akış (streaming) pipeline'ı."""
        return (
            f"nvarguscamerasrc sensor-id=0 ! "
            f"video/x-raw(memory:NVMM), width=(int)1280, height=(int)720, framerate=(fraction)30/1 ! "
            f"nvv4l2h264enc insert-sps-pps=true bitrate=4000000 ! "
            f"h264parse ! "
            f"rtph264pay pt=96 ! "
            f"udpsink host={self.pc_ip} port={self.port} sync=false async=false"
        )

    def start(self):
        # 1. Önce PC'yi bul
        self._find_pc()
        
        # 2. Pipeline'ı oluştur
        pipeline = self._get_pipeline()
        logger.info(f"GStreamer Pipeline: {pipeline}")
        logger.info("Video akışı başlatılıyor...")
        
        self.running = True
        
        # 3. GStreamer ile yayını başlat
        try:
            import subprocess
            
            logger.info("🎥 Yayın başladı! PC tarafında görüntüyü görebilirsiniz.")
            logger.info("Durdurmak için Ctrl+C tuşuna basın.")
            
            # shlex.split ile shell-safe ayrıştırma yapıyoruz
            # shell=True kullanmıyoruz çünkü parantezler shell tarafından yanlış yorumlanır
            import shlex
            cmd = shlex.split(f"gst-launch-1.0 -v {pipeline}")
            self.process = subprocess.Popen(cmd)
            self.process.wait()
            
        except KeyboardInterrupt:
            logger.info("Kullanıcı tarafından durduruldu.")
        except Exception as e:
            logger.error(f"Video akışı hatası: {e}")
        finally:
            self.stop()

    def stop(self):
        self.running = False
        if hasattr(self, 'process') and self.process:
            self.process.terminate()
        logger.info("Video akışı sonlandırıldı.")

if __name__ == "__main__":
    streamer = JetsonVideoStream(port=5000)
    streamer.start()
