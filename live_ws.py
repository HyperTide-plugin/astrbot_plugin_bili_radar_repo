"""B 站直播弹幕 WebSocket —— 用于「实时」感知开播 / 下播。

协议要点（2026-12 实测）：
    * 匿名即可用 `room/v1/Danmu/getConf` 拿到 token 和弹幕服务器列表；
    * 连 `wss://<host>:<port>/sub`，发 op=7 认证包，收到 op=8 {"code":0} 即成功；
    * 之后每 30 秒发一次 op=2 心跳；
    * 业务包是 op=5，protover 0 = JSON，2 = zlib 压缩（内部可含多个包）；
    * 开播/下播事件：cmd 为 LIVE / PREPARING。

这里只处理 JSON + zlib，不引入 brotli（认证时声明 protover=2）。
"""

from __future__ import annotations

import asyncio
import json
import struct
import time
import zlib
from typing import Any, Awaitable, Callable, Optional

import aiohttp

from astrbot.api import logger

HEADER = struct.Struct(">IHHII")
OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3
OP_MESSAGE = 5
OP_AUTH = 7
OP_AUTH_REPLY = 8

HEARTBEAT_SECONDS = 30
HEARTBEAT_DEADLINE = 75
IDLE_TIMEOUT = 90
AUTH_TIMEOUT = 12
BACKOFF = [1, 2, 5, 10, 30, 60]


class LiveWsUnavailable(Exception):
    """这个房间暂时用不了长连接（拿不到 token / 连不上 / 认证失败）。"""


def pack(op: int, body: bytes = b"") -> bytes:
    return HEADER.pack(16 + len(body), 16, 1, op, 1) + body


def unpack(data: bytes) -> list[tuple[int, int, bytes]]:
    """把一帧拆成 [(ver, op, body), ...]；zlib 包会被递归展开。"""
    out: list[tuple[int, int, bytes]] = []
    offset = 0
    size = len(data)
    while offset + 16 <= size:
        try:
            total, header_len, ver, op, _seq = HEADER.unpack_from(data, offset)
        except struct.error:
            break
        if total < header_len or header_len < 16 or offset + total > size:
            break
        body = data[offset + header_len: offset + total]
        offset += total
        if ver == 2:
            try:
                out.extend(unpack(zlib.decompress(body)))
            except zlib.error:
                continue
        elif ver == 3:
            # brotli：我们认证时声明 protover=2，正常不会收到
            continue
        else:
            out.append((ver, op, body))
    return out


def event_from_body(body: bytes) -> Optional[dict]:
    """从 op=5 的正文里解析出开播/下播事件；其他消息返回 None。"""
    if not body:
        return None
    try:
        data = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    cmd = str(data.get("cmd") or "")
    if cmd.startswith("LIVE"):
        return {"status": 1, "raw": data}
    if cmd.startswith("PREPARING"):
        return {"status": 0, "raw": data}
    return None


def backoff_delay(attempt: int) -> int:
    return BACKOFF[min(max(attempt, 0), len(BACKOFF) - 1)]


async def fetch_token(client, room_id: int) -> tuple[str, list[dict]]:
    """拿弹幕服务器 token 和 host 列表（匿名可用）。"""
    try:
        sess = await client._session_or_new()
    except Exception as exc:
        raise LiveWsUnavailable(f"无法创建 HTTP 会话: {exc!r}") from exc
    url = "https://api.live.bilibili.com/room/v1/Danmu/getConf"
    async with sess.get(
        url,
        params={"room_id": room_id, "platform": "pc"},
        headers={"Referer": f"https://live.bilibili.com/{room_id}"},
        **client._proxy_args(),
    ) as resp:
        if resp.status != 200:
            raise LiveWsUnavailable(f"getConf HTTP {resp.status}")
        try:
            body = await resp.json(content_type=None)
        except Exception as exc:
            raise LiveWsUnavailable(f"getConf 响应异常: {exc!r}") from exc

    if int(body.get("code") or 0) != 0:
        raise LiveWsUnavailable(f"getConf code={body.get('code')} {body.get('message')}")
    data = body.get("data") or {}
    token = str(data.get("token") or "")
    hosts = [h for h in (data.get("host_server_list") or []) if h.get("host")]
    if not token or not hosts:
        raise LiveWsUnavailable("没拿到 token 或弹幕服务器列表")
    return token, hosts


