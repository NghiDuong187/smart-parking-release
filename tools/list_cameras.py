"""
Công cụ quét danh sách Camera USB trên Windows (DirectShow).
Chạy: python tools/list_cameras.py
"""

import cv2


def list_available_cameras(max_tested=5):
    available = []
    print("[*] Dang quet cac camera tren he thong...")
    for index in range(max_tested):
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
        if cap.isOpened():
            ret, _ = cap.read()
            if ret:
                w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                fps = cap.get(cv2.CAP_PROP_FPS)
                available.append(index)
                print(
                    f"  [+] Camera index {index}: San sang (Do phan giai: {w}x{h}, FPS: {fps})"
                )
            cap.release()
    if not available:
        print("  [-] Khong tim thay camera USB nao duoc ket noi.")
    else:
        print(f"[*] Tong so camera kha dung: {len(available)}")
    return available


if __name__ == "__main__":
    list_available_cameras()
