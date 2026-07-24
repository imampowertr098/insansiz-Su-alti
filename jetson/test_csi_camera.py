import cv2

def gstreamer_pipeline(
    sensor_id=0,
    capture_width=1280,
    capture_height=720,
    display_width=1280,
    display_height=720,
    framerate=30,
    flip_method=0,
):
    """
    Jetson Nano CSI Kamera (nvarguscamerasrc) GStreamer pipeline string oluşturucu.
    
    sensor-id: CAM0 için 0, CAM1 için 1
    flip_method:
        0: Normal (döndürme yok)
        1: Saat yönünün tersine 90 derece
        2: 180 derece (baş aşağı)
        3: Saat yönünde 90 derece
        4: Yatay aynalama (Horizontal Flip)
        5: Dikey aynalama (Vertical Flip)
    """
    return (
        f"nvarguscamerasrc sensor-id={sensor_id} ! "
        f"video/x-raw(memory:NVMM), width=(int){capture_width}, height=(int){capture_height}, framerate=(fraction){framerate}/1 ! "
        f"nvvidconv flip-method={flip_method} ! "
        f"video/x-raw, width=(int){display_width}, height=(int){display_height}, format=(string)BGRx ! "
        f"videoconvert ! "
        f"video/x-raw, format=(string)BGR ! appsink drop=True"
    )

def test_camera():
    sensor_id = 0  # CAM0 Portu
    pipeline = gstreamer_pipeline(
        sensor_id=sensor_id,
        capture_width=1280,
        capture_height=720,
        display_width=1280,
        display_height=720,
        framerate=30,
        flip_method=0
    )
    
    print(f"[BİLGİ] CAM{sensor_id} portu başlatılıyor...")
    print(f"[BİLGİ] GStreamer Pipeline: {pipeline}")
    
    cap = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)
    
    if not cap.isOpened():
        print("[HATA] Kamera açılamadı! Lütfen bağlantıları ve nvargus-daemon servisini kontrol edin.")
        return

    print("[BAŞARILI] Kamera açıldı. Çıkmak için ekranda 'q' tuşuna basın.")
    
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                print("[HATA] Görüntü karesi alınamadı!")
                break
                
            # Ekrana FPS/Durum bilgisi yazdır
            cv2.putText(frame, f"CAM{sensor_id} - Live Stream", (20, 40),
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
            
            cv2.imshow(f"Jetson Nano CSI Camera (CAM{sensor_id})", frame)
            
            # 'q' tuşuna basılırsa döngüden çık
            if cv2.waitKey(1) & 0xFF == ord('q'):
                break
    finally:
        cap.release()
        cv2.destroyAllWindows()
        print("[BİLGİ] Kamera kapatıldı.")

if __name__ == "__main__":
    test_camera()