class DanmakuClient:
    """一个直播间的长连接。连上后 on_event(status) 会被调用（1 开播 / 0 下播）。"""

    def __init__(
        self,
        room_id: int,
        token: str,
        hosts: list[dict],
        client,
        on_event: Optional[Callable[[int, dict], Awaitable[None]]] = None,
    ):
        self.room_id = room_id
        self.token = token
        self.hosts = hosts
        self.client = client
        self.on_event = on_event
        self.connected = False
        self.last_packet = 0.0
        self.last_heartbeat_reply = 0.0
        self.events = 0
        self._closed = False
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._host_index = 0

    async def stop(self) -> None:
        self._closed = True
        ws = self._ws
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass

    def _url(self) -> str:
        host = self.hosts[self._host_index % len(self.hosts)]
        port = host.get("wss_port") or host.get("port") or 443
        return f"wss://{host['host']}:{port}/sub"

    async def run(self) -> None:
        attempt = 0
        while not self._closed:
            try:
                await self._connect_once()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except LiveWsUnavailable as exc:
                logger.warning(f"[bili_radar] 直播间 {self.room_id} 实时连接不可用：{exc}")
            except Exception as exc:
                logger.debug(f"[bili_radar] 直播间 {self.room_id} 连接异常：{exc!r}")
            self.connected = False
            if self._closed:
                break
            # 换一个弹幕服务器再试
            self._host_index += 1
            await asyncio.sleep(backoff_delay(attempt))
            attempt += 1

    async def _connect_once(self) -> None:
        sess = await self.client._session_or_new()
        url = self._url()
        try:
            ws = await sess.ws_connect(url, heartbeat=None, max_msg_size=0)
        except Exception as exc:
            raise LiveWsUnavailable(f"连接 {url} 失败：{exc!r}") from exc

        self._ws = ws
        try:
            auth = {
                "uid": 0,
                "roomid": self.room_id,
                "protover": 2,
                "platform": "web",
                "type": 2,
                "key": self.token,
            }
            await ws.send_bytes(pack(OP_AUTH, json.dumps(auth).encode()))

            deadline = time.time() + AUTH_TIMEOUT
            authed = False
            while not authed and time.time() < deadline:
                msg = await ws.receive(timeout=AUTH_TIMEOUT)
                if msg.type != aiohttp.WSMsgType.BINARY:
                    if msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        raise LiveWsUnavailable("认证阶段连接被关闭")
                    continue
                for _ver, op, body in unpack(msg.data):
                    if op == OP_AUTH_REPLY:
                        code = 0
                        try:
                            code = int(json.loads(body.decode("utf-8", "ignore")).get("code") or 0)
                        except Exception:
                            pass
                        if code != 0:
                            raise LiveWsUnavailable(f"认证失败 code={code}")
                        authed = True
            if not authed:
                raise LiveWsUnavailable("认证超时")

            self.connected = True
            self.last_packet = time.time()
            self.last_heartbeat_reply = time.time()
            logger.info(f"[bili_radar] 直播间 {self.room_id} 实时连接已建立")

            heartbeat = asyncio.create_task(self._heartbeat(ws))
            try:
                await self._read_loop(ws)
            finally:
                heartbeat.cancel()
                try:
                    await heartbeat
                except (asyncio.CancelledError, Exception):
                    pass
        finally:
            self.connected = False
            self._ws = None
            if not ws.closed:
                await ws.close()

    def heartbeat_overdue(self, now: float | None = None) -> bool:
        """心跳回包超时阈值（秒）；弹幕活跃也算存活。"""
        now = time.time() if now is None else now
        last = max(self.last_packet, self.last_heartbeat_reply)
        return bool(last) and now - last > HEARTBEAT_DEADLINE

    async def _heartbeat(self, ws) -> None:
        while not self._closed and not ws.closed:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await ws.send_bytes(pack(OP_HEARTBEAT))
            except Exception:
                return
            if self.heartbeat_overdue():
                logger.warning(
                    f"[bili_radar] 直播间 {self.room_id} 心跳无响应 "
                    f"{HEARTBEAT_DEADLINE}s，主动重连"
                )
                try:
                    await ws.close()
                except Exception:
                    pass
                return

    async def _read_loop(self, ws) -> None:
        while not self._closed:
            msg = await ws.receive(timeout=IDLE_TIMEOUT)
            if msg.type == aiohttp.WSMsgType.BINARY:
                self.last_packet = time.time()
                for _ver, op, body in unpack(msg.data):
                    if op == OP_HEARTBEAT_REPLY:
                        self.last_heartbeat_reply = time.time()
                        continue
                    if op != OP_MESSAGE:
                        continue
                    event = event_from_body(body)
                    if event is None:
                        continue
                    self.events += 1
                    logger.info(
                        f"[bili_radar] 直播间 {self.room_id} 收到事件 "
                        f"{'开播' if event['status'] == 1 else '下播'}"
                    )
                    if self.on_event:
                        await self.on_event(event["status"], event)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                raise LiveWsUnavailable("连接已关闭")
