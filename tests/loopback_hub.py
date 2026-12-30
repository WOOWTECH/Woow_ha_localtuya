"""A Tuya gateway on 127.0.0.1, enough of it for the tests: no real device.

3.3: heartbeats are acknowledged and every plain status query is answered
"json obj data unvalid"; a sub-device's state is returned only to the query that
names its DPs (CONTROL_NEW, every value null).

3.4 / 3.5: the device side of the session key negotiation, then heartbeats, the
sub-device online list and status queries. A client holding another key is hung
up on, ignored (`refuses="silent"`), or answered under the hub's own key
(`refuses="answer"`; whether a real gateway ever does that is not known).
"""

import asyncio
import binascii
import hmac
import json
import os
import struct
from hashlib import sha256

from custom_components.localtuya.core.pytuya import parser
from custom_components.localtuya.core.pytuya.cipher import AESCipher
from custom_components.localtuya.core.pytuya.const import TuyaMessage

PREFIX_55AA, PREFIX_6699 = 0x000055AA, 0x00006699
NEG_START, NEG_RESP, NEG_FINISH = 3, 4, 5
CONTROL, STATUS, HEART_BEAT, DP_QUERY, CONTROL_NEW = 7, 8, 9, 10, 13
DP_QUERY_NEW, SUBDEVICES = 16, 64
UNVALID = b"json obj data unvalid"  # codespell:ignore


