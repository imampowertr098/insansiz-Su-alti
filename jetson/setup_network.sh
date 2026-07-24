#!/usr/bin/env bash
# ================================================================
#  JETSON NANO - AĞ YAPILANDIRMA & GÖRÜNTÜ AKIŞ BETİĞİ
# ================================================================
#
#  Bu betik Jetson Nano üzerinde aşağıdaki işlemleri gerçekleştirir:
#
#  1. Ethernet arayüzlerine statik IP atar
#     - eth0 (192.168.1.100/24) : PC'ye bakar
#     - eth1 (192.168.2.1/24)   : Minik Araç'a (Pi) bakar
#
#  2. Çekirdek seviyesinde IP yönlendirmeyi (IP Forwarding) etkinleştirir
#
#  3. iptables kurallarıyla Minik Araç'ın H.264 video akışını
#     doğrudan PC'ye yönlendirir (sıfır yazılım gecikmesi - kernel space)
#
#  4. Jetson'un kendi CSI kamerasını GStreamer ile H.264 olarak
#     PC'ye RTP/UDP üzerinden yayınlar
#
#  Kullanım:
#     chmod +x setup_network.sh
#     sudo ./setup_network.sh
#
#  NOT: Bu betik root yetkisi gerektirir (sudo).
# ================================================================

set -euo pipefail   # Hata durumunda dur, tanımsız değişkenlerde dur, pipe hatalarını yakala

# ────────────────────────────────────────────────────
#  RENK KODLARI (terminal çıktısı için)
# ────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'  # No Color

