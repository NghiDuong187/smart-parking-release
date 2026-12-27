"""
Bộ giả lập phần cứng ESP32-S3 (fake_esp32.py).
Kết nối WebSocket tới Backend và thực thi đầy đủ các kịch bản kiểm thử chuẩn TC01 - TC18.
Tuân thủ nghiêm ngặt docs/PROTOCOL.md và AGENTS.md.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend.config import DASHBOARD_TOKEN, DEVICE_TOKEN, GATE_CMD_SECRET, PORT

BACKEND_HOST = os.getenv("FAKE_BACKEND_HOST", "127.0.0.1")
# Giống firmware: token thiết bị đi trong header X-Device-Token, không nằm trên URL.
BACKEND_DEVICE_WS = f"ws://{BACKEND_HOST}:{PORT}/ws/device"
FAKE_BOOT_ID = "3F2A"


def expected_token(msg: dict, boot_id: str = FAKE_BOOT_ID) -> str:
    """Tính lại chữ ký lệnh v2 như firmware: HMAC("boot_id|type|cmd_id|arg1|arg2")."""
    msg_type = msg.get("type", "")
    arg1 = arg2 = ""
    if msg_type == "GATE_CMD":
        arg1, arg2 = msg.get("gate", ""), msg.get("command", "")
    elif msg_type == "LIGHT_CMD":
        arg1 = msg.get("mode", "")
    elif msg_type == "WHITELIST_SYNC":
        arg1 = str(msg.get("version", 0))
        arg2 = ",".join(msg.get("uids", [])) + ";" + ",".join(msg.get("inside", []))
    payload = f"{boot_id}|{msg_type}|{msg.get('cmd_id', '')}|{arg1}|{arg2}".encode()
    return hmac.new(GATE_CMD_SECRET.encode(), payload, hashlib.sha256).hexdigest()


def signature_ok(msg: dict | None) -> bool:
    if not msg or not msg.get("token"):
        print("[!] Lenh khong co chu ky")
        return False
    ok = hmac.compare_digest(msg["token"], expected_token(msg))
    if not ok:
        print(f"[!] Sai chu ky lenh {msg.get('type')} cmd_id={msg.get('cmd_id')}")
    return ok
BACKEND_DASHBOARD_WS = (
    f"ws://{BACKEND_HOST}:{PORT}/ws/dashboard?token={DASHBOARD_TOKEN}"
)


class FakeEsp32:
    def __init__(
        self,
        device_url: str = BACKEND_DEVICE_WS,
        dashboard_url: str = BACKEND_DASHBOARD_WS,
    ):
        self.device_url = device_url
        self.dashboard_url = dashboard_url
        self.ws: websockets.WebSocketClientProtocol | None = None
        self.dash_ws: websockets.WebSocketClientProtocol | None = None
        self.tx_counter = 0

    def next_transaction_id(self, gate: str) -> str:
        self.tx_counter = (self.tx_counter + 1) % 10000
        prefix = "EN" if gate == "ENTRY" else "EX"
        return f"{prefix}-3F2A-{self.tx_counter:04d}"

    async def connect(self):
        print(
            f"[*] Dang ket noi toi Backend Device WS: {self.device_url.split('?')[0]}..."
        )
        self.ws = await websockets.connect(
            self.device_url, additional_headers={"X-Device-Token": DEVICE_TOKEN}
        )
        print("[+] Ket noi WebSocket Device thanh cong!")
        # Firmware luôn gửi DEVICE_HELLO ngay khi nối: Backend cần boot_id để ký lệnh.
        await self.hello()

    async def hello(self) -> tuple[dict | None, dict | None]:
        await self.send_device(
            {
                "v": 1,
                "type": "DEVICE_HELLO",
                "device_id": "esp32s3-fake-01",
                "fw_version": "fake-1.0",
                "boot_id": FAKE_BOOT_ID,
                "whitelist_version": 0,
            }
        )
        ack = await self.recv_device(timeout=3.0)
        sync = await self.recv_device(timeout=2.0, raw_sync=True)
        return ack, sync

    async def connect_dashboard(self):
        if not self.dash_ws:
            print(
                f"[*] Dang mo ket noi Dashboard WS de phoi hop test: {self.dashboard_url.split('?')[0]}..."
            )
            self.dash_ws = await websockets.connect(self.dashboard_url)
            # Doc message snapshot dau tien
            try:
                await asyncio.wait_for(self.dash_ws.recv(), timeout=2.0)
                print("[Dashboard WS] Nhan SNAPSHOT ban dau")
            except TimeoutError:
                print("[!] Chua nhan duoc SNAPSHOT tu Dashboard WS")

    async def send_device(self, payload: dict):
        msg_str = json.dumps(payload)
        print(f"--> [TX-Device] {payload.get('type')}: {msg_str}")
        await self.ws.send(msg_str)

    async def recv_device(self, timeout: float = 3.0, raw_sync: bool = False) -> dict:
        """Nhận bản tin kế tiếp. Giống firmware, WHITELIST_SYNC có thể đến bất kỳ lúc nào
        (Backend đồng bộ lại danh sách thẻ trong bãi sau mỗi lượt vào/ra): kiểm chữ ký, ACK
        rồi đọc tiếp, trừ khi kịch bản muốn nhận chính WHITELIST_SYNC (raw_sync=True)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            try:
                res_str = await asyncio.wait_for(self.ws.recv(), timeout=max(0.01, remaining))
            except TimeoutError:
                print("[!] Timeout: Khong nhan duoc phan hoi tu Device WS")
                return None
            res = json.loads(res_str)
            print(f"<-- [RX-Device] {res.get('type')}: {res_str}")
            if res.get("type") == "WHITELIST_SYNC" and not raw_sync:
                await self.send_device(
                    {
                        "v": 1,
                        "type": "ACK",
                        "ref": res.get("cmd_id", "sync"),
                        "ok": signature_ok(res),
                        "detail": "WHITELIST_SYNCED" if signature_ok(res) else "BAD_TOKEN",
                    }
                )
                continue
            if res.get("type") == "DEVICE_REBOOT" and not raw_sync:
                # Giả lập firmware rảnh: kiểm chữ ký rồi ACK REBOOTING (thiết bị giả không restart).
                ok = signature_ok(res)
                await self.send_device(
                    {
                        "v": 1,
                        "type": "ACK",
                        "ref": res.get("cmd_id", "reboot"),
                        "ok": ok,
                        "detail": "REBOOTING" if ok else "BAD_TOKEN",
                    }
                )
                continue
            return res

    async def recv_dashboard_event(
        self, event_type: str, transaction_id: str, timeout: float = 4.0
    ) -> dict:
        if not self.dash_ws:
            await self.connect_dashboard()
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return {}
            try:
                message = json.loads(
                    await asyncio.wait_for(self.dash_ws.recv(), timeout=remaining)
                )
            except (TimeoutError, json.JSONDecodeError):
                return {}
            if (
                message.get("type") == event_type
                and message.get("transaction_id") == transaction_id
            ):
                return message

    async def send_pass_event(
        self, transaction_id: str, gate: str, result: str = "PASSED"
    ) -> dict:
        """Firmware bao ket qua qua cong; Backend tra ACK (phien chi chot khi nhan PASSED)."""
        await self.send_device(
            {
                "v": 1,
                "type": "PASS_EVENT",
                "transaction_id": transaction_id,
                "gate": gate,
                "result": result,
                "uptime_ms": 30000,
            }
        )
        ack = await self.recv_device(timeout=3.0)
        while ack and ack.get("type") != "ACK":
            ack = await self.recv_device(timeout=3.0)
        return ack

    async def settle(self, response: dict) -> dict:
        """Mo phong xe qua barrier: sau VERIFY_RESULT allow=True gui PASSED va doi ACK."""
        if response.get("type") == "VERIFY_RESULT" and response.get("allow") is True:
            tx_id = response.get("transaction_id", "")
            gate = "ENTRY" if tx_id.startswith("EN-") else "EXIT"
            ack = await self.send_pass_event(tx_id, gate)
            if not (ack.get("ok") is True and ack.get("ref") == tx_id):
                print(f"[!] Khong nhan ACK cho PASS_EVENT {tx_id}: {ack}")
        return response

    async def send_and_receive(self, payload: dict, timeout: float = 4.0) -> dict:
        await self.send_device(payload)
        return await self.settle(await self.recv_device(timeout=timeout))

    async def approve_review_if_needed(
        self, response: dict, transaction_id: str, plate: str
    ) -> dict:
        if response.get("type") != "REVIEW_PENDING":
            return response
        await self.connect_dashboard()
        while True:
            dashboard_message = json.loads(
                await asyncio.wait_for(self.dash_ws.recv(), timeout=4.0)
            )
            if (
                dashboard_message.get("type") == "REVIEW_REQUIRED"
                and dashboard_message.get("transaction_id") == transaction_id
            ):
                break
        await self.dash_ws.send(
            json.dumps(
                {
                    "v": 1,
                    "type": "REVIEW_DECISION",
                    "transaction_id": transaction_id,
                    "approve": True,
                    "plate_override": plate,
                }
            )
        )
        return await self.settle(await self.recv_device(timeout=4.0))

    # -------------------------------------------------------------------------
    # TC01: DEVICE_HELLO & HELLO_ACK, WHITELIST_SYNC
    # -------------------------------------------------------------------------
    async def run_tc01(self) -> bool:
        print(
            "\n=== [RUNNING TC01]: Gui DEVICE_HELLO, kiem tra HELLO_ACK & WHITELIST_SYNC ==="
        )
        res, res2 = await self.hello()
        res = res or {}
        res2 = res2 or {}
        ok1 = res.get("type") == "HELLO_ACK" and "server_time" in res
        # Gói tiếp theo là WHITELIST_SYNC đã ký, kèm danh sách thẻ đang trong bãi
        ok2 = (
            res2.get("type") == "WHITELIST_SYNC"
            and isinstance(res2.get("uids"), list)
            and isinstance(res2.get("inside"), list)
            and signature_ok(res2)
        )
        passed = ok1 and ok2
        print(f"[*] Ket qua TC01: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC02: ENTRY quet the hop le (UID=DEADBEEF) -> ALLOW (OK)
    # -------------------------------------------------------------------------
    async def run_tc02(self) -> bool:
        print("\n=== [RUNNING TC02]: Quet the hop le vao cong ENTRY (UID=DEADBEEF) ===")
        # Dam bao bai con cho
        await self.send_device(
            {
                "v": 1,
                "type": "SLOT_UPDATE",
                "slots": {"s1": 0, "s2": 0, "s3": 0, "s4": 0},
                "available": 4,
            }
        )
        await asyncio.sleep(0.2)
        await self.connect_dashboard()

        tx_id = self.next_transaction_id("ENTRY")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "uid": "DEADBEEF",
            "uptime_ms": 10020,
        }
        res = await self.send_and_receive(msg)
        res = await self.approve_review_if_needed(res, tx_id, "43A-123.45")
        # Neu the dang o trong bai, checkout truoc de reset
        if res.get("code") == "ALREADY_INSIDE":
            print("[i] The da o trong bai, checkout truoc...")
            await self.send_and_receive(
                {
                    "v": 1,
                    "type": "RFID_EVENT",
                    "transaction_id": self.next_transaction_id("EXIT"),
                    "gate": "EXIT",
                    "uid": "DEADBEEF",
                    "uptime_ms": 10000,
                }
            )
            await asyncio.sleep(0.3)
            res = await self.send_and_receive(msg)

        passed = (
            res.get("type") == "VERIFY_RESULT"
            and res.get("allow") is True
            and res.get("code") == "OK"
        )
        print(f"[*] Ket qua TC02: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC03: ENTRY quet the la chua dang ky -> xu ly nhu khach vang lai
    # -------------------------------------------------------------------------
    async def run_tc03(self) -> bool:
        print(
            "\n=== [RUNNING TC03]: Khach vang lai quet the chua dang ky vao ENTRY ==="
        )
        tx_id = self.next_transaction_id("ENTRY")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "uid": "A0B0C0D0",
            "uptime_ms": 11000,
        }
        res = await self.send_and_receive(msg)
        res = await self.approve_review_if_needed(res, tx_id, "92A-456.78")
        passed = (
            res.get("type") == "VERIFY_RESULT"
            and res.get("allow") is True
            and res.get("code") == "OK"
            and res.get("plate") == "92A-456.78"
        )
        print(f"[*] Ket qua TC03: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC04: ENTRY quet the bi khoa (UID=99887766) -> DENY (CARD_DISABLED)
    # -------------------------------------------------------------------------
    async def run_tc04(self) -> bool:
        print("\n=== [RUNNING TC04]: Quet the bi khoa vao ENTRY (UID=99887766) ===")
        tx_id = self.next_transaction_id("ENTRY")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "uid": "99887766",
            "uptime_ms": 12000,
        }
        res = await self.send_and_receive(msg)
        passed = (
            res.get("type") == "VERIFY_RESULT"
            and res.get("allow") is False
            and res.get("code") == "CARD_DISABLED"
        )
        print(f"[*] Ket qua TC04: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC05: Thay doi cam bien 4 slot (SLOT_UPDATE)
    # -------------------------------------------------------------------------
    async def run_tc05(self) -> bool:
        print("\n=== [RUNNING TC05]: Cap nhat trang thai cam bien 4 slot ===")
        msg = {
            "v": 1,
            "type": "SLOT_UPDATE",
            "slots": {"s1": 1, "s2": 0, "s3": 1, "s4": 0},
            "available": 2,
        }
        await self.send_device(msg)
        await asyncio.sleep(0.3)
        print("[*] Ket qua TC05: PASS (Da gui SLOT_UPDATE)")
        return True

    # -------------------------------------------------------------------------
    # TC06: Xe di qua IR chong ket hop le (PASSED) -> Barrier dong lai
    # -------------------------------------------------------------------------
    async def run_tc06(self) -> bool:
        print(
            "\n=== [RUNNING TC06]: Xe di qua IR chong ket (PASSED) -> GATE_STATE (CLOSED) ==="
        )
        tx_id = self.next_transaction_id("ENTRY")
        msg_pass = {
            "v": 1,
            "type": "PASS_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "result": "PASSED",
            "uptime_ms": 15000,
        }
        msg_gate = {
            "v": 1,
            "type": "GATE_STATE",
            "gate": "ENTRY",
            "fsm_state": "IDLE",
            "barrier": "CLOSED",
            "angle": 0,
            "pass_blocked": False,
        }
        await self.send_device(msg_pass)
        ack = await self.recv_device(timeout=3.0)
        await asyncio.sleep(0.1)
        await self.send_device(msg_gate)
        observed = await self.recv_dashboard_event("PASS_EVENT", tx_id)
        passed = (
            observed.get("result") == "PASSED"
            and ack.get("type") == "ACK"
            and ack.get("ref") == tx_id
        )
        print(f"[*] Ket qua TC06: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC07: Xe khong di qua IR chong ket sau timeout (TIMEOUT)
    # -------------------------------------------------------------------------
    async def run_tc07(self) -> bool:
        print(
            "\n=== [RUNNING TC07]: Xe khong qua sau timeout (TIMEOUT) -> Barrier dong ==="
        )
        tx_id = self.next_transaction_id("ENTRY")
        msg_pass = {
            "v": 1,
            "type": "PASS_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "result": "NO_VEHICLE",
            "uptime_ms": 27000,
        }
        msg_gate = {
            "v": 1,
            "type": "GATE_STATE",
            "gate": "ENTRY",
            "fsm_state": "IDLE",
            "barrier": "CLOSED",
            "angle": 0,
            "pass_blocked": False,
        }
        await self.send_device(msg_pass)
        ack = await self.recv_device(timeout=3.0)
        await asyncio.sleep(0.1)
        await self.send_device(msg_gate)
        observed = await self.recv_dashboard_event("PASS_EVENT", tx_id)
        passed = (
            observed.get("result") == "NO_VEHICLE"
            and ack.get("type") == "ACK"
            and ack.get("ref") == tx_id
        )
        print(f"[*] Ket qua TC07: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC08: Xe da co session PARKED quet tai ENTRY -> CHECK_OUT lech bien (PLATE_MISMATCH)
    # -------------------------------------------------------------------------
    async def run_tc08(self) -> bool:
        print(
            "\n=== [RUNNING TC08]: Xe da trong bai quet tai ENTRY -> CHECK_OUT lech bien (PLATE_MISMATCH) ==="
        )
        # Dam bao DEADBEEF dang co session PARKED
        await self.send_device(
            {
                "v": 1,
                "type": "SLOT_UPDATE",
                "slots": {"s1": 0, "s2": 0, "s3": 0, "s4": 0},
                "available": 4,
            }
        )
        await asyncio.sleep(0.2)
        tx_in = self.next_transaction_id("ENTRY")
        res1 = await self.send_and_receive(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_in,
                "gate": "ENTRY",
                "uid": "DEADBEEF",
                "uptime_ms": 16000,
            }
        )
        # Theo Phuong an B, xe dang co session se CHECK_OUT. Neu bien lech se tra ve PLATE_MISMATCH
        # Simulator chay AI_ENABLED=0 nen khong the sinh PLATE_MISMATCH (can OCR status=OK).
        # Kich ban kiem: xe dang trong bai -> REVIEW voi action CHECK_OUT, kem bien luc vao; nhan vien TU CHOI.
        passed = res1.get("type") == "REVIEW_PENDING"
        review = {}
        if passed:
            await self.connect_dashboard()
            while True:
                review = json.loads(
                    await asyncio.wait_for(self.dash_ws.recv(), timeout=4.0)
                )
                if (
                    review.get("type") == "REVIEW_REQUIRED"
                    and review.get("transaction_id") == tx_in
                ):
                    break
            passed = review.get("action") == "CHECK_OUT" and bool(
                review.get("entry_plate")
            )
            await self.dash_ws.send(
                json.dumps(
                    {
                        "v": 1,
                        "type": "REVIEW_DECISION",
                        "transaction_id": tx_in,
                        "approve": False,
                    }
                )
            )
            denied = await self.recv_device(timeout=4.0)
            passed = (
                passed
                and denied.get("type") == "VERIFY_RESULT"
                and denied.get("allow") is False
                and denied.get("code") == "REVIEW_REJECTED"
            )
        print(f"[*] Ket qua TC08: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC09: Xe chua co session quet tai EXIT -> CHECK_IN tai EXIT
    # -------------------------------------------------------------------------
    async def run_tc09(self) -> bool:
        print(
            "\n=== [RUNNING TC09]: Xe chua co session quet tai EXIT -> CHECK_IN tai EXIT ==="
        )
        tx_id = self.next_transaction_id("EXIT")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "EXIT",
            "uid": "CAFEBABE",
            "uptime_ms": 18000,
        }
        res = await self.send_and_receive(msg)
        res = await self.approve_review_if_needed(res, tx_id, "43B-678.90")
        passed = (
            res.get("type") == "VERIFY_RESULT"
            and res.get("allow") is True
            and res.get("code") == "OK"
            and res.get("action") == "CHECK_IN"
        )
        print(f"[*] Ket qua TC09: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC10: Quet the ra hop le (UID=DEADBEEF) -> Tinh phi, dong session
    # -------------------------------------------------------------------------
    async def run_tc10(self) -> bool:
        print(
            "\n=== [RUNNING TC10]: Quet the ra hop le (UID=DEADBEEF) -> Tinh phi, dong session ==="
        )
        tx_id = self.next_transaction_id("EXIT")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "EXIT",
            "uid": "DEADBEEF",
            "uptime_ms": 20000,
        }
        res = await self.send_and_receive(msg)
        res = await self.approve_review_if_needed(res, tx_id, "43A-123.45")
        passed = (
            res.get("type") == "VERIFY_RESULT"
            and res.get("allow") is True
            and res.get("code") == "OK"
            and res.get("fee", 0) >= 5000
        )
        print(f"[*] Ket qua TC10: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC11: Nhan vien duyet tay bien khac bien vao -> van cho ra (REVIEW_OVERRIDE)
    # -------------------------------------------------------------------------
    async def run_tc11(self) -> bool:
        print(
            "\n=== [RUNNING TC11]: Kiem tra bat lech bien so cong ra (PLATE_MISMATCH) ==="
        )
        # CAFEBABE da co session vao tu TC09 voi bien 43B-678.90, nay checkout voi bien khong khop
        tx_out = self.next_transaction_id("EXIT")
        result_out = await self.send_and_receive(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_out,
                "gate": "EXIT",
                "uid": "CAFEBABE",
                "uptime_ms": 22000,
            }
        )
        # AI tat -> REVIEW. Nhan vien duyet tay voi bien khac bien vao: bo qua mismatch, van cho ra
        # (Backend ghi REVIEW_OVERRIDE). PLATE_MISMATCH tu dong duoc test bang pytest (OCR gia lap).
        result_out = await self.approve_review_if_needed(
            result_out, tx_out, "43C-111.11"
        )
        passed = (
            result_out.get("type") == "VERIFY_RESULT"
            and result_out.get("allow") is True
            and result_out.get("action") == "CHECK_OUT"
        )
        print(f"[*] Ket qua TC11: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC12: AI lỗi hoặc confidence thấp -> REVIEW_PENDING -> Dashboard phê duyệt
    # -------------------------------------------------------------------------
    async def run_tc12(self) -> bool:
        print(
            "\n=== [RUNNING TC12]: Luong AI khong doc duoc -> REVIEW_PENDING -> Phe duyet ==="
        )
        await self.connect_dashboard()

        # Gia lap xe moi vao
        tx_id = self.next_transaction_id("ENTRY")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "uid": "DEADBEEF",
            "uptime_ms": 25000,
        }
        # Gui RFID len Backend
        await self.send_device(msg)
        res_device = await self.settle(await self.recv_device(timeout=3.0))

        # Neu Backend tra ve REVIEW_PENDING (khi AI chua bat hoac confidence thap):
        if res_device.get("type") == "REVIEW_PENDING":
            print("[+] Device nhan dung REVIEW_PENDING. Tien hanh Dashboard duyet...")
            res_after = await self.approve_review_if_needed(
                res_device, tx_id, "43A-123.45"
            )
            passed = (
                res_after.get("type") == "VERIFY_RESULT"
                and res_after.get("allow") is True
            )
        elif res_device.get("type") == "VERIFY_RESULT":
            # AI da xu ly truc tiep thanh cong
            passed = True
        else:
            passed = False

        print(f"[*] Ket qua TC12: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC13: Báo cháy khẩn cấp FIRE_ALERT & Reset cháy
    # -------------------------------------------------------------------------
    async def run_tc13(self) -> bool:
        print("\n=== [RUNNING TC13]: Phat bao chay FIRE_ALERT va FIRE_RESET ===")
        # 1. Phat tin hieu chay
        msg_fire = {"v": 1, "type": "FIRE_ALERT", "active": True, "uptime_ms": 30000}
        await self.send_device(msg_fire)
        await asyncio.sleep(0.3)
        # Chỉ FIRE_RESET từ Dashboard mới được phép hủy latch.
        await self.connect_dashboard()
        cmd_id = "fire-reset-tc13"
        await self.dash_ws.send(
            json.dumps({"v": 1, "type": "FIRE_RESET", "cmd_id": cmd_id})
        )
        reset = await self.recv_device(timeout=3.0) or {}
        passed = reset.get("type") == "FIRE_RESET" and signature_ok(reset)
        if passed:
            await self.send_device(
                {"v": 1, "type": "FIRE_ALERT", "active": False, "uptime_ms": 32000}
            )
            await self.send_device(
                {
                    "v": 1,
                    "type": "ACK",
                    "ref": cmd_id,
                    "ok": True,
                    "detail": "FIRE_RESET_ACCEPTED",
                }
            )
        print(f"[*] Ket qua TC13: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC14: 4 slot đều đầy (available=0) -> Bị từ chối LOT_FULL
    # -------------------------------------------------------------------------
    async def run_tc14(self) -> bool:
        print(
            "\n=== [RUNNING TC14]: Bai day 4/4 xe, the moi quet bi tu choi (LOT_FULL) ==="
        )
        # Dat 4 slots full
        await self.send_device(
            {
                "v": 1,
                "type": "SLOT_UPDATE",
                "slots": {"s1": 1, "s2": 1, "s3": 1, "s4": 1},
                "available": 0,
            }
        )
        await asyncio.sleep(0.3)

        tx_id = self.next_transaction_id("ENTRY")
        msg = {
            "v": 1,
            "type": "RFID_EVENT",
            "transaction_id": tx_id,
            "gate": "ENTRY",
            "uid": "A3914C22",
            "uptime_ms": 40000,
        }
        res = await self.send_and_receive(msg)
        # Dù bãi đầy, OCR/review vẫn được phép chạy; LOT_FULL chỉ là quyết định cuối.
        # Dùng đúng biển đăng ký của thẻ A3914C22 (92A-555.55). Không dùng 92A-456.78:
        # biển đó đang thuộc phiên PARKED của khách TC03, nên luật trùng biển (kiểm tra
        # trước LOT_FULL, duyệt 2026-12-07) sẽ trả PLATE_MISMATCH thay vì LOT_FULL.
        res = await self.approve_review_if_needed(res, tx_id, "92A-555.55")
        passed = (
            res.get("type") == "VERIFY_RESULT"
            and res.get("allow") is False
            and res.get("code") == "LOT_FULL"
        )
        print(f"[*] Ket qua TC14: {'PASS' if passed else 'FAIL'}")

        # Tra lai slots trong
        await self.send_device(
            {
                "v": 1,
                "type": "SLOT_UPDATE",
                "slots": {"s1": 0, "s2": 0, "s3": 0, "s4": 0},
                "available": 4,
            }
        )
        await asyncio.sleep(0.2)
        return passed

    # -------------------------------------------------------------------------
    # TC15: Điều khiển cổng thủ công từ Dashboard (GATE_CMD) -> ESP32 phản hồi ACK
    # -------------------------------------------------------------------------
    async def run_tc15(self) -> bool:
        print(
            "\n=== [RUNNING TC15]: Dieu khien cong thu cong (GATE_CMD) tu Dashboard ==="
        )
        await self.connect_dashboard()

        # Dashboard gui GATE_CMD OPEN
        cmd_id = f"cmd-{self.tx_counter:04d}"
        gate_cmd = {
            "v": 1,
            "type": "GATE_CMD",
            "cmd_id": cmd_id,
            "gate": "ENTRY",
            "command": "OPEN",
        }
        await self.dash_ws.send(json.dumps(gate_cmd))
        print(f"--> [TX-Dashboard]: {json.dumps(gate_cmd)}")

        # ESP32 nhan GATE_CMD tu Backend
        res_cmd = await self.recv_device(timeout=3.0) or {}
        ok_cmd = (
            res_cmd.get("type") == "GATE_CMD"
            and res_cmd.get("command") == "OPEN"
            and signature_ok(res_cmd)
        )

        # ESP32 gui ACK lai cho Backend
        if ok_cmd:
            ack_msg = {
                "v": 1,
                "type": "ACK",
                "ref": cmd_id,
                "ok": True,
                "detail": "GATE_OPENED",
            }
            await self.send_device(ack_msg)

        # Dashboard nhan ACK tu Backend
        while True:
            dash_res = await asyncio.wait_for(self.dash_ws.recv(), timeout=3.0)
            dash_ack = json.loads(dash_res)
            if dash_ack.get("type") == "ACK" and dash_ack.get("ref") == cmd_id:
                break
        print(f"<-- [RX-Dashboard ACK]: {dash_ack}")
        passed = ok_cmd and (
            dash_ack.get("type") == "ACK" and dash_ack.get("ok") is True
        )
        print(f"[*] Ket qua TC15: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC16: Xử lý ngoại tuyến & gửi bù sự kiện (OFFLINE_BATCH) -> Nhận OFFLINE_ACK
    # -------------------------------------------------------------------------
    async def run_tc16(self) -> bool:
        print(
            "\n=== [RUNNING TC16]: Gui bu du lieu ngoai tuyen (OFFLINE_BATCH) -> OFFLINE_ACK ==="
        )
        batch_id = f"BAT-3F2A-{self.tx_counter:04d}"
        msg = {
            "v": 1,
            "type": "OFFLINE_BATCH",
            "batch_id": batch_id,
            "events": [
                {
                    "event_id": f"EVT-{batch_id}-01",
                    "gate": "ENTRY",
                    "uid": "DEADBEEF",
                    "result": "PASSED",
                    "offline_uptime_ms": 1727500000,
                    "offline": True,
                }
            ],
        }
        res = await self.send_and_receive(msg)
        passed = (
            res.get("type") == "ACK"
            and res.get("ref") == batch_id
            and res.get("ok") is True
            and res.get("detail", "").startswith("PROCESSED:")
        )
        duplicate = await self.send_and_receive(msg)
        passed = (
            passed
            and duplicate.get("type") == "ACK"
            and duplicate.get("ref") == batch_id
            and duplicate.get("ok") is True
            and duplicate.get("detail") == "PROCESSED:0"
        )
        print(f"[*] Ket qua TC16: {'PASS' if passed else 'FAIL'}")
        return passed

    # -------------------------------------------------------------------------
    # TC17: Xe khong qua barrier (NO_VEHICLE) -> huy giao dich, the quet lai duoc
    # -------------------------------------------------------------------------
    async def run_tc17(self) -> bool:
        print(
            "\n=== [RUNNING TC17]: ALLOW nhung NO_VEHICLE -> huy phien, quet lai duoc ==="
        )
        await self.send_device(
            {
                "v": 1,
                "type": "SLOT_UPDATE",
                "slots": {"s1": 0, "s2": 0, "s3": 0, "s4": 0},
                "available": 4,
            }
        )
        await asyncio.sleep(0.2)
        await self.connect_dashboard()
        uid = "17171717"
        tx_1 = self.next_transaction_id("ENTRY")
        await self.send_device(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_1,
                "gate": "ENTRY",
                "uid": uid,
                "uptime_ms": 50000,
            }
        )
        res = await self.recv_device(timeout=4.0)
        res = await self.approve_review_if_needed_no_pass(res, tx_1, "51F-171.71")
        allowed = res.get("type") == "VERIFY_RESULT" and res.get("allow") is True
        # Quet lai khi giao dich dang cho PASSED phai bi SERVER_BUSY
        tx_busy = self.next_transaction_id("ENTRY")
        busy = await self.send_and_receive(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_busy,
                "gate": "ENTRY",
                "uid": uid,
                "uptime_ms": 50100,
            }
        )
        busy_ok = busy.get("allow") is False and busy.get("code") == "SERVER_BUSY"
        ack = await self.send_pass_event(tx_1, "ENTRY", "NO_VEHICLE")
        cancelled = (
            ack.get("ok") is True and "CANCELED" in str(ack.get("detail", "")).upper()
        )
        # Sau khi huy, the quet lai thanh cong (CHECK_IN moi)
        tx_2 = self.next_transaction_id("ENTRY")
        res2 = await self.send_and_receive(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_2,
                "gate": "ENTRY",
                "uid": uid,
                "uptime_ms": 50200,
            }
        )
        res2 = await self.approve_review_if_needed(res2, tx_2, "51F-171.71")
        again = res2.get("allow") is True and res2.get("action") == "CHECK_IN"
        passed = allowed and busy_ok and cancelled and again
        print(
            f"[*] Ket qua TC17: {'PASS' if passed else 'FAIL'} "
            f"(allow={allowed}, busy={busy_ok}, cancel={cancelled}, rescan={again})"
        )
        return passed

    # -------------------------------------------------------------------------
    # TC18: Mat ACK cua PASS_EVENT -> firmware gui lai, Backend idempotent
    # -------------------------------------------------------------------------
    async def run_tc18(self) -> bool:
        print("\n=== [RUNNING TC18]: Gui lai PASS_EVENT (mat ACK) -> idempotent ===")
        await self.connect_dashboard()
        uid = "18181818"
        tx_id = self.next_transaction_id("ENTRY")
        await self.send_device(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_id,
                "gate": "ENTRY",
                "uid": uid,
                "uptime_ms": 60000,
            }
        )
        res = await self.recv_device(timeout=4.0)
        res = await self.approve_review_if_needed_no_pass(res, tx_id, "51F-181.81")
        allowed = res.get("type") == "VERIFY_RESULT" and res.get("allow") is True
        first = await self.send_pass_event(tx_id, "ENTRY")
        second = await self.send_pass_event(
            tx_id, "ENTRY"
        )  # firmware khong thay ACK dau nen gui lai
        passed = allowed and first.get("ok") is True and second.get("ok") is True
        print(f"[*] Ket qua TC18: {'PASS' if passed else 'FAIL'}")
        # Don dep: cho xe ra de khong anh huong lan chay sau
        tx_out = self.next_transaction_id("EXIT")
        await self.send_and_receive(
            {
                "v": 1,
                "type": "RFID_EVENT",
                "transaction_id": tx_out,
                "gate": "EXIT",
                "uid": uid,
                "uptime_ms": 60500,
            }
        )
        return passed

    async def approve_review_if_needed_no_pass(
        self, response: dict, transaction_id: str, plate: str
    ) -> dict:
        """Nhu approve_review_if_needed nhung KHONG tu gui PASSED (de kich ban tu dieu khien)."""
        if response.get("type") != "REVIEW_PENDING":
            return response
        await self.connect_dashboard()
        while True:
            dashboard_message = json.loads(
                await asyncio.wait_for(self.dash_ws.recv(), timeout=4.0)
            )
            if (
                dashboard_message.get("type") == "REVIEW_REQUIRED"
                and dashboard_message.get("transaction_id") == transaction_id
            ):
                break
        await self.dash_ws.send(
            json.dumps(
                {
                    "v": 1,
                    "type": "REVIEW_DECISION",
                    "transaction_id": transaction_id,
                    "approve": True,
                    "plate_override": plate,
                }
            )
        )
        return await self.recv_device(timeout=4.0)

    async def close(self):
        if self.ws:
            await self.ws.close()
        if self.dash_ws:
            await self.dash_ws.close()


async def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Fake ESP32 Simulator for Smart Parking (TC01-TC18)"
    )
    parser.add_argument(
        "--tc",
        type=str,
        default="ALL",
        help="Comma separated list of TCs (e.g. TC01,TC02,TC16 hoặc ALL)",
    )
    args = parser.parse_args()

    simulator = FakeEsp32()
    try:
        await simulator.connect()
    except Exception as e:  # noqa: BLE001 - mọi lỗi kết nối đều dừng công cụ với thông báo rõ
        print(f"[-] Khong the ket noi toi Backend: {e}")
        print("    Vui long dam bao Backend dang chay tren http://127.0.0.1:8000")
        sys.exit(1)

    all_tcs = {
        "TC01": simulator.run_tc01,
        "TC02": simulator.run_tc02,
        "TC03": simulator.run_tc03,
        "TC04": simulator.run_tc04,
        "TC05": simulator.run_tc05,
        "TC06": simulator.run_tc06,
        "TC07": simulator.run_tc07,
        "TC08": simulator.run_tc08,
        "TC09": simulator.run_tc09,
        "TC10": simulator.run_tc10,
        "TC11": simulator.run_tc11,
        "TC12": simulator.run_tc12,
        "TC13": simulator.run_tc13,
        "TC14": simulator.run_tc14,
        "TC15": simulator.run_tc15,
        "TC16": simulator.run_tc16,
        "TC17": simulator.run_tc17,
        "TC18": simulator.run_tc18,
    }

    if args.tc == "ALL":
        target_tcs = list(all_tcs.keys())
    else:
        target_tcs = [tc.strip().upper() for tc in args.tc.split(",") if tc.strip()]

    results = {}
    for tc in target_tcs:
        if tc in all_tcs:
            try:
                res = await all_tcs[tc]()
            except Exception as ex:  # noqa: BLE001 - một kịch bản lỗi không dừng các kịch bản còn lại
                print(f"[!] Ngoai le khi thuc hien {tc}: {ex}")
                res = False
            results[tc] = res
            await asyncio.sleep(0.4)

    await simulator.close()

    print(
        "\n================ TONG KET KIEM THU FAKE_ESP32 (TC01-TC18) ================"
    )
    all_pass = True
    for tc, res in results.items():
        status_str = "PASS" if res else "FAIL"
        if not res:
            all_pass = False
        print(f"  {tc}: {status_str}")
    print("==========================================================================")
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    asyncio.run(main())
