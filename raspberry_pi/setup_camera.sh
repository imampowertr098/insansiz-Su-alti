#!/usr/bin/env bash
# ================================================================
#  RASPBERRY PI ZERO 2 W - DONANIM HIZLANDIRMALI GÖRÜNTÜ AKIŞ BETİĞİ
# ================================================================
#
#  Bu betik Raspberry Pi Zero 2 W üzerinde CSI kamerayı donanımsal
#  (GPU/VPU) H.264 kodlama ile başlatır ve RTP/UDP üzerinden
#  Jetson Nano'ya gönderir.
#
#  Video akışı Jetson üzerindeki iptables kuralları sayesinde
#  doğrudan PC'ye (192.168.1.10:5001) yönlendirilecektir.
#  Pi bu yönlendirmeden habersizdir; sadece Jetson'a gönderir.
#
#  İki farklı yöntem sunulmuştur:
#    Yöntem A: libcamera-vid + GStreamer (önerilen, en düşük gecikme)
#    Yöntem B: Tam GStreamer pipeline (alternatif)
#
#  Gereksinimler:
#    - Raspberry Pi OS (Bullseye veya sonrası)
#    - libcamera, libcamera-apps
#    - GStreamer 1.0 (gstreamer1.0-tools, gstreamer1.0-plugins-*)
#    - Ethernet bağlantısı (USB-to-Ethernet, PP22/PP23 pinleri)
#
#  Ağ yapılandırması:
#    Pi eth0: 192.168.2.2/24
#    Gateway: 192.168.2.1 (Jetson eth1)
#
#  Kullanım:
#    chmod +x setup_camera.sh
#    sudo ./setup_camera.sh
#
# ================================================================

set -euo pipefail

# ────────────────────────────────────────────────────
#  RENK KODLARI
# ────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