log_info()  { echo -e "${GREEN}[BİLGİ]${NC}  $*"; }
log_warn()  { echo -e "${YELLOW}[UYARI]${NC}  $*"; }
log_error() { echo -e "${RED}[HATA]${NC}   $*"; }
log_step()  { echo -e "\n${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; \
              echo -e "${CYAN}  $*${NC}"; \
              echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; }

# ────────────────────────────────────────────────────
#  YAPILANDIRMA DEĞİŞKENLERİ
# ────────────────────────────────────────────────────
# Alt Ağ 1: PC <-> Jetson
ETH0_IFACE="eth0"
ETH0_IP="192.168.137.146"
ETH0_NETMASK="255.255.255.0"
ETH0_CIDR="24"

# Alt Ağ 2: Jetson <-> Pi
ETH1_IFACE="eth1"
ETH1_IP="192.168.2.1"
ETH1_NETMASK="255.255.255.0"
ETH1_CIDR="24"

# Hedef IP adresleri
PC_IP="192.168.137.1"
PI_IP="192.168.2.2"

# Video port atamaları
VIDEO_PORT_JETSON=5000   # Jetson kamera → PC
VIDEO_PORT_PI=5001       # Pi kamera → PC (iptables ile yönlendirilir)

# Video ayarları
VIDEO_WIDTH=1280
VIDEO_HEIGHT=720
VIDEO_FPS=30
VIDEO_BITRATE=4000000    # 4 Mbps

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
log_step "ADIM 1: Ethernet Arayüzleri Yapılandırılıyor"

# --- eth0: PC'ye bakan arayüz ---
log_info "eth0 yapılandırılıyor: ${ETH0_IP}/${ETH0_CIDR}"
ip addr flush dev "${ETH0_IFACE}" 2>/dev/null || true
ip addr add "${ETH0_IP}/${ETH0_CIDR}" dev "${ETH0_IFACE}" 2>/dev/null || \
    log_warn "eth0 IP zaten atanmış olabilir, devam ediliyor..."
ip link set "${ETH0_IFACE}" up
log_info "eth0 ✓ Aktif"

# --- eth1: Minik Araç'a (Pi) bakan arayüz ---
log_info "eth1 yapılandırılıyor: ${ETH1_IP}/${ETH1_CIDR}"
ip addr flush dev "${ETH1_IFACE}" 2>/dev/null || true
ip addr add "${ETH1_IP}/${ETH1_CIDR}" dev "${ETH1_IFACE}" 2>/dev/null || \
    log_warn "eth1 IP zaten atanmış olabilir, devam ediliyor..."
ip link set "${ETH1_IFACE}" up
log_info "eth1 ✓ Aktif"

# Arayüz durumunu göster
echo ""
ip -4 addr show dev "${ETH0_IFACE}" | head -3
ip -4 addr show dev "${ETH1_IFACE}" | head -3

# ================================================================
#  ADIM 2: IP YÖNLENDİRME (IP FORWARDING) ETKİNLEŞTİRME
# ================================================================
log_step "ADIM 2: Çekirdek Seviyesinde IP Yönlendirme Etkinleştiriliyor"

# Geçici olarak etkinleştir (anında devreye girer)
sysctl -w net.ipv4.ip_forward=1
log_info "net.ipv4.ip_forward = 1 (anlık)"

# Kalıcı olarak etkinleştir (yeniden başlatma sonrası da geçerli)
SYSCTL_CONF="/etc/sysctl.d/99-rov-forwarding.conf"
echo "# ROV Sistemi - IP Yönlendirme" > "${SYSCTL_CONF}"
echo "net.ipv4.ip_forward = 1" >> "${SYSCTL_CONF}"
log_info "Kalıcı ayar yazıldı: ${SYSCTL_CONF}"

# ================================================================
#  ADIM 3: IPTABLES KURALLARI (VİDEO YÖNLENDIRME)
# ================================================================
log_step "ADIM 3: iptables Kuralları Oluşturuluyor"

# ────────────────────────────────────────────────────
#  ÖNCEKİ KURALLARI TEMİZLE
# ────────────────────────────────────────────────────
log_info "Mevcut iptables kuralları temizleniyor..."
iptables -F                    # Filter tablosu kurallarını sil
iptables -t nat -F             # NAT tablosu kurallarını sil
iptables -t mangle -F          # Mangle tablosu kurallarını sil
iptables -X                    # Özel zincirleri sil
iptables -t nat -X
log_info "Tablolar temizlendi ✓"

# ────────────────────────────────────────────────────
#  VARSAYILAN POLİTİKALAR
# ────────────────────────────────────────────────────
# Varsayılan olarak her şeye izin ver (ROV ortamı kapalı ağ)
iptables -P INPUT ACCEPT
iptables -P FORWARD ACCEPT
iptables -P OUTPUT ACCEPT

# ────────────────────────────────────────────────────
#  MİNİK ARAÇ VIDEO YÖNLENDIRME (KERNEL SEVİYESİ)
# ────────────────────────────────────────────────────
#
#  Akış şeması:
#  Pi (192.168.2.2) ---[UDP:5001]---> Jetson eth1 (192.168.2.1)
#       |
#       | PREROUTING: Hedef IP'yi PC'nin IP'sine çevir (DNAT)
#       |             192.168.2.1:5001 → 192.168.1.10:5001
#       |
#       | FORWARD: eth1 → eth0 yönlendirmesine izin ver
#       |
#       | POSTROUTING: Kaynak IP'yi Jetson'un PC-tarafı IP'sine çevir (MASQUERADE)
#       |              Böylece PC, paketi Jetson'dan geliyormuş gibi görür
#       v
#  PC (192.168.1.10:5001)  ← Sıfır yazılım gecikmesiyle video alır
#
#  NOT: Bu yönlendirme tamamen çekirdek alanında (kernel space) gerçekleşir.
#       Hiçbir kullanıcı alanı (user space) yazılımı bu akışa müdahale etmez.
#       Bu sayede gecikme minimuma indirilir.
# ────────────────────────────────────────────────────

log_info "Pi video akışı yönlendirme kuralları ekleniyor..."

# 1) DNAT: eth1'den gelen UDP:5001 paketlerinin hedefini PC'ye çevir
iptables -t nat -A PREROUTING \
    -i "${ETH1_IFACE}" \
    -p udp \
    --dport "${VIDEO_PORT_PI}" \
    -j DNAT \
    --to-destination "${PC_IP}:${VIDEO_PORT_PI}"
log_info "  PREROUTING DNAT kuralı eklendi ✓"

# 2) FORWARD: eth1 → eth0 yönünde UDP:5001 trafiğine izin ver
iptables -A FORWARD \
    -i "${ETH1_IFACE}" \
    -o "${ETH0_IFACE}" \
    -p udp \
    --dport "${VIDEO_PORT_PI}" \
    -m state --state NEW,ESTABLISHED,RELATED \
    -j ACCEPT
log_info "  FORWARD kuralı eklendi ✓"

# 3) MASQUERADE: eth0 üzerinden çıkan paketlerin kaynak IP'sini değiştir
#    Bu sayede PC, yanıtlarını Jetson'a gönderebilir (gerektiğinde)
iptables -t nat -A POSTROUTING \
    -o "${ETH0_IFACE}" \
    -p udp \
    --dport "${VIDEO_PORT_PI}" \
    -j MASQUERADE
log_info "  POSTROUTING MASQUERADE kuralı eklendi ✓"

# 4) Ek: İlişkili/kurulmuş bağlantılara geri dönüş trafiğine izin ver
iptables -A FORWARD \
    -m state --state ESTABLISHED,RELATED \
    -j ACCEPT
log_info "  ESTABLISHED/RELATED geri dönüş kuralı eklendi ✓"

# ────────────────────────────────────────────────────
#  iptables KURALLARINI KALICI YAP
# ────────────────────────────────────────────────────
log_info "iptables kuralları kalıcı hale getiriliyor..."

# iptables-persistent kurulu ise otomatik kaydet
if command -v netfilter-persistent &>/dev/null; then
    netfilter-persistent save
    log_info "netfilter-persistent ile kaydedildi ✓"
else
    # Manuel kaydet
    mkdir -p /etc/iptables
    iptables-save > /etc/iptables/rules.v4 2>/dev/null || \
        log_warn "iptables-save başarısız. 'sudo apt install iptables-persistent' önerilir."
fi

# ────────────────────────────────────────────────────
#  MEVCUT KURALLARI GÖSTER
# ────────────────────────────────────────────────────
echo ""
log_info "Aktif NAT kuralları:"
iptables -t nat -L -n -v --line-numbers
echo ""
log_info "Aktif FORWARD kuralları:"
iptables -L FORWARD -n -v --line-numbers

# ================================================================
#  ADIM 4: STATİK ROTA (Opsiyonel ama önerilen)
# ================================================================
log_step "ADIM 4: Statik Rotalar Kontrol Ediliyor"

# Pi alt ağına giden trafik eth1 üzerinden gitmeli
ip route add 192.168.2.0/24 dev "${ETH1_IFACE}" 2>/dev/null || \
    log_warn "Pi alt ağı rotası zaten mevcut, atlanıyor."
log_info "Rota tablosu:"
ip route show

# ================================================================
#  ADIM 5: GSTREAMER CSI KAMERA YAYIN (Jetson Donanımsal H.264)
# ================================================================
log_step "ADIM 5: GStreamer CSI Kamera Yayını Başlatılıyor"

#
#  GStreamer Pipeline Açıklaması (Jetson Nano, NVIDIA donanım kodlayıcı):
#
#  nvarguscamerasrc          : Jetson'un CSI kamera sürücüsü (ISP üzerinden)
#    sensor-id=0             : İlk CSI kamera (tek kamera varsa 0)
#
#  video/x-raw(memory:NVMM) : NVIDIA özel bellek alanı (GPU ↔ VPU sıfır kopyalama)
#    width/height/framerate  : Çözünürlük ve kare hızı
#
#  nvv4l2h264enc             : NVIDIA V4L2 donanımsal H.264 kodlayıcı
#    bitrate                 : Hedef bit hızı (4 Mbps)
#    preset-level=1          : UltraFastEncode (en düşük gecikme)
#    control-rate=1          : CBR (Constant Bit Rate) - sabit bit hızı
#    insert-sps-pps=true     : Her IDR karesine SPS/PPS ekle (decoder dostu)
#    iframeinterval=30       : Her 30 karede bir IDR karesi (1 saniye @ 30fps)
#
#  h264parse                 : H.264 NAL birimlerini ayrıştır
#
#  rtph264pay                : H.264'ü RTP paketlerine böl
#    config-interval=1       : Her IDR'dan önce SPS/PPS gönder
#    pt=96                   : Dinamik RTP payload tipi
#    mtu=1400                : Ethernet MTU'ya uygun paket boyutu
#
#  udpsink                   : UDP üzerinden gönder
#    host                    : Hedef IP (PC)
#    port                    : Hedef port
#    sync=false              : Zamanlama senkronizasyonu yapma (düşük gecikme)
#    async=false             : Asenkron durum değişikliği bekleme
#

log_info "Kamera yayını başlatılıyor: ${ETH0_IP}:${VIDEO_PORT_JETSON} → ${PC_IP}:${VIDEO_PORT_JETSON}"
log_info "Çözünürlük: ${VIDEO_WIDTH}x${VIDEO_HEIGHT} @ ${VIDEO_FPS}fps, Bitrate: $((VIDEO_BITRATE/1000000)) Mbps"
log_info "Durdurmak için Ctrl+C kullanın."
echo ""

# GStreamer pipeline'ı arka planda başlat
gst-launch-1.0 -e \
    nvarguscamerasrc sensor-id=0 \
    ! "video/x-raw(memory:NVMM),width=${VIDEO_WIDTH},height=${VIDEO_HEIGHT},framerate=${VIDEO_FPS}/1,format=NV12" \
    ! nvv4l2h264enc \
        bitrate=${VIDEO_BITRATE} \
        preset-level=1 \
        control-rate=1 \
        insert-sps-pps=true \
        iframeinterval=${VIDEO_FPS} \
    ! "video/x-h264,stream-format=byte-stream" \
    ! h264parse \
    ! rtph264pay \
        config-interval=1 \
        pt=96 \
        mtu=1400 \
    ! udpsink \
        host="${PC_IP}" \
        port=${VIDEO_PORT_JETSON} \
        sync=false \
        async=false \
    &

GST_PID=$!
log_info "GStreamer PID: ${GST_PID}"

# ────────────────────────────────────────────────────
#  TEMİZ KAPATMA (SIGINT/SIGTERM yakalandığında)
# ────────────────────────────────────────────────────
cleanup() {
    echo ""
    log_warn "Kapatma sinyali alındı, temizleniyor..."

    # GStreamer sürecini durdur
    if kill -0 "${GST_PID}" 2>/dev/null; then
        kill -SIGINT "${GST_PID}"
        wait "${GST_PID}" 2>/dev/null
        log_info "GStreamer durduruldu ✓"
    fi

    # İsteğe bağlı: iptables kurallarını temizle
    # iptables -F && iptables -t nat -F
    # log_info "iptables kuralları temizlendi"

    log_info "Betik sonlandırıldı."
    exit 0
}

trap cleanup SIGINT SIGTERM

# Ana süreç GStreamer'ı beklesin
wait "${GST_PID}"
