import sqlite3
import sys

sys.stdout.reconfigure(encoding="utf-8")


def add_card():
    print("================================================================")
    print("   CONG CU DANG KY THE RFID THAT VAO HE THONG BAI DO XE")
    print("================================================================")

    uid = (
        input("Nhap ma UID cua the (viet lien hoac chu hoa, vi du: 1A2B3C4D): ")
        .strip()
        .upper()
    )
    if not uid:
        print("[-] Ma UID khong duoc de trong!")
        return

    plate = input("Nhap bien so xe dang ky (vi du: 43A-999.99): ").strip().upper()
    if not plate:
        plate = "43A-999.99"

    owner = input("Nhap ten chu xe (vi du: Duong Quang Nghi): ").strip()
    if not owner:
        owner = "Chu Xe Dang Ky"

    conn = sqlite3.connect("data/smart_parking.db")
    cur = conn.cursor()

    try:
        cur.execute(
            """
            INSERT INTO Vehicle (rfid_uid, license_plate, owner_name, is_resident, enabled)
            VALUES (?, ?, ?, 1, 1)
        """,
            (uid, plate, owner),
        )
        conn.commit()
        print("\n[+] DANG KY THANH CONG!")
        print(f"    - UID Thẻ:  {uid}")
        print(f"    - Biển số:  {plate}")
        print(f"    - Chủ xe:   {owner}")
        print("    -> Gio day ban co the cam the nay quet va barrier se mo ngay!")
    except sqlite3.IntegrityError:
        cur.execute(
            """
            UPDATE Vehicle SET enabled = 1, license_plate = ?, owner_name = ?
            WHERE rfid_uid = ?
        """,
            (plate, owner, uid),
        )
        conn.commit()
        print(f"\n[+] Da cap nhat va KICH HOAT lai the {uid} thanh cong!")
    finally:
        conn.close()


if __name__ == "__main__":
    add_card()