log_info()  { echo -e "${GREEN}[BİLGİ]${NC}  $*"; }
log_warn()  { echo -e "${YELLOW}[UYARI]${NC}  $*"; }
log_error() { echo -e "${RED}[HATA]${NC}   $*"; }
log_step()  { echo -e "\n${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; \
              echo -e "${CYAN}  $*${NC}"; \
              echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; }

# ────────────────────────────────────────────────────
#  YAPILANDIRMA DEĞİŞKENLERİ
# ────────────────────────────────────────────────────

# Ağ ayarları
PI_IFACE="eth0"
PI_IP="192.168.2.2"
PI_CIDR="24"
GATEWAY_IP="192.168.2.1"    # Jetson eth1

# Hedef (Jetson eth1 - iptables ile PC'ye yönlendirilecek)
TARGET_IP="${GATEWAY_IP}"    # Jetson'un eth1 adresi
TARGET_PORT=5001             # Pi video portu

# Video ayarları (Pi Zero 2 için optimize edilmiş)
VIDEO_WIDTH=640
VIDEO_HEIGHT=480
VIDEO_FPS=30
VIDEO_BITRATE=2000000        # 2 Mbps (Pi Zero 2 için uygun)
VIDEO_PROFILE="baseline"    # Baseline profil (düşük gecikme, düşük karmaşıklık)

# Yöntem seçimi: "libcamera" veya "gstreamer"
STREAM_METHOD="libcamera"

# ────────────────────────────────────────────────────
#  ROOT KONTROL
# ────────────────────────────────────────────────────
if [[ $EUID -ne 0 ]]; then
    log_error "Bu betik root yetkisiyle çalıştırılmalıdır!"
    log_error "Kullanım: sudo $0"
    exit 1
fi

# ================================================================
#  ADIM 1: ETHERNET ARAYÜZ YAPILANDIRMASI
# ================================================================
log_step "ADIM 1: Ethernet Arayüzü Yapılandırılıyor"

log_info "eth0 yapılandırılıyor: ${PI_IP}/${PI_CIDR}"

# Mevcut IP'leri temizle ve yeni IP ata
ip addr flush dev "${PI_IFACE}" 2>/dev/null || true
ip addr add "${PI_IP}/${PI_CIDR}" dev "${PI_IFACE}" 2>/dev/null || \
    log_warn "IP zaten atanmış olabilir, devam ediliyor..."
ip link set "${PI_IFACE}" up

# Varsayılan ağ geçidini ayarla (Jetson üzerinden dış ağa erişim için)
ip route add default via "${GATEWAY_IP}" 2>/dev/null || \
    log_warn "Varsayılan rota zaten mevcut."

log_info "eth0 ✓ Aktif"
log_info "Ağ geçidi: ${GATEWAY_IP}"

# Bağlantıyı test et
echo ""
log_info "Jetson bağlantısı test ediliyor..."
if ping -c 2 -W 2 "${GATEWAY_IP}" &>/dev/null; then
    log_info "Jetson'a bağlantı ✓ Başarılı"
else
    log_error "Jetson'a ulaşılamıyor! Ethernet kablosunu kontrol edin."
    log_error "Beklenen: ${GATEWAY_IP} (Jetson eth1)"
    exit 1
fi

# ================================================================
#  ADIM 2: KAMERA KONTROL
# ================================================================
log_step "ADIM 2: CSI Kamera Kontrol Ediliyor"

# libcamera ile kamera varlığını kontrol et
if command -v libcamera-hello &>/dev/null; then
    log_info "libcamera algılandı ✓"

    # Kısa bir test (1 saniye)
    if timeout 3 libcamera-hello -t 1000 --nopreview 2>/dev/null; then
        log_info "CSI kamera algılandı ve çalışıyor ✓"
    else
        log_error "CSI kamera bulunamadı veya çalışmıyor!"
        log_error "Kontrol edin: raspi-config → Interface Options → Camera"
        exit 1
    fi
else
    log_warn "libcamera bulunamadı, GStreamer yöntemi kullanılacak."
    STREAM_METHOD="gstreamer"
fi

# ================================================================
#  ADIM 3: GPU BELLEK AYARI KONTROL
# ================================================================
log_step "ADIM 3: GPU Bellek Ayarı Kontrol Ediliyor"

GPU_MEM=$(vcgencmd get_mem gpu 2>/dev/null | grep -oP '\d+' || echo "0")
log_info "GPU belleği: ${GPU_MEM} MB"

if [[ "${GPU_MEM}" -lt 128 ]]; then
    log_warn "GPU belleği ${GPU_MEM} MB < 128 MB. Donanımsal kodlama için yetersiz olabilir."
    log_warn "Artırmak için: sudo raspi-config → Performance → GPU Memory → 128"
fi

# ================================================================
#  ADIM 4: VIDEO AKIŞI BAŞLATMA
# ================================================================
log_step "ADIM 4: Video Akışı Başlatılıyor (Yöntem: ${STREAM_METHOD})"

log_info "Hedef   : ${TARGET_IP}:${TARGET_PORT}"
log_info "Çözünürlük: ${VIDEO_WIDTH}x${VIDEO_HEIGHT} @ ${VIDEO_FPS}fps"
log_info "Bitrate : $((VIDEO_BITRATE/1000000)) Mbps"
log_info "Profil  : ${VIDEO_PROFILE}"
log_info ""
log_info "Durdurmak için Ctrl+C kullanın."
echo ""

if [[ "${STREAM_METHOD}" == "libcamera" ]]; then
    # ────────────────────────────────────────────────
    #  YÖNTEM A: libcamera-vid → GStreamer (ÖNERİLEN)
    # ────────────────────────────────────────────────
    #
    #  Pipeline açıklaması:
    #
    #  libcamera-vid:
    #    -t 0                 : Süresiz kayıt (sonsuz)
    #    --width/--height     : Çözünürlük
    #    --framerate          : Kare hızı
    #    --codec h264         : Donanımsal H.264 kodlama (VideoCore GPU)
    #    --bitrate            : Hedef bit hızı
    #    --profile baseline   : Baseline profil (en düşük gecikme)
    #    --level 4.0          : H.264 seviyesi
    #    --inline             : SPS/PPS'yi akış içine göm (her IDR'da)
    #    --flush              : Her kare sonrası tamponu boşalt (düşük gecikme)
    #    -n                   : Önizleme penceresi açma (headless)
    #    -o -                 : Çıkışı stdout'a yönlendir (pipe)
    #
    #  GStreamer:
    #    fdsrc                : stdin'den oku (pipe'tan gelen H.264 verisi)
    #    h264parse            : H.264 NAL birimlerini ayrıştır
    #    rtph264pay           : RTP paketleme
    #    udpsink              : UDP üzerinden gönder
    #

    libcamera-vid \
        -t 0 \
        --width "${VIDEO_WIDTH}" \
        --height "${VIDEO_HEIGHT}" \
        --framerate "${VIDEO_FPS}" \
        --codec h264 \
        --bitrate "${VIDEO_BITRATE}" \
        --profile "${VIDEO_PROFILE}" \
        --level 4.0 \
        --inline \
        --flush \
        -n \
        -o - \
    | gst-launch-1.0 -e \
        fdsrc \
        ! "video/x-h264,width=${VIDEO_WIDTH},height=${VIDEO_HEIGHT},framerate=${VIDEO_FPS}/1,stream-format=byte-stream" \
        ! h264parse \
        ! rtph264pay \
            config-interval=1 \
            pt=96 \
            mtu=1400 \
        ! udpsink \
            host="${TARGET_IP}" \
            port="${TARGET_PORT}" \
            sync=false \
            async=false \
    &

    STREAM_PID=$!

elif [[ "${STREAM_METHOD}" == "gstreamer" ]]; then
    # ────────────────────────────────────────────────
    #  YÖNTEM B: TAM GSTREAMER PIPELINE (ALTERNATİF)
    # ────────────────────────────────────────────────
    #
    #  libcamerasrc             : GStreamer libcamera kaynak elemanı
    #  v4l2h264enc              : V4L2 donanımsal H.264 kodlayıcı
    #    extra-controls         : Codec parametreleri
    #      repeat_sequence_header=1 : SPS/PPS'yi tekrarla
    #  udpsink                  : UDP gönderimi
    #

    gst-launch-1.0 -e \
        libcamerasrc \
        ! "video/x-raw,width=${VIDEO_WIDTH},height=${VIDEO_HEIGHT},framerate=${VIDEO_FPS}/1" \
        ! v4l2h264enc \
            extra-controls="controls,repeat_sequence_header=1,video_bitrate=${VIDEO_BITRATE}" \
        ! "video/x-h264,level=(string)4" \
        ! h264parse \
        ! rtph264pay \
            config-interval=1 \
            pt=96 \
            mtu=1400 \
        ! udpsink \
            host="${TARGET_IP}" \
            port="${TARGET_PORT}" \
            sync=false \
            async=false \
    &

    STREAM_PID=$!
fi

log_info "Video akışı PID: ${STREAM_PID}"

# ────────────────────────────────────────────────────
#  TEMİZ KAPATMA
# ────────────────────────────────────────────────────
cleanup() {
    echo ""
    log_warn "Kapatma sinyali alındı, temizleniyor..."

    if kill -0 "${STREAM_PID}" 2>/dev/null; then
        kill -SIGINT "${STREAM_PID}"
        wait "${STREAM_PID}" 2>/dev/null
        log_info "Video akışı durduruldu ✓"
    fi

    log_info "Betik sonlandırıldı."
    exit 0
}

trap cleanup SIGINT SIGTERM

# Ana süreç video akışını beklesin
wait "${STREAM_PID}"
