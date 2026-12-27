import sqlite3
import sys

sys.stdout.reconfigure(encoding="utf-8")

conn = sqlite3.connect("data/smart_parking.db")
cur = conn.cursor()

print("=== DANH SACH THE XE DANG KY TRONG CSDL ===")
for v in cur.execute(
    "SELECT rfid_uid, license_plate, owner_name, enabled FROM Vehicle"
).fetchall():
    print(f"UID: {v[0]} | Bien so: {v[1]} | Chu xe: {v[2]} | Kich hoat: {v[3]}")