class LoopbackHub:
    def __init__(self, key, version="3.3", children=None, **behaviour):
        """`children` is {node id: {dp: value}}.

        3.3 `reply`: "status" (an ACK, then a STATUS push), "control_new" (the
        state in the reply itself), "echo" (the query sent back), "silent", or
        "nothing" (data unvalid even to the query by DP id).
        `mute`: node ids whose queries are never answered (switched off).
        `plain_child_queries`: a 3.3 hub that does answer a child's DP_QUERY.
        `on_plain`: "ignore" or "hang_up" on a child's DP_QUERY.
        `slow`: {node id: seconds} before a child's queries by DP id are answered.
        """
        self.key = key
        self.version = version
        self.children = children if children is not None else {"a4c101": {"1": True}}
        self.reply = behaviour.get("reply", "status")
        self.plain_child_queries = behaviour.get("plain_child_queries", False)
        self.on_plain = behaviour.get("on_plain")
        self.slow = behaviour.get("slow", {})
        self.refuses = behaviour.get("refuses", "close")
        self.refuse_next = behaviour.get("refuse_next", 0)
        self.mute = behaviour.get("mute", ())
        self.received: list[tuple[int, dict]] = []  # (command, decoded request)
        self.connections = 0
        self.refused = 0
        self.accepted = 0
        self.port = None
        self._server = None
        self._writers = set()

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()

    def sent(self, command):
        return [body for cmd, body in self.received if cmd == command]

    async def _serve(self, reader, writer):
        self.connections += 1
        self._writers.add(writer)
        try:
            if self.version == "3.3":
                await self._serve_33(reader, writer)
            else:
                await self._serve_34(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    # ------------------------------------------------------------ 3.3
    def _encrypt(self, data: bytes, key=None):
        return AESCipher(key or self.key.encode()).encrypt(data, use_base64=False)

    def _frame_33(self, seqno, cmd, payload=b""):
        body = struct.pack(">I", 0) + payload  # return code, then the payload
        head = struct.pack(">4I", PREFIX_55AA, seqno, cmd, len(body) + 8)
        crc = binascii.crc32(head + body) & 0xFFFFFFFF
        return head + body + struct.pack(">2I", crc, 0x0000AA55)

    def _decode_33(self, payload: bytes) -> dict:
        if payload.startswith(b"3.3"):
            payload = payload[15:]
        try:
            text = AESCipher(self.key.encode()).decrypt(payload, use_base64=False)
            return json.loads(text)
        except (ValueError, UnicodeDecodeError):
            return {}  # encrypted with a key that is not ours

    async def _serve_33(self, reader, writer):
        while True:
            head = await reader.readexactly(16)
            prefix, seqno, cmd, length = struct.unpack(">4I", head)
            if prefix != PREFIX_55AA:
                return
            rest = await reader.readexactly(length)
            request = self._decode_33(rest[:-8]) if rest[:-8] else {}
            self.received.append((cmd, request))
            cid = request.get("cid")
            if cid in self.mute:
                continue
            if cmd == DP_QUERY and cid and self.on_plain:
                if self.on_plain == "hang_up":
                    return
                continue
            if cmd == HEART_BEAT:
                writer.write(self._frame_33(seqno, cmd))
            elif cmd == CONTROL:
                writer.write(self._frame_33(seqno, cmd))
            elif cmd == DP_QUERY and self.plain_child_queries and cid in self.children:
                state = {"dps": self.children[cid], "cid": cid}
                writer.write(
                    self._frame_33(
                        seqno, cmd, self._encrypt(json.dumps(state).encode())
                    )
                )
            elif cmd in (DP_QUERY, SUBDEVICES):
                writer.write(self._frame_33(seqno, cmd, self._encrypt(UNVALID)))
            elif cmd == CONTROL_NEW:
                asyncio.get_running_loop().call_later(
                    self.slow.get(cid, 0), self._answer_by_dp_id, writer, seqno, request
                )
            await writer.drain()

    def report(self, cid, dps, cmd=STATUS, seqno=0):
        """A 3.3 hub passes on what a sub-device says (or answers late)."""
        self.children[cid].update(dps)
        body = self._encrypt(json.dumps({"dps": dps, "cid": cid}).encode())
        for writer in self._writers:
            writer.write(self._frame_33(seqno, cmd, b"3.3" + bytes(12) + body))

    def _answer_by_dp_id(self, writer, seqno, request):
        cid = request.get("cid")
        asked = request.get("dps") or {}
        state = self.children.get(cid)
        if self.reply == "silent":
            return
        if self.reply == "nothing" or state is None:
            writer.write(self._frame_33(seqno, CONTROL_NEW, self._encrypt(UNVALID)))
            return
        if self.reply == "echo":
            values = asked
        else:
            values = {dp: state[dp] for dp in asked if dp in state}
        body = self._encrypt(json.dumps({"dps": values, "cid": cid}).encode())
        if self.reply == "status":
            writer.write(self._frame_33(seqno, CONTROL_NEW))  # the bare ACK
            writer.write(self._frame_33(0, STATUS, b"3.3" + bytes(12) + body))
        else:
            writer.write(self._frame_33(seqno, CONTROL_NEW, body))

    # ------------------------------------------------------------ 3.4 / 3.5
    async def _read_34(self, reader, key):
        """(seqno, cmd, plain payload), or None if `key` does not open it."""
        first = await reader.readexactly(4)
        if struct.unpack(">I", first)[0] == PREFIX_6699:
            head = first + await reader.readexactly(14)
            _, _, seqno, cmd, length = struct.unpack(">IHIII", head)
            body = await reader.readexactly(length + 4)
            if self.version != "3.5":
                return None
            iv, sealed, tag = body[:12], body[12:-20], body[-20:-4]
            try:
                payload = AESCipher(key).decrypt(
                    sealed,
                    use_base64=False,
                    decode_text=False,
                    iv=iv,
                    header=head[4:],
                    tag=tag,
                )
            except Exception:  # wrong key: the GCM tag does not verify
                return None
        else:
            head = first + await reader.readexactly(12)
            _, seqno, cmd, length = struct.unpack(">4I", head)
            body = await reader.readexactly(length)
            mac = hmac.new(key, head + body[:-36], sha256).digest()
            if self.version != "3.4" or not hmac.compare_digest(mac, body[-36:-4]):
                return None
            payload = AESCipher(key).decrypt(body[:-36], False, decode_text=False)
        return seqno, cmd, payload

    def _frame_34(self, key, seqno, cmd, payload=b""):
        if self.version == "3.5":
            message = TuyaMessage(seqno, cmd, 0, payload, 0, True, PREFIX_6699, True)
        else:
            body = self._encrypt(payload, key) if payload else b""
            message = TuyaMessage(
                seqno, cmd, 0, bytes(4) + body, 0, True, PREFIX_55AA, False
            )
        return parser.pack_message(message, hmac_key=key)

    def _session_key(self, real, local_nonce, remote_nonce):
        mixed = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce))
        cipher = AESCipher(real)
        if self.version == "3.4":
            return cipher.encrypt(mixed, False, pad=False)
        return cipher.encrypt(mixed, use_base64=False, pad=False, iv=local_nonce[:12])[
            12:28
        ]

    async def _serve_34(self, reader, writer):
        key = self.key.encode()
        local_nonce, remote_nonce = None, os.urandom(16)
        while True:
            frame = await self._read_34(reader, key)
            if self.refuse_next and frame is not None and frame[1] == NEG_START:
                self.refuse_next -= 1
                frame = None
            if frame is None:
                self.refused += 1
                if self.refuses == "close":
                    return
                if self.refuses == "answer":
                    proof = hmac.new(key, bytes(16), sha256).digest()
                    writer.write(self._frame_34(key, 1, NEG_RESP, remote_nonce + proof))
                    await writer.drain()
                continue
            seqno, cmd, payload = frame
            if cmd == NEG_START:
                local_nonce = payload[:16]
                proof = hmac.new(key, local_nonce, sha256).digest()
                writer.write(self._frame_34(key, seqno, NEG_RESP, remote_nonce + proof))
            elif cmd == NEG_FINISH:
                key = self._session_key(key, local_nonce, remote_nonce)
                self.accepted += 1
            else:
                if payload[:3] in (b"3.4", b"3.5"):
                    payload = payload[15:]
                request = json.loads(payload) if payload else {}
                self.received.append((cmd, request))
                if request.get("cid") in self.mute:
                    continue
                answer = None
                if cmd == SUBDEVICES:
                    answer = {
                        "reqType": "subdev_online_stat_report",
                        "data": {"online": list(self.children), "offline": []},
                    }
                elif cmd == DP_QUERY_NEW:
                    cid = request.get("cid")
                    answer = {"dps": self.children.get(cid, {}), "cid": cid}
                body = json.dumps(answer).encode() if answer else b""
                writer.write(self._frame_34(key, seqno, cmd, body))
            await writer.drain()
