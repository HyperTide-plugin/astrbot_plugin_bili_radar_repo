"""B 站 UP 主监控插件（AstrBot）。

功能：
    * 订阅关系保存在插件配置中：UP 列表、直播列表、推送会话
    * 聊天指令只读：/bili list、/bili info <UID>、/bili id
    * 后台协程负责动态轮询、直播探测与 WebSocket 实时监听
    * 命中后按会话配置主动推送动态、视频、专栏、音频与开播/下播
    * 可选图片模式：Pillow 本地渲染卡片，不依赖外部截图服务
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import random
import re
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Image, Plain
from astrbot.api.star import Context, Star

from astrbot.api import logger

try:
    from astrbot.api import AstrBotConfig
except Exception:  # 兼容少数版本
    from astrbot.core.config.astrbot_config import AstrBotConfig

try:  # 插件仪表盘用的 Web API helper（v4.9+）
    from astrbot.api.web import error_response, json_response
    from astrbot.api.web import request as web_request
except Exception:  # 老版本没有这套 API，仪表盘会自动降级
    error_response = None
    json_response = None
    web_request = None

from .bili_api import BiliClient, BiliError, BiliRiskError
from .parser import KIND_LABEL, parse_dynamic
from . import qr as qr_mod
from . import render as card_mod
from . import live_ws as ws_mod
from . import env_setup

try:  # 持久化目录，拿不到就退化到工作目录
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except Exception:  # pragma: no cover
    def get_astrbot_data_path() -> str:
        return os.getcwd()


PLUGIN_DIR_NAME = "astrbot_plugin_bili_radar"
STATE_VERSION = 3

# 默认推送模板，占位符：{nick} {uid} {text} {title} {link} {time} {kind} {duration} {peak}
DEFAULT_TPL: dict[str, str] = {
    "dynamic": "【动态提醒】{nick} 发布了新动态\n{text}\n{link}",
    "video": "【视频提醒】{nick} 发布了新视频\n{title}\n{link}",
    "article": "【专栏提醒】{nick} 发布了新专栏\n{title}\n{link}",
    "audio": "【音频提醒】{nick} 发布了新音频\n{title}\n{link}",
    "forward": "【转发提醒】{nick}\n{text}\n{link}",
    "live_on": "【开播提醒】{nick} 开播啦~\n{title}\n{link}",
    "live_off": "【下播提醒】{nick} 下播啦！\n直播时间：{start} ~ {end}（共 {duration}）\n人气峰值：{peak}",
}

TPL_KEY = {
    "dynamic": "tpl_dynamic",
    "video": "tpl_video",
    "article": "tpl_article",
    "audio": "tpl_audio",
    "forward": "tpl_forward",
    "live_on": "tpl_live_on",
    "live_off": "tpl_live_off",
}

# 原插件默认用的第三方截图站，机房网络基本连不上，遇到就当没配置
LEGACY_IMAGE_SERVICE = "http://opus.bilibilibot.com/ScreenShot_biliOpus.php?url="

# 1.3.2 及更早版本的下播模板；老配置里存着这个值时自动升级成新版（带起止时间）
LEGACY_TPL_LIVE_OFF = "【下播提醒】{nick} 下播啦！\n直播时长：{duration}\n人气峰值：{peak}"


class _BlankDict(dict):
    def __missing__(self, key: str) -> str:  # 占位符没给值就当空串
        return ""


def render_tpl(tpl: str, **kwargs: Any) -> str:
    try:
        out = tpl.format_map(_BlankDict(**kwargs))
    except Exception:
        out = tpl
    return out.strip()


def in_quiet_hours(spec: str, now: datetime | None = None) -> bool:
    """判断当前是否在勿扰时段，spec 形如 "23:30-07:30"。"""
    spec = (spec or "").strip()
    if not spec or "-" not in spec:
        return False
    now = now or datetime.now()
    left, right = spec.split("-", 1)

    def to_minutes(x: str) -> int:
        x = x.strip().replace("：", ":")
        hh, _, mm = x.partition(":")
        return int(hh) * 60 + int(mm or 0)

    try:
        start, end = to_minutes(left), to_minutes(right)
    except Exception:
        return False
    if start == end:
        return False
    cur = now.hour * 60 + now.minute
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def parse_subscriptions(raw: Any, default_sessions: list[str] | None = None) -> list[dict]:
    """解析订阅配置。

    每行一条：  UID | 推送会话1,推送会话2 | 备注
    也接受 UID：会话1,会话2 的写法；# 开头是注释。
    没写会话的行会套用 default_sessions。
    """
    if isinstance(raw, list):
        raw = "\n".join(str(x) for x in raw)
    defaults = [str(s).strip() for s in (default_sessions or []) if str(s).strip()]
    text = str(raw or "")
    merged: dict[str, dict] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[|｜\t]", line)]
        head = parts[0]
        # 兼容 "UID：会话列表" 写法，只认数字开头的才算
        colon = re.match(r"^\s*(\d+)\s*[:：]\s*(.+)$", head)
        if colon:
            parts = [colon.group(1), colon.group(2)] + parts[1:]
        uid = re.sub(r"[^0-9]", "", parts[0])
        if not uid:
            logger.warning(f"[bili_radar] 订阅行缺少 UID，已跳过：{line}")
            continue
        sessions: list[str] = []
        if len(parts) >= 2:
            sessions = [s for s in re.split(r"[,，;；\s]+", parts[1]) if s]
        note = parts[2] if len(parts) >= 3 else ""
        entry = merged.setdefault(uid, {"uid": uid, "sessions": [], "note": note})
        for s in sessions:
            if s not in entry["sessions"]:
                entry["sessions"].append(s)
        if note and not entry["note"]:
            entry["note"] = note

    for entry in merged.values():
        if not entry["sessions"] and defaults:
            entry["sessions"] = list(defaults)
    return list(merged.values())


def fmt_ts(ts: int) -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%m-%d %H:%M")
    except Exception:
        return "-"


def fmt_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}小时{minutes}分钟"
    if minutes:
        return f"{minutes}分钟"
    return f"{seconds}秒"


def image_component(url: str):
    """兼容不同小版本的 fromURL / from_url。"""
    for name in ("fromURL", "from_url"):
        fn = getattr(Image, name, None)
        if callable(fn):
            try:
                return fn(url)
            except Exception:
                continue
    return Image(file=url)


def _data_dir() -> str:
    base = get_astrbot_data_path()
    path = os.path.join(base, "plugin_data", PLUGIN_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def _temp_dir() -> str:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

        return get_astrbot_temp_path()
    except Exception:
        return tempfile.gettempdir()


def image_from_bytes(data: bytes, name: str = "bili_qr.png"):
    """把 PNG 落盘再交给消息组件，兼容不同版本的文件构造方式。"""
    path = os.path.join(_temp_dir(), name)
    with open(path, "wb") as f:
        f.write(data)
    for attr in ("fromFileSystem", "from_file_system"):
        fn = getattr(Image, attr, None)
        if callable(fn):
            try:
                return fn(path)
            except Exception:
                continue
    return Image(file=path)


class BiliMonitor(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.conf = config
        self._client = BiliClient(
            self._cfg("cookie", ""),
            self._cfg("proxy", ""),
            int(self._cfg("risk_cooldown", 300)),
        )
        self._task: asyncio.Task | None = None
        self._live_task: asyncio.Task | None = None
        self._feed_task: asyncio.Task | None = None
        self._ws_worker_task: asyncio.Task | None = None
        self._feed_next = 0.0
        self._feed_error_at = 0.0
        self._state_lock = threading.Lock()
        self._start_delay = 8.0
        self._stop = asyncio.Event()
        self._state: dict[str, dict] = {}
        self._state_path = os.path.join(_data_dir(), "state.json")
        self._last_risk_warn = 0.0
        self._last_sub_warn = 0.0
        self._last_block_notice = 0.0
        self._pending_login: dict | None = None
        # 直播实时监听：room_id -> DanmakuClient，room_id -> {uid, ...}
        self._watchers: dict[int, Any] = {}
        self._watcher_tasks: list[asyncio.Task] = []
        self._room_uids: dict[int, set[str]] = {}
        self._live_locks: dict[str, asyncio.Lock] = {}
        self._ws_retry_at: dict[int, float] = {}
        self._ws_queue: asyncio.Queue[int] = asyncio.Queue()
        self._ws_queued: set[int] = set()
        # 当前 Cookie 是谁的账号：{"logged_in", "name", "mid", "face", "ts"}
        self._account: dict = {"logged_in": False, "name": "", "mid": "", "face": "", "ts": 0}
        self._emotes: dict[str, str] = {}
        self._emotes_at = 0.0
        self._emote_cache: dict[str, dict] = {}
        self._env_task: asyncio.Task | None = None
        self._env_install_task: asyncio.Task | None = None
        self._env_lock = asyncio.Lock()
        self._env_state: dict = {"installing": False, "step": "", "started": 0.0, "result": None}
        self._load_state()
        self._register_web_apis()

    # ------------------------------------------------------------------ 配置

    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            value = self.conf.get(key) if self.conf is not None else None
        except Exception:
            value = None
        if value is None or value == "":
            return default
        return value

    def _bool_cfg(self, key: str, default: bool = True) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off", "")
        return bool(value)

    @staticmethod
    def _as_list(value: Any) -> list[str]:
        """配置项统一成字符串列表：既接受 list，也接受逗号/换行分隔的字符串。"""
        if isinstance(value, str):
            value = re.split(r"[,，;；\s]+", value)
        if not isinstance(value, list):
            return []
        return [str(v).strip() for v in value if str(v).strip()]

    def _uids(self) -> list[str]:
        """订阅的 UP 主 UID 列表。"""
        out: list[str] = []
        for item in self._as_list(self._cfg("uids", [])):
            uid = re.sub(r"[^0-9]", "", item)
            if uid and uid not in out:
                out.append(uid)
        return out

    def _room_overrides(self) -> dict[str, int]:
        """手填的直播间号，格式 "UID:房间号"，没写的就自动获取。"""
        out: dict[str, int] = {}
        for item in self._as_list(self._cfg("room_overrides", [])):
            m = re.match(r"^(\d+)\s*[:：=]\s*(\d+)$", item)
            if not m:
                continue
            uid, room = m.group(1), int(m.group(2))
            if room > 0:
                out[uid] = room
        return out

    def _targets(self) -> list[str]:
        """默认推送会话。严格隔离下它不会补给任何 UP 主，只作为批量配置的来源。"""
        return self._as_list(self._cfg("push_targets", []))

    def _routes(self) -> dict[str, list[str]]:
        """每个 UP 主自己的推送会话。

        配置里每行一条，两种写法都认：
            946974|aiocqhttp:GroupMessage:123456
            946974:aiocqhttp:GroupMessage:123456

        会话 ID 自己就带冒号，所以冒号写法只按**第一个**冒号切。
        """
        out: dict[str, list[str]] = {}
        for item in self._as_list(self._cfg("routes", [])):
            if "|" in item:
                uid_part, _, target = item.partition("|")
            else:
                m = re.match(r"^\s*(\d+)\s*[:：]\s*(.+)$", item)
                if not m:
                    continue
                uid_part, target = m.group(1), m.group(2)
            uid = re.sub(r"[^0-9]", "", uid_part)
            target = target.strip()
            if not uid or not target:
                continue
            bucket = out.setdefault(uid, [])
            if target not in bucket:
                bucket.append(target)
        return out

    def _subscriptions(self) -> list[dict]:
        """把配置拼成内部订阅结构。

        推送目标按 UP 主隔离：每个 UP 只发给自己配的群。
        没配专属群时，只有关闭了严格隔离才回落到默认推送。
        """
        uids = self._uids()
        targets = self._targets()
        strict = self._bool_cfg("strict_isolation", True)

        # 兼容旧版的 subscriptions 文本配置（升级上来的配置还能用）
        if not uids:
            legacy = parse_subscriptions(self._cfg("subscriptions", ""), targets)
            if legacy:
                return legacy
            return []

        overrides = self._room_overrides()
        routes = self._routes()

        subs: list[dict] = []
        for uid in uids:
            own = routes.get(uid) or []
            if own:
                sessions = list(own)
            elif strict:
                sessions = []
            else:
                sessions = list(targets)
            subs.append(
                {
                    "uid": uid,
                    "sessions": sessions,
                    "room_id": overrides.get(uid, 0),
                    "note": "",
                    "own_targets": bool(own),
                }
            )

        orphan = [uid for uid in overrides if uid not in uids]
        if orphan:
            logger.debug(f"[bili_radar] 这些 UID 填了直播间号但没订阅：{', '.join(orphan)}")
        orphan_routes = [uid for uid in routes if uid not in uids]
        if orphan_routes:
            logger.debug(f"[bili_radar] 这些 UID 配了推送群但没订阅：{', '.join(orphan_routes)}")
        return subs

    # ------------------------------------------------------------------ 状态

    def _load_state(self) -> None:
        try:
            with open(self._state_path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("uids"), dict):
                self._state = data["uids"]
            elif isinstance(data, dict):
                self._state = {k: v for k, v in data.items() if isinstance(v, dict)}
        except FileNotFoundError:
            self._state = {}
        except Exception as e:
            logger.warning(f"[bili_radar] 读取状态文件失败，将重建：{e!r}")
            self._state = {}

        # 重启后立刻排一轮检查，别沿用上次存下来的 next_due（可能已经过期或很晚）
        for state in self._state.values():
            state["next_due"] = 0
            state["next_live_due"] = 0
            self._normalize_live_state(state)

    def _save_state(self) -> None:
        payload = {"version": STATE_VERSION, "uids": self._state}
        tmp = self._state_path + ".tmp"
        try:
            with self._state_lock:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=1)
                os.replace(tmp, self._state_path)
        except Exception as e:
            logger.warning(f"[bili_radar] 保存状态失败：{e!r}")

    # ------------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        if self._running():
            return
        if not self._bool_cfg("enable", True):
            logger.info("[bili_radar] enable=false，后台监控未启动")
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._dynamics_loop())
        self._live_task = asyncio.create_task(self._live_loop())
        self._ws_worker_task = asyncio.create_task(self._ws_worker())
        self._env_task = asyncio.create_task(self._env_bootstrap())
        if self._feed_enabled():
            self._feed_task = asyncio.create_task(self._feed_loop())
            logger.info("[bili_radar] 后台监控已启动（动态 + 直播 + 全局动态流）")
        else:
            logger.info("[bili_radar] 后台监控已启动（动态 + 直播 双循环）")

    def _running(self) -> bool:
        return bool(
            (self._task and not self._task.done())
            or (self._live_task and not self._live_task.done())
            or (self._feed_task and not self._feed_task.done())
            or (self._ws_worker_task and not self._ws_worker_task.done())
        )

    async def _env_bootstrap(self) -> None:
        """启动后检测渲染依赖；缺了就在 Linux 容器里尝试自动安装。"""
        try:
            await asyncio.sleep(6)
            if not self._bool_cfg("auto_install_deps", True):
                return
            if not self._bool_cfg("image_mode", True):
                return
            info = env_setup.detect()
            if not info["missing"]:
                logger.info(f"[bili_radar] 图片渲染依赖齐全（Pillow {info['pillow']}）")
                return
            if not info["auto_install_supported"]:
                logger.info(
                    "[bili_radar] 当前不是 Linux，跳过依赖自动安装；缺少："
                    + "、".join(info["missing"])
                )
                return
            if not info["can_install"]:
                logger.warning(
                    "[bili_radar] 缺少依赖（" + "、".join(info["missing"])
                    + "），但无法自动安装：" + (info["hint"] or "未知原因")
                )
                return
            logger.info(
                "[bili_radar] 检测到缺少依赖（" + "、".join(info["missing"]) + "），开始自动安装…"
            )
            await self._env_run(info["missing"])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[bili_radar] 依赖自检失败：{e!r}")

    def _env_step(self, step: dict) -> None:
        if "label" in step:
            self._env_state["step"] = step["label"]

    async def _env_run(self, missing: list[str]) -> dict:
        async with self._env_lock:
            if self._env_state["installing"]:
                return self._env_state.get("result") or {}
            self._env_state.update({
                "installing": True,
                "step": "准备中",
                "started": time.time(),
                "result": None,
            })
            try:
                result = await env_setup.install(missing, on_step=self._env_step)
            except Exception as e:
                result = {
                    "ok": False,
                    "supported": env_setup.is_linux(),
                    "reason": f"安装过程异常：{e!r}",
                    "steps": [],
                    "after": env_setup.detect(),
                    "manual": env_setup.manual_commands(missing),
                }
            self._env_state.update({
                "installing": False,
                "step": "",
                "result": result,
            })
            if result.get("ok"):
                after = result.get("after") or {}
                logger.info(
                    "[bili_radar] 依赖安装完成，字体："
                    + str((after.get("fonts") or {}).get("emoji") or "无")
                )
            else:
                logger.warning(
                    f"[bili_radar] 依赖安装未完成：{result.get('reason') or '未知原因'}"
                )
            return result

    def _env_payload(self) -> dict:
        data = env_setup.detect()
        data["installing"] = bool(self._env_state["installing"])
        data["step"] = self._env_state.get("step") or ""
        data["result"] = self._env_state.get("result")
        data["auto_install"] = self._bool_cfg("auto_install_deps", True)
        return data

    async def terminate(self) -> None:
        self._stop.set()
        for task in (self._task, self._live_task, self._feed_task, self._ws_worker_task, self._env_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._task = None
        self._live_task = None
        self._feed_task = None
        self._ws_worker_task = None
        self._env_task = None
        await self._stop_watchers()
        await self._client.close()
        self._save_state()

    async def _stop_watchers(self) -> None:
        for watcher in list(self._watchers.values()):
            try:
                await watcher.stop()
            except Exception:
                pass
        self._watchers.clear()
        self._room_uids.clear()
        self._ws_retry_at.clear()
        self._ws_queued.clear()
        while not self._ws_queue.empty():
            try:
                self._ws_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        for task in self._watcher_tasks:
            if not task.done():
                task.cancel()
        self._watcher_tasks = []

    # ------------------------------------------------------------------ 主循环

    async def _sleep_tick(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _loop(self) -> None:
        """合并循环（手动/兼容用；正常运行时由两个独立循环各自调度）。"""
        await asyncio.sleep(self._start_delay)
        while not self._stop.is_set():
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("[bili_radar] 轮询异常：\n" + traceback.format_exc())
            await self._sleep_tick(3)

    async def _dynamics_loop(self) -> None:
        await asyncio.sleep(self._start_delay)  # 等 AstrBot 的各个平台适配器就绪
        while not self._stop.is_set():
            try:
                await self._dynamics_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("[bili_radar] 动态轮询异常：\n" + traceback.format_exc())
            await self._sleep_tick(3)

    async def _live_loop(self) -> None:
        await asyncio.sleep(self._start_delay)
        while not self._stop.is_set():
            try:
                await self._live_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("[bili_radar] 直播轮询异常：\n" + traceback.format_exc())
            await self._sleep_tick(3)

    def _feed_enabled(self) -> bool:
        return (self._bool_cfg("dynamic_feed", True)
                and bool(str(self._cfg("cookie", "") or "").strip()))

    async def _feed_loop(self) -> None:
        await asyncio.sleep(self._start_delay)
        while not self._stop.is_set():
            try:
                await self._feed_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("[bili_radar] 全局动态流异常：\n" + traceback.format_exc())
            await self._sleep_tick(3)

    async def _feed_tick(self) -> None:
        """一次请求拉取「关注动态」，覆盖所有订阅 UP。"""
        if not self._feed_enabled():
            return
        now = time.time()
        if now < self._feed_next:
            return
        interval = max(10, int(self._cfg("dynamic_feed_interval", 10)))
        self._feed_next = now + interval * random.uniform(0.95, 1.05)
        if self._client.blocked_for() > 0:
            return
        if now - self._feed_error_at < 60:
            return
        try:
            raws = await self._client.dynamic_feed()
        except BiliRiskError as e:
            self._feed_error_at = now
            logger.warning(f"[bili_radar] 全局动态流被风控：{e}")
            return
        except BiliError as e:
            self._feed_error_at = now
            logger.warning(f"[bili_radar] 全局动态流请求失败：{e}")
            return

        subs = {s["uid"]: s for s in self._subscriptions()}
        grouped: dict[str, list[dict]] = {}
        for raw in raws:
            item = parse_dynamic(raw)
            if not item or item["uid"] not in subs:
                continue
            grouped.setdefault(item["uid"], []).append(item)
        if not grouped:
            logger.debug("[bili_radar] 全局动态流没有订阅中的新动态")
            return

        for uid, items in grouped.items():
            state = self._state.setdefault(uid, {})
            try:
                await self._handle_dynamic_items(subs[uid], state, items)
            except Exception:
                logger.error(
                    f"[bili_radar] 处理全局动态 {uid} 异常：\n{traceback.format_exc()}"
                )
        self._save_state()

    async def _tick(self) -> None:
        await self._dynamics_tick()
        await self._live_tick()

    async def _dynamics_tick(self) -> None:
        blocked = self._client.blocked_for()
        if blocked > 0:
            now = time.time()
            if now - self._last_block_notice > 600:
                self._last_block_notice = now
                logger.warning(
                    f"[bili_radar] B 站接口冷却中（还剩 {int(blocked)} 秒），本轮跳过。"
                    "若持续 412，请在配置里填 cookie 或 proxy。"
                )
            return

        subs = self._subscriptions()
        if not subs:
            now = time.time()
            if now - self._last_sub_warn > 600:
                self._last_sub_warn = now
                logger.info("[bili_radar] 还没有配置订阅（配置项 subscriptions），本轮跳过")
            return

        # 顺带确认一下当前 Cookie 是哪个账号（10 分钟缓存，不会频繁请求）
        await self._refresh_account()
        if await self._tick_dynamics(subs, time.time()):
            self._save_state()

    async def _live_tick(self) -> None:
        if self._client.blocked_for() > 0:
            return
        subs = self._subscriptions()
        if not subs:
            return
        self._prune_watchers(subs)
        if await self._tick_live(subs, time.time()):
            self._save_state()

    async def _tick_dynamics(self, subs: list[dict], now: float) -> bool:
        """动态批：按 next_due 顺序查，单轮限量。"""
        due: list[tuple[dict, dict]] = []
        for sub in subs:
            state = self._state.setdefault(sub["uid"], {})
            if float(state.get("next_due") or 0) <= now:
                due.append((sub, state))
        if not due:
            return False
        due.sort(key=lambda pair: float(pair[1].get("next_due") or 0))

        limit = max(1, int(self._cfg("max_check_per_tick", 5)))
        batch = due[:limit]
        for idx, (sub, state) in enumerate(batch):
            if self._stop.is_set():
                return True
            try:
                await self._check_dynamics(sub, state)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(f"[bili_radar] 检查 {sub['uid']} 异常：\n{traceback.format_exc()}")
            state["next_due"] = time.time() + self._dynamic_interval(state)
            if idx < len(batch) - 1:
                # B 站对匿名请求有软限流（返回 code=0 但 items 为空），拉开一点间隔
                await asyncio.sleep(2.0 + random.uniform(0, 1.0))
        return True

    async def _tick_live(self, subs: list[dict], now: float) -> bool:
        """直播批：和动态完全独立，按 next_live_due 走；同房间只探测一次。"""
        if not (self._bool_cfg("notify_live", True) and self._bool_cfg("live_monitor", True)):
            return False

        timeout = max(30, int(self._cfg("live_confirm_timeout", 120)))
        due: list[tuple[dict, dict]] = []
        for sub in subs:
            state = self._state.setdefault(sub["uid"], {})
            # 确认卡太久就放弃，下一轮重新判断，避免永远停在 pending
            if state.get("live_pending") is not None:
                since = float(state.get("live_pending_since") or 0)
                if since and now - since > timeout:
                    logger.warning(
                        f"[bili_radar] 直播间 {state.get('room_id')} 开播确认超时"
                        f"（>{timeout}s），清空待确认状态"
                    )
                    state["live_pending"] = None
                    state["live_pending_since"] = 0
                    state["live_confirm"] = 0
                    state["next_live_due"] = 0
            if float(state.get("next_live_due") or 0) <= now:
                due.append((sub, state))
        if not due:
            return False

        groups: dict[int, list[tuple[dict, dict]]] = {}
        unresolved: list[tuple[dict, dict]] = []
        for sub, state in due:
            try:
                room = int(sub.get("room_id") or state.get("room_id") or 0)
            except (TypeError, ValueError):
                room = 0
            if room:
                groups.setdefault(room, []).append((sub, state))
            else:
                unresolved.append((sub, state))

        sem = asyncio.Semaphore(max(1, int(self._cfg("live_concurrency", 8))))

        async def run_room(room: int, items: list[tuple[dict, dict]]) -> None:
            async with sem:
                await self._probe_room(room, items, force=False)

        tasks = [asyncio.create_task(run_room(room, items)) for room, items in groups.items()]
        for sub, state in unresolved:
            # 还没解析出房间号的，单独走一次（会顺手解析）
            try:
                await self._check_live(sub, state)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(f"[bili_radar] 解析直播间失败 {sub['uid']}：{traceback.format_exc()}")
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        for sub, state in due:
            state["next_live_due"] = time.time() + self._live_interval(sub, state)
        return True

    def _live_interval(self, sub: dict, state: dict) -> float:
        """WS 在线只做低频对账；WS 不可用或正在确认状态时用快间隔。"""
        fast = max(5, int(self._cfg("live_fallback_interval", 10)))
        # 正在等确认（抖动判定 / WS 的 PREPARING 触发）→ 尽快复查，最多等 10 秒
        if state.get("live_pending") is not None or state.get("live_verify"):
            return min(fast, 10) * random.uniform(0.9, 1.1)
        try:
            room = int(sub.get("room_id") or state.get("room_id") or 0)
        except (TypeError, ValueError):
            room = 0
        watcher = self._watchers.get(room) if room else None
        if watcher is not None and getattr(watcher, "connected", False):
            interval = self._live_poll_seconds()
            base = interval if state.get("live") == 1 else max(60, interval)
        else:
            base = fast
        return base * random.uniform(0.9, 1.1)

    def _dynamic_interval(self, state: dict) -> float:
        """近 30 分钟更新过就按活跃间隔，否则退避到空闲间隔。"""
        active = max(10, int(self._cfg("check_interval", 30)))
        idle = max(active, int(self._cfg("idle_interval", 120)))
        last_ts = int(state.get("last_ts") or 0)
        hot = bool(last_ts) and (time.time() - last_ts) < 1800
        return (active if hot else idle) * random.uniform(0.85, 1.15)

    def _prune_watchers(self, subs: list[dict]) -> None:
        """订阅里已经没有的直播间，把长连接停掉。"""
        alive = {sub["uid"] for sub in subs}
        for room_id in list(self._room_uids.keys()):
            self._room_uids[room_id] &= alive
            if self._room_uids[room_id]:
                continue
            watcher = self._watchers.pop(room_id, None)
            self._room_uids.pop(room_id, None)
            self._ws_retry_at.pop(room_id, None)
            if watcher is not None:
                asyncio.create_task(watcher.stop())

    async def _check_uid(self, sub: dict) -> None:
        uid = sub["uid"]
        state = self._state.setdefault(uid, {})
        if any(self._bool_cfg(f"notify_{k}", True) for k in ("dynamic", "video", "article", "audio", "forward")):
            await self._check_dynamics(sub, state)
        if self._bool_cfg("notify_live", True) and self._bool_cfg("live_monitor", True):
            await self._check_live(sub, state)
        state["last_check"] = int(time.time())

    # ------------------------------------------------------------------ 动态

    async def _fetch_dynamics(self, uid: str) -> list[dict]:
        """取一页动态（空结果的重试在 BiliClient 里做）。"""
        try:
            data = await self._client.dynamics(uid)
        except BiliRiskError as e:
            self._warn_risk(uid, e)
            return []
        except BiliError as e:
            logger.warning(f"[bili_radar] 拉取 {uid} 动态失败：{e}")
            return []
        return [p for p in (parse_dynamic(i) for i in (data.get("items") or [])) if p]

    async def _check_dynamics(self, sub: dict, state: dict) -> None:
        items = await self._fetch_dynamics(sub["uid"])
        if not items:
            return
        await self._handle_dynamic_items(sub, state, items)

    async def _handle_dynamic_items(self, sub: dict, state: dict, items: list[dict]) -> None:
        uid = sub["uid"]
        nick = (items[0].get("nick") or "").strip()
        face = (items[0].get("face") or "").strip()
        old_name = state.get("name") or ""
        if nick:
            state["name"] = nick
        if face:
            state["face"] = face
        state["name_at"] = int(time.time())
        if nick and nick != old_name:
            logger.info(f"[bili_radar] {uid} 昵称更新：{old_name or '未知'} -> {nick}")

        seen: list[str] = list(state.get("seen") or [])
        seen_set = set(seen)
        first_run = not seen_set
        now = int(time.time())
        fresh_hours = max(0, int(self._cfg("first_run_hours", 24)))
        max_age_hours = max(0, int(self._cfg("dynamic_max_age_hours", 24)))
        last_ts = int(state.get("last_ts") or 0)
        if last_ts > now + 300:
            last_ts = 0
        old_skipped = 0

        pending: list[dict] = []
        for item in items:
            if item["id"] in seen_set:
                continue
            # 置顶的老动态不推（原插件也有这层过滤）
            if item["pinned"] and now - item["ts"] > 3600:
                seen.append(item["id"])
                seen_set.add(item["id"])
                continue
            ts = int(item.get("ts") or 0)
            if ts <= 0:
                seen.append(item["id"])
                seen_set.add(item["id"])
                continue
            # 任何轮次都不推过期动态：接口偶尔会翻出旧分页
            if max_age_hours and now - ts > max_age_hours * 3600:
                seen.append(item["id"])
                seen_set.add(item["id"])
                old_skipped += 1
                continue
            # 低于该 UP 的历史水位线（留 120 秒容差）也视为旧动态
            if last_ts and ts + 120 < last_ts:
                seen.append(item["id"])
                seen_set.add(item["id"])
                old_skipped += 1
                continue
            # 首次运行只推最近 N 小时的，避免一上线刷屏；填 0 表示首次一条都不推
            if first_run:
                too_old = fresh_hours <= 0 or (ts and now - ts > fresh_hours * 3600)
                if too_old:
                    seen.append(item["id"])
                    seen_set.add(item["id"])
                    continue
            pending.append(item)

        if old_skipped and now - int(state.get("old_skip_log_at") or 0) > 3600:
            state["old_skip_log_at"] = now
            logger.info(f"[bili_radar] {uid} 跳过 {old_skipped} 条过期动态")

        pending.sort(key=lambda x: x["ts"])
        limit = max(1, int(self._cfg("max_new_per_round", 5)))
        skipped = pending[:-limit] if len(pending) > limit else []
        for item in skipped:
            if item["id"] not in seen_set:
                seen.append(item["id"])
                seen_set.add(item["id"])
        pending = pending[-limit:]

        quiet = self._in_quiet()
        has_sessions = bool([s for s in (sub.get("sessions") or []) if s])
        if not has_sessions and pending:
            logger.info(f"[bili_radar] {uid} 有 {len(pending)} 条更新，但没有配置推送会话")
        for item in pending:
            if item["id"] not in seen_set:
                seen.append(item["id"])
                seen_set.add(item["id"])
            # 开播动态（DYNAMIC_TYPE_LIVE_RCMD）和直播监控是同一件事，
            # 交给 _check_live 统一发「开播提醒」，这里只记 ID、不推送，
            # 否则会出现「开播提醒 + 动态提醒」两条重复消息。
            if item["kind"] == "live":
                # 顺便把开播动态里的房间号记下来，给直播监控用（有些号查不到 room_id）
                if not state.get("room_id"):
                    m = re.search(r"live\.bilibili\.com/(\d+)", item.get("link") or "")
                    if m:
                        state["room_id"] = int(m.group(1))
                        logger.debug(f"[bili_radar] 从直播动态补到房间号 {state['room_id']}")
                logger.debug(f"[bili_radar] 跳过直播动态 {item['id']}（开播提醒走直播监控）")
                continue
            if not self._bool_cfg(f"notify_{item['kind']}", True):
                continue
            if quiet:
                logger.info(f"[bili_radar] 勿扰时段，跳过推送 {item['kind']} {item['id']}")
                continue
            if not has_sessions:
                continue
            await self._push_dynamic(sub, item)

        state["seen"] = seen[-300:]
        max_ts = max((int(i.get("ts") or 0) for i in items), default=0)
        if max_ts > 0:
            max_ts = min(max_ts, now + 300)
            base_last = int(state.get("last_ts") or 0)
            state["last_ts"] = max(base_last, max_ts) if base_last <= now + 300 else max_ts

    def _head_text(self, tpl: str, **kwargs: Any) -> str:
        """图片模式的文字部分：只留标题行和链接，正文交给卡片，链接才能点。"""
        raw = render_tpl(tpl, **{**kwargs, "text": ""})
        lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
        return "\n".join(lines)

    async def _push_dynamic(self, sub: dict, item: dict) -> None:
        if item["kind"] == "live":
            # 兜底：直播动态不该走动态推送（防止别处直接调用时重复）
            return
        kind = item["kind"] if item["kind"] in DEFAULT_TPL else "dynamic"
        tpl = self._cfg(TPL_KEY.get(kind, "tpl_dynamic")) or DEFAULT_TPL[kind]
        full_text = (item["text"] or "").strip()
        text = full_text
        if len(text) > 500:
            text = text[:500] + "…"
        title = (item["title"] or "").strip()
        if len(title) > 120:
            title = title[:120] + "…"
        # 视频/专栏/音频的模板只有标题，没有正文；opus 卡片里标题常为空，拿正文顶上
        if not title and item["kind"] in ("video", "article", "audio"):
            title = text[:60] + ("…" if len(text) > 60 else "")
            text = ""
            full_text = ""

        message = render_tpl(
            tpl,
            nick=item["nick"] or sub["uid"],
            uid=sub["uid"],
            text=text,
            title=title,
            link=item["link"],
            time=fmt_ts(item["ts"]),
            kind=KIND_LABEL.get(item["kind"], "动态"),
        )
        if not message:
            message = f"{item['nick']} 更新了{KIND_LABEL.get(item['kind'], '动态')}\n{item['link']}"

        at_all = self._bool_cfg("at_all_dynamic", False)

        # 图片模式：先用本地渲染（不依赖外部服务），其次外部截图站，都不行才发文字
        if self._bool_cfg("image_mode", True):
            card = await self._render_card(item, title=title, text=full_text)
            if card:
                # 标题行 + 链接单独发文字，这样链接可以点；正文交给卡片
                head = self._head_text(
                    tpl,
                    nick=item["nick"] or sub["uid"],
                    uid=sub["uid"],
                    text=text,
                    title=title,
                    link=item["link"],
                    time=fmt_ts(item["ts"]),
                    kind=KIND_LABEL.get(item["kind"], "动态"),
                )
                if await self._push(sub, head, png=card, at_all=at_all):
                    return
            shot = self._screenshot_url(item["link"])
            if shot and await self._push(sub, message, images=[shot], at_all=at_all):
                return
            logger.warning(
                f"[bili_radar] 图片模式不可用（UID {sub['uid']}），本条退回文本："
                f"card={'ok' if card else 'none'}, service={'yes' if shot else 'no'}"
            )

        images: list[str] = []
        if item["kind"] in ("video", "audio"):
            images = [item["cover"]] if item["cover"] else item["images"][:1]
        elif self._bool_cfg("attach_images", True):
            images = item["images"][:4]

        await self._push(
            sub,
            message,
            images=images,
            at_all=at_all,
        )

    # ------------------------------------------------------------------ 直播

    async def _resolve_room(self, sub: dict, state: dict) -> tuple[int, bool]:
        """返回 (房间号, 是否手填)；查不到返回 (0, False)。"""
        uid = sub["uid"]
        manual_room = int(sub.get("room_id") or 0)
        if manual_room:
            state["room_id"] = manual_room
            return manual_room, True

        room_id = int(state.get("room_id") or 0)
        if room_id:
            return room_id, False
        try:
            room_id = await self._client.live_room_id(uid)
        except BiliRiskError as e:
            self._warn_risk(uid, e)
            return 0, False
        if room_id:
            state["room_id"] = room_id
            return room_id, False
        logger.debug(f"[bili_radar] {uid} 没查到直播间号（可能没开通过直播间）")
        return 0, False

    async def _ensure_live_identity(self, uid: str, state: dict) -> None:
        """昵称/头像按 TTL 刷新；缺失时立即补，别每轮都多打一个请求。"""
        ttl = max(0, int(self._cfg("name_refresh_hours", 6))) * 3600
        if state.get("name"):
            last = float(state.get("name_at") or 0)
            if ttl <= 0 or (last and time.time() - last < ttl):
                return
        try:
            master = await self._client.live_master(uid)
            name = (master.get("uname") or "").strip()
            face = (master.get("face") or "").strip()
            old = state.get("name") or ""
            if name:
                state["name"] = name
            if face:
                state["face"] = face
            if name or face:
                state["name_at"] = int(time.time())
            if name and name != old:
                logger.info(f"[bili_radar] {uid} 昵称更新（直播接口）：{old or '未知'} -> {name}")
        except Exception:
            pass

    async def _check_live(self, sub: dict, state: dict) -> None:
        """单个 UID 的直播检查（手动检查 / 还没解析出房间号时用）。"""
        uid = sub["uid"]
        room_id, _manual = await self._resolve_room(sub, state)
        if not room_id:
            return
        await self._ensure_live_identity(uid, state)
        await self._probe_room(room_id, [(sub, state)], force=True)

    async def _probe_room(
        self, room_id: int, items: list[tuple[dict, dict]], *, force: bool = False
    ) -> None:
        """一个直播间探测一次，结果套用到所有订阅它的 UID。

        force=False 时：WS 在线就只按 live_poll_interval 对账；
        否则每次都用轻量接口 room_init 探一下，状态变了才拉详情。
        """
        for sub, _state in items:
            await self._ensure_watcher(room_id, sub["uid"])

        watcher = self._watchers.get(room_id)
        connected = watcher is not None and getattr(watcher, "connected", False)
        now = time.time()
        reconcile = max(10, self._live_poll_seconds())
        verify = any(st.get("live_verify") for _sub, st in items)
        pending_now = any(st.get("live_pending") is not None for _sub, st in items)

        try:
            status = await self._client.live_status_fast(room_id)
        except BiliRiskError as e:
            for sub, _st in items:
                self._warn_risk(sub["uid"], e)
            return
        except BiliError as e:
            logger.debug(f"[bili_radar] 探测直播间 {room_id} 失败：{e}")
            for sub, st in items:
                if not int(sub.get("room_id") or 0):
                    st["room_id"] = 0
            return

        status_changed = any(status != st.get("live") for _sub, st in items)

        # WS 在线时只做低频对账；但待确认、状态变化、双源校验必须继续探测，
        # 否则 live_confirm 永远停在 1/2，最后被超时清空。
        if connected and not force and not verify and not pending_now and not status_changed:
            last_full = min(float(st.get("live_full_at") or 0) for _sub, st in items)
            if now - last_full < reconcile:
                return

        # 第一次看到这个直播间：先记基线，避免把"已经在播"当成开播
        for _sub, st in items:
            if not st.get("live_baseline"):
                self._ensure_live_baseline(st, status, 0, now)

        changed = any(status != st.get("live") for _sub, st in items)
        pending = any(
            st.get("live_pending") is not None or st.get("live_verify") for _sub, st in items
        )
        need_full = force or changed or pending
        if not need_full:
            last_full = min(float(st.get("live_full_at") or 0) for _sub, st in items)
            need_full = (now - last_full) >= reconcile

        if not need_full:
            # 状态没变：只清确认计数，已排队的确认不能在这里丢掉
            for _sub, st in items:
                if st.get("live") == status:
                    st["live_confirm"] = 0
            return

        try:
            info = await self._client.live_room(room_id)
        except BiliRiskError as e:
            for sub, _st in items:
                self._warn_risk(sub["uid"], e)
            return
        except BiliError as e:
            logger.debug(f"[bili_radar] 取直播间 {room_id} 详情失败：{e}")
            for _sub, st in items:
                st["room_id"] = 0
            return

        # 完整接口是权威：有 live_status 字段就以它为准（0 不能被快速探测的 1 覆盖）
        if "live_status" in info:
            real_status = int(info.get("live_status") or 0)
        else:
            real_status = status
        live_time = self._parse_live_time(info.get("live_time"))
        has_detail = ("live_time" in info) or ("online" in info)
        cover = info.get("system_cover") or info.get("user_cover") or info.get("cover") or ""
        title = (info.get("title") or "").strip()
        online = int(info.get("online") or 0)
        ts = time.time()

        confirm_times = max(1, int(self._cfg("live_confirm_times", 2)))
        conflict = ("live_status" in info) and (real_status != status)
        for sub, st in items:
            st["live_polled_at"] = ts
            st["live_full_at"] = ts
            st.pop("live_verify", None)

            if conflict:
                # 两个接口打架（开播瞬间常见）：这轮不判定，10 秒后重查，别把真实开播判死
                st["live_verify"] = True
                st["live_pending"] = None
                logger.info(
                    f"[bili_radar] 直播间 {room_id} 双源不一致"
                    f"（fast={status} full={real_status} online={online} "
                    f"live_time={info.get('live_time')!r}），本轮不判定，10 秒后重查"
                )
                continue

            # 第一次看到这个直播间：只记基线，不发消息（避免重启/新装时把"已在播"当开播）
            if self._ensure_live_baseline(st, real_status, live_time, ts):
                continue

            prev = self._normalize_live_state(st)
            if real_status == prev:
                st["live_pending"] = None
                st["live_pending_since"] = 0
                st["live_confirm"] = 0
                await self._apply_live_status(
                    sub, st, real_status,
                    title=title, cover=cover, online=online,
                    room_id=room_id, source="poll", live_time=live_time,
                    has_detail=has_detail,
                )
                continue

            # 状态变化先「确认」：连续 N 次探测结果一致才生效，避免 B 站接口抖动造成误报
            if st.get("live_pending") == real_status:
                st["live_confirm"] = int(st.get("live_confirm") or 0) + 1
            else:
                st["live_pending"] = real_status
                st["live_confirm"] = 1
                st["live_pending_since"] = ts

            # 下播如果快速接口和完整接口都说 0、online 也为 0，直接判下播，
            # 不再等第二次 10 秒确认；单接口抖动仍会走下面的确认逻辑。
            fast_off = real_status == 0 and status == 0 and online == 0 and prev == 1
            need = 1 if fast_off else confirm_times
            if int(st.get("live_confirm") or 0) < need:
                logger.info(
                    f"[bili_radar] 直播间 {room_id} 状态 {prev}->{real_status} 待确认"
                    f"（{st.get('live_confirm')}/{need}，online={online}）"
                )
                continue
            if fast_off:
                logger.info(f"[bili_radar] 直播间 {room_id} 双源确认下播，立即推送")

            st["live_pending"] = None
            st["live_pending_since"] = 0
            st["live_confirm"] = 0
            await self._apply_live_status(
                sub,
                st,
                real_status,
                title=title,
                cover=cover,
                online=online,
                room_id=room_id,
                source="poll",
                live_time=live_time,
                has_detail=has_detail,
            )

    def _ensure_live_baseline(
        self, state: dict, status: int, live_time: int, now_ts: float
    ) -> bool:
        """第一次看到某个直播间：只记录基线，不发消息。返回 True = 本次只是初始化。"""
        if state.get("live_baseline"):
            return False
        state["live_baseline"] = True
        state["live"] = status
        state["live_notified"] = False
        state["live_pending"] = None
        state["live_confirm"] = 0
        if status == 1:
            state["live_start"] = int(live_time or now_ts)
            state["peak"] = 0
        else:
            state["live_start"] = 0
            state["peak"] = 0
        logger.info(
            f"[bili_radar] 直播间 {state.get('room_id') or '?'} 首次观察，"
            f"记录基线 live={status}（不发消息）"
        )
        return True

    def _parse_live_time(self, value: Any) -> int:
        """B 站的 live_time 可能是时间戳，也可能是 "YYYY-MM-DD HH:MM:SS"（北京时间）。"""
        if value is None or isinstance(value, bool):
            return 0
        if isinstance(value, (int, float)):
            return int(value)
        text = str(value).strip()
        if not text:
            return 0
        if text.isdigit():
            return int(text)
        try:
            dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            return int(dt.timestamp())
        except Exception:
            return 0

    def _live_start_evidence(
        self, live_time: int, online: int, now_ts: int, has_detail: bool = True
    ) -> tuple[bool, str]:
        """判断这次 1 是不是「真的刚开播」，避免把早已在播/接口抖动当成开播。"""
        grace = max(0, int(self._cfg("live_start_grace", 0)))
        if live_time > 0:
            age = now_ts - live_time
            if age < -300:
                # 时间戳明显异常（时区/接口问题），退回 online 判断
                return (online > 0), f"live_time 异常（{age}s，online={online}）"
            if grace == 0 or age <= grace:
                return True, f"开播 {age}s"
            return False, f"已开播 {age // 60} 分钟（错过开头）"
        if online > 0:
            return True, f"无 live_time，online={online}"
        if not has_detail:
            # 接口连 online/live_time 都没给，不能拿"缺数据"当"没开播"
            return True, "接口未返回明细字段，按事件处理"
        return False, "无 live_time 且 online=0（证据不足）"

    def _normalize_live_state(self, state: dict) -> int | None:
        """兼容旧 state.json：live 可能是字符串，live_push_at 可能是毫秒/未来时间。"""
        live = state.get("live")
        if isinstance(live, str):
            text = live.strip()
            if text in ("0", "1"):
                live = int(text)
        elif isinstance(live, float) and live.is_integer():
            live = int(live)
        if live not in (0, 1):
            live = None
        state["live"] = live

        try:
            push_at = float(state.get("live_push_at") or 0)
        except (TypeError, ValueError):
            push_at = 0.0
        if push_at > 1e12:  # 毫秒
            push_at /= 1000.0
        if push_at > time.time() + 600:  # 明显在未来
            push_at = 0.0
        state["live_push_at"] = push_at
        return live

    async def _apply_live_status(
        self,
        sub: dict,
        state: dict,
        status: int,
        *,
        title: str = "",
        cover: str = "",
        online: int = 0,
        room_id: int = 0,
        source: str = "poll",
        live_time: int = 0,
        has_detail: bool = True,
    ) -> None:
        """直播状态机：幂等，WS 与轮询同时触发也只推一次。"""
        uid = sub["uid"]
        lock = self._live_locks.setdefault(uid, asyncio.Lock())
        async with lock:
            prev = self._normalize_live_state(state)
            now_ts = int(time.time())
            gap = max(0, int(self._cfg("live_min_push_gap", 90)))

            if status != prev:
                logger.info(
                    f"[bili_radar] 直播间 {room_id or state.get('room_id')} 状态 "
                    f"{prev}({type(prev).__name__})->{status}（src={source} online={online} "
                    f"live_time={live_time}）"
                )

            if status == 1:
                if prev != 1:
                    # 用 B 站给的开播时间，下播时长才准
                    state["live_start"] = int(live_time or now_ts)
                    state["peak"] = online
                    state["live_src"] = source
                    ok, why = self._live_start_evidence(live_time, online, now_ts, has_detail)
                    if not self._in_quiet():
                        if not ok:
                            logger.info(f"[bili_radar] {uid} 不推开播：{why}")
                        else:
                            tpl = self._cfg("tpl_live_on") or DEFAULT_TPL["live_on"]
                            message = render_tpl(
                                tpl,
                                nick=state.get("name") or uid,
                                uid=uid,
                                title=title,
                                link=f"https://live.bilibili.com/{room_id}",
                                time=fmt_ts(now_ts),
                                kind="直播",
                            )
                            await self._push(
                                sub,
                                message,
                                images=[cover] if cover else [],
                                at_all=self._bool_cfg("at_all_live", False),
                            )
                            state["live_push_at"] = now_ts
                            state["live_notified"] = True
                            logger.info(f"[bili_radar] {uid} 开播提醒已推送（{why}）")
                else:
                    state["peak"] = max(int(state.get("peak") or 0), online)
            elif status == 0 and prev == 1:
                started = int(state.get("live_start") or 0)
                ended = now_ts
                duration = ended - started if started else 0
                peak = int(state.get("peak") or 0)
                state["live_src"] = source
                short = gap > 0 and started > 0 and duration < gap
                if not state.get("live_notified"):
                    logger.info(f"[bili_radar] {uid} 没发过开播提醒，跳过下播提醒")
                elif short:
                    logger.info(
                        f"[bili_radar] {uid} 本次直播仅 {duration} 秒（< {gap}s），不发下播"
                    )
                elif not self._in_quiet():
                    tpl = self._cfg("tpl_live_off") or DEFAULT_TPL["live_off"]
                    if str(tpl).strip() == LEGACY_TPL_LIVE_OFF.strip():
                        # 用户没改过模板，只是配置里存着旧默认值，直接升级成新版
                        tpl = DEFAULT_TPL["live_off"]
                    message = render_tpl(
                        tpl,
                        nick=state.get("name") or uid,
                        uid=uid,
                        title=title,
                        link=f"https://live.bilibili.com/{room_id}",
                        time=fmt_ts(ended),
                        kind="直播",
                        start=fmt_ts(started) if started else "未知",
                        end=fmt_ts(ended),
                        duration=fmt_duration(duration) if started else "未知",
                        peak=f"{peak:,}",
                    )
                    await self._push(sub, message)
                    state["live_push_at"] = ended
                state["live_notified"] = False
                state["live_start"] = 0
                state["peak"] = 0
            state["live"] = status

    # ------------------------------------------------------------------ 直播实时监听

    async def _ensure_watcher(self, room_id: int, uid: str) -> None:
        """登记房间并入连接队列；真正的连接由 _ws_worker 按间隔逐个建立。"""
        self._room_uids.setdefault(room_id, set()).add(uid)
        if room_id in self._watchers or room_id in self._ws_queued:
            return
        if not self._bool_cfg("live_realtime", True):
            return
        if float(self._ws_retry_at.get(room_id) or 0) > time.time():
            return  # 上次失败还没到重试时间
        self._ws_queued.add(room_id)
        self._ws_queue.put_nowait(room_id)

    async def _ws_worker(self) -> None:
        """房间连接之间保留间隔，避免同时握手触发风控。"""
        while not self._stop.is_set():
            try:
                room_id = await asyncio.wait_for(self._ws_queue.get(), timeout=5)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            self._ws_queued.discard(room_id)
            if room_id in self._watchers or self._stop.is_set():
                continue
            if self._client.blocked_for() > 0:
                continue

            interval = float(self._cfg("live_connect_interval", 1.0) or 0.0)
            interval = min(5.0, max(0.0, interval))
            if interval:
                await asyncio.sleep(interval)

            try:
                token, hosts = await ws_mod.fetch_token(self._client, room_id)
            except Exception as e:  # 拿不到 token 就老老实实快轮询
                self._ws_retry_at[room_id] = time.time() + 300
                fallback = max(5, int(self._cfg("live_fallback_interval", 10)))
                logger.info(
                    f"[bili_radar] 直播间 {room_id} 实时监听不可用（{e}），"
                    f"已退回 {fallback} 秒轮询，5 分钟后再试长连接"
                )
                continue

            self._ws_retry_at.pop(room_id, None)
            watcher = ws_mod.DanmakuClient(
                room_id, token, hosts, self._client,
                on_event=lambda status, raw: self._on_ws_event(room_id, status),
            )
            self._watchers[room_id] = watcher
            task = asyncio.create_task(watcher.run())
            self._watcher_tasks.append(task)
            logger.info(f"[bili_radar] 直播间 {room_id} 已开启实时监听")

    async def _on_ws_event(self, room_id: int, status: int) -> None:
        """WS 事件：LIVE 直通（秒级开播）；PREPARING 只当提示，转轮询确认。"""
        subs = {s["uid"]: s for s in self._subscriptions()}
        uids = [uid for uid in self._room_uids.get(room_id, ()) if uid in subs]
        if not uids:
            return

        if status == 0:
            # 开播瞬间 B 站也可能先发 PREPARING，直接推会误报；改为立即触发一次确认探测
            for uid in uids:
                state = self._state.setdefault(uid, {})
                state["live_verify"] = True
                state["next_live_due"] = 0
                state["ws_preparing_at"] = int(time.time())
                state["live_pending"] = None
                state["live_confirm"] = 0
            logger.info(f"[bili_radar] 直播间 {room_id} 收到 PREPARING，转入确认探测")
            return

        try:
            info = await self._client.live_room(room_id)
        except Exception:
            info = {}

        # LIVE 事件也要核对完整接口：说没开播就只当提示，转一次轮询确认
        if int(info.get("live_status") or 0) != 1:
            for uid in uids:
                state = self._state.setdefault(uid, {})
                state["live_verify"] = True
                state["next_live_due"] = 0
                # 不清 pending：复查时若接口追上，还能确认；若一直不一致，冲突逻辑会等
                logger.info(
                    f"[bili_radar] 直播间 {room_id} 收到 LIVE 但 get_info 显示未开播，"
                    "转入确认探测（不直接推送）"
                )
            return

        live_time = self._parse_live_time(info.get("live_time"))
        has_detail = ("live_time" in info) or ("online" in info)
        cover = info.get("system_cover") or info.get("user_cover") or info.get("cover") or ""
        title = (info.get("title") or "").strip()
        online = int(info.get("online") or 0)
        now_ts = time.time()

        for uid in uids:
            sub = subs[uid]
            state = self._state.setdefault(uid, {})
            # 事件来得比动态轮询早时，昵称可能还没补上
            await self._ensure_live_identity(uid, state)
            # 首次观察也只记基线，避免把"连上时已在播"当成开播
            if self._ensure_live_baseline(state, status, live_time, now_ts):
                continue
            # WS 事件是权威的：清掉待确认状态，直接应用
            state["live_pending"] = None
            state["live_confirm"] = 0
            await self._apply_live_status(
                sub, state, status,
                title=title, cover=cover, online=online,
                room_id=room_id, source="ws", live_time=live_time,
                has_detail=has_detail,
            )
        self._save_state()

    # ------------------------------------------------------------------ 推送

    def _screenshot_url(self, link: str) -> str:
        service = str(self._cfg("image_service", "") or "").strip()
        if not service or service.lower() in ("off", "none", "0", "-"):
            return ""
        if service == LEGACY_IMAGE_SERVICE:
            # 原插件用的第三方截图站，机房环境基本连不上，当作没配
            return ""
        if "?" not in service:
            service += "?url="
        return service + quote(link, safe="")

    async def _fetch_image(self, url: str, referer: str = "https://t.bilibili.com/") -> bytes | None:
        if not url:
            return None
        if url.startswith("//"):
            url = "https:" + url
        try:
            return await self._client.fetch_bytes(url, referer=referer)
        except Exception as e:
            logger.debug(f"[bili_radar] 下载图片失败：{e!r}")
            return None

    def _image_footer(self) -> str:
        """页脚自定义文字；旧版默认值视为空（用户没主动改过）。"""
        text = str(self._cfg("image_footer", "") or "").strip()
        if text == "由 bili监控助手 生成":
            return ""
        return text

    async def _ensure_emotes(self, item: dict, text: str) -> tuple[str, dict[str, str]]:
        """补齐表情映射：动态自带节点缺失时，用动态详情再取一次。"""
        base: dict[str, str] = dict(item.get("emotes") or {})
        tokens = list(dict.fromkeys(re.findall(r"\[[^\[\]\n]{1,40}\]", text or "")))
        missing = [token for token in tokens if token not in base]
        if not tokens or not missing:
            return text, base

        dyn_id = str(item.get("id") or "")
        if not dyn_id:
            return text, base

        cached = self._emote_cache.get(dyn_id)
        if cached is None:
            detail: dict = {}
            try:
                detail = await self._client.dynamic_detail(dyn_id)
            except Exception as e:
                logger.debug(f"[bili_radar] 表情补全失败 {dyn_id}: {e!r}")
            parsed = parse_dynamic(detail) if detail else None
            if parsed:
                if len(self._emote_cache) >= 128:
                    self._emote_cache.pop(next(iter(self._emote_cache)))
                self._emote_cache[dyn_id] = parsed
                cached = parsed

        if not cached:
            return text, base

        for token, url in (cached.get("emotes") or {}).items():
            base.setdefault(token, url)
        return text, base

    def _live_poll_seconds(self) -> int:
        """直播对账间隔；旧版默认 120 视为新默认 10。"""
        try:
            value = int(self._cfg("live_poll_interval", 10))
        except (TypeError, ValueError):
            value = 10
        if value == 120:
            return 10
        return max(5, value)

    async def _render_card(self, item: dict, title: str = "", text: str = "") -> bytes | None:
        """本地画一张卡片；不可用（没 Pillow / 没字体）时返回 None。"""
        if not card_mod.available():
            return None
        text = text or str(item.get("text") or "")
        title = title or str(item.get("title") or "")

        urls: list[str] = []
        if item["kind"] in ("video", "audio") and item.get("cover"):
            urls = [item["cover"]]
        else:
            urls = list(item.get("images") or [])[:9]

        pics: list[bytes] = []
        for url in urls:
            data = await self._fetch_image(url)
            if data:
                pics.append(data)
        avatar = await self._fetch_image(item.get("face") or "")
        ts = int(item.get("ts") or 0)
        try:
            time_text = datetime.fromtimestamp(ts).strftime("%Y年%m月%d日 %H:%M") if ts else ""
        except Exception:
            time_text = fmt_ts(ts) if ts else ""

        orig = item.get("orig") or {}
        forward = None
        if item.get("kind") == "forward" and orig:
            forward = {"nick": orig.get("nick") or "", "text": orig.get("text") or ""}

        # 表情包：动态自带节点 → 动态详情补全 → 表情面板
        text, emote_urls = await self._ensure_emotes(item, text)
        for token, url in (await self._emote_map()).items():
            emote_urls.setdefault(token, url)
        emote_bytes: dict[str, bytes] = {}
        tokens = list(dict.fromkeys(re.findall(r"\[[^\[\]\n]{1,40}\]", text)))[:20]
        for token in tokens:
            url = emote_urls.get(token)
            if not url:
                continue
            data = await self._fetch_image(url, referer="https://www.bilibili.com/")
            if not data:
                data = await self._fetch_image(url)
            if data:
                emote_bytes[token] = data
        if tokens and not emote_bytes:
            logger.warning(
                f"[bili_radar] 表情未渲染 dyn={item.get('id')} "
                f"tokens={len(tokens)} mapping={len(emote_urls)}"
            )

        try:
            return card_mod.render_card(
                nick=item.get("nick") or "",
                text=text,
                title=title,
                time_text=time_text,
                link=item["link"],
                kind=KIND_LABEL.get(item["kind"], "动态"),
                avatar=avatar,
                images=pics,
                footer=self._image_footer(),
                vip=bool(item.get("vip")),
                official=int(item.get("official", -1) if item.get("official") is not None else -1),
                forward=forward,
                emotes=emote_bytes,
            )
        except Exception as e:
            logger.warning(f"[bili_radar] 生成卡片失败：{e!r}")
            return None

    async def _emote_map(self) -> dict[str, str]:
        """B 站表情面板（需要 Cookie），12 小时缓存；失败不覆盖旧缓存。"""
        if not str(self._cfg("cookie", "") or "").strip():
            return {}
        now = time.time()
        if self._emotes and now - self._emotes_at < 43200:
            return self._emotes
        try:
            mapping = await self._client.emote_panel()
        except Exception as e:
            logger.debug(f"[bili_radar] 拉取表情面板失败：{e!r}")
            return self._emotes
        if mapping:
            self._emotes = mapping
            self._emotes_at = now
        return self._emotes

    def _in_quiet(self) -> bool:
        return in_quiet_hours(str(self._cfg("quiet_hours", "") or ""))

    async def _push(
        self,
        sub: dict,
        text: str = "",
        images: list[str] | None = None,
        at_all: bool = False,
        png: bytes | None = None,
    ) -> bool:
        """发一条消息。返回是否至少有一个会话发送成功。"""
        images = [u for u in (images or []) if u][:4]
        sessions = [s for s in (sub.get("sessions") or []) if s]
        if not sessions:
            logger.info(f"[bili_radar] {sub['uid']} 有更新，但没有配置推送会话")
            return False

        sender = getattr(self.context, "send_message", None)
        if not callable(sender):
            logger.error(
                "[bili_radar] 当前 AstrBot 没有 Context.send_message，无法主动推送；"
                "请确认 AstrBot 版本 >= 4.0"
            )
            return False

        any_ok = False
        for umo in sessions:
            chain = MessageChain()
            if at_all and "GroupMessage" in umo:
                chain.chain.append(At(qq="all"))
            if text:
                chain.chain.append(Plain(text))
            if png:
                chain.chain.append(image_from_bytes(png, f"bili_card_{int(time.time())}.png"))
            for url in images:
                chain.chain.append(image_component(url))

            has_media = bool(png or images)
            try:
                await sender(umo, chain)
                any_ok = True
            except Exception as e:
                logger.error(f"[bili_radar] 推送 {umo} 失败：{e!r}")
                if has_media and text:
                    # 图片发不出去时，至少把文字发出去
                    try:
                        fallback = MessageChain()
                        fallback.chain.append(Plain(text))
                        await sender(umo, fallback)
                        any_ok = True
                    except Exception as e2:
                        logger.error(f"[bili_radar] 纯文本兜底也失败：{e2!r}")
            await asyncio.sleep(0.4)
        return any_ok

    def _warn_risk(self, uid: str, err: Exception) -> None:
        now = time.time()
        if now - self._last_risk_warn < 1800:
            return
        self._last_risk_warn = now
        wait = int(self._client.blocked_for())
        tip = f"，{wait} 秒后自动重试" if wait else ""
        logger.warning(
            f"[bili_radar] B 站接口风控（UID {uid}: {err}）{tip}。"
            "机房 IP 常见 412：在插件配置里填 cookie（至少 SESSDATA），"
            "或配置 proxy（如 http://user:pass@host:port）后重试。"
        )

    # ------------------------------------------------------------------ 指令（只读）

    def _split_args(self, event: AstrMessageEvent) -> list[str]:
        """定位指令词后面的参数。

        不同唤醒前缀下 message_str 的形态不一样，所以不按位置切，
        而是找到 "bili" 这个词，取它后面的全部。
        """
        tokens = (getattr(event, "message_str", "") or "").strip().split()
        for idx, token in enumerate(tokens):
            if token.lstrip("/").lower() in ("bili", "b站监控", "哔哩监控"):
                return tokens[idx + 1:]
        return tokens

    def _help_text(self) -> str:
        return (
            "B站监控助手（只读指令）\n"
            "/bili list — 查看已订阅的 UP 主\n"
            "/bili info <UID> — 查询 UP 主资料、最新动态、直播状态\n"
            "/bili login — 扫码登录 B 站，自动保存 Cookie\n"
            "/bili id — 查看当前会话 ID（填推送群聊时用）\n\n"
            "订阅关系在插件配置里改，分四个列表：\n"
            "  1. 订阅的 UP 主 UID\n"
            "  2. 直播间号（可留空自动获取，格式 UID:房间号）\n"
            "  3. 默认推送（只在关闭严格隔离时生效）\n"
            "  4. 每个 UP 主的推送群（UID|会话ID，可多行）"
        )

    def _list_text(self) -> str:
        subs = self._subscriptions()
        if not subs:
            return (
                "还没有配置订阅。\n"
                "请到插件配置里填「订阅的 UP 主 UID」和「推送的群聊」，"
                "直播间号可以留空自动获取。"
            )
        lines = [f"已订阅 {len(subs)} 个 UP 主："]
        for idx, sub in enumerate(subs, 1):
            st = self._state.get(sub["uid"]) or {}
            name = st.get("name") or "（未获取）"
            live = "直播中" if int(st.get("live") or 0) == 1 else ""
            checked = fmt_ts(int(st.get("last_check") or 0))
            room = int(sub.get("room_id") or st.get("room_id") or 0)
            room_text = f"房间 {room}" + ("（手填）" if sub.get("room_id") else "") if room else "房间未获取"
            if sub["sessions"]:
                push_text = f"推送 {len(sub['sessions'])} 个群"
                push_text += "（专属）" if sub.get("own_targets") else "（默认）"
            else:
                push_text = "无推送目标"
            lines.append(
                f"{idx}. {name}（UID {sub['uid']}）"
                f" {room_text} · {push_text} · 上次检查 {checked}"
                + (f" · {live}" if live else "")
            )
            if not sub["sessions"]:
                lines.append("   ⚠️ 这个 UP 主没有推送群，只会监控不会推送（仪表盘里单独配）")
        return "\n".join(lines)

    async def _info_text(self, uid: str) -> str:
        lines: list[str] = []
        try:
            info = await self._client.user_info(uid)
            name = info.get("name") or ""
            lines.append(f"【{name or uid}】UID {uid}")
            if info.get("sign"):
                lines.append(f"签名：{str(info['sign'])[:80]}")
        except BiliRiskError as e:
            return f"查询 {uid} 被风控了（{e}）。请在插件配置里填 Cookie 后重试。"
        except BiliError as e:
            return f"查询 {uid} 失败：{e}"

        try:
            fans = await self._client.follower_count(uid)
            lines.append(f"粉丝数：{fans:,}")
        except BiliError:
            pass

        try:
            data = await self._client.dynamics(uid)
            parsed = [p for p in (parse_dynamic(i) for i in (data.get("items") or [])) if p]
            latest = max(parsed, key=lambda x: x["ts"]) if parsed else None
            if latest:
                text = (latest["text"] or latest["title"] or "").replace("\n", " ")[:80]
                lines.append(
                    f"最新{KIND_LABEL.get(latest['kind'], '动态')}：{fmt_ts(latest['ts'])} {text}"
                )
                lines.append(latest["link"])
            else:
                lines.append("最近没有动态")
        except BiliRiskError as e:
            lines.append(f"动态查询被风控（{e}）")
        except BiliError as e:
            lines.append(f"动态查询失败：{e}")

        try:
            room_id = await self._client.live_room_id(uid)
            if room_id:
                room = await self._client.live_room(room_id)
                status = int(room.get("live_status") or 0)
                if status == 1:
                    lines.append(f"直播间：直播中 · {room.get('title') or ''}")
                else:
                    lines.append("直播间：未开播")
                lines.append(f"https://live.bilibili.com/{room_id}")
        except BiliError:
            pass

        return "\n".join(lines)

    @filter.command("bili")
    async def bili(self, event: AstrMessageEvent):
        if not self._bool_cfg("enable_commands", True):
            return
        # 兜底：万一宿主没有调用 initialize()，靠第一条指令把循环拉起来
        if self._bool_cfg("enable", True) and not self._running():
            try:
                await self.initialize()
            except Exception as e:
                logger.warning(f"[bili_radar] 启动后台任务失败：{e!r}")

        args = self._split_args(event)
        sub = (args[0].lower() if args else "help")

        if sub in ("help", "帮助", "?", "-h", "--help"):
            yield event.plain_result(self._help_text())
            return

        if sub in ("list", "列表", "ls"):
            yield event.plain_result(self._list_text())
            return

        if sub in ("id", "会话", "umo"):
            try:
                umo = event.unified_msg_origin
            except Exception:
                umo = ""
            yield event.plain_result(f"当前会话 ID：\n{umo}\n\n把它填到订阅那一行的推送会话里即可。")
            return

        if sub in ("login", "登录", "扫码"):
            if not self._can_login(event):
                yield event.plain_result(
                    "只有管理员可以触发扫码登录（配置项 admin_only_login）。\n"
                    "因为扫码会把机器人绑定到扫码人的 B 站账号上，默认只让管理员操作。"
                )
                return
            try:
                data = await self._qr_start()
            except BiliError as e:
                yield event.plain_result(f"生成二维码失败：{e}")
                return
            png = qr_mod.make_png(data["url"])
            components: list[Any] = [Plain(
                "请用「你希望机器人使用的」B 站账号扫码（建议小号，别用主号）。\n"
                "谁扫这个码，机器人以后就以谁的身份读取 B 站公开接口。\n"
                "扫码仅用于获取 Cookie，不会发布、点赞、关注或修改任何内容；"
                "随时可在 B 站「登录设备管理」里移除。3 分钟内有效。"
            )]
            if png:
                components.append(image_from_bytes(png))
            else:
                components.append(
                    Plain(f"二维码组件不可用（缺 qrcode 依赖），请手动打开链接：\n{data['url']}")
                )
            try:
                umo = event.unified_msg_origin
            except Exception:
                umo = ""
            if umo:
                asyncio.create_task(self._login_watch(umo, data["key"]))
            yield event.chain_result(components)
            return

        if sub in ("info", "查询", "查"):
            if len(args) < 2:
                yield event.plain_result("用法：/bili info <UID>")
                return
            uid = re.sub(r"[^0-9]", "", args[1])
            if not uid:
                yield event.plain_result("UID 只能是数字，比如 /bili info 208259")
                return
            text = await self._info_text(uid)
            yield event.plain_result(text)
            return

        yield event.plain_result(self._help_text())

    # ------------------------------------------------------------------ 扫码登录

    async def _refresh_account(self, force: bool = False) -> dict:
        """查一下当前 Cookie 是**谁的**账号，结果缓存 10 分钟。"""
        now = time.time()
        if not force and self._account.get("ts") and now - self._account["ts"] < 600:
            return self._account
        if not str(self._cfg("cookie", "") or "").strip():
            self._account = {
                "logged_in": False, "name": "", "mid": "", "face": "", "ts": int(now),
            }
            return self._account
        try:
            info = await self._client.nav_info()
            self._account = {
                "logged_in": bool(info.get("is_login")),
                "name": info.get("name") or "",
                "mid": str(info.get("mid") or ""),
                "face": info.get("face") or "",
                "ts": int(now),
            }
        except (BiliError, BiliRiskError) as e:
            logger.debug(f"[bili_radar] 查询登录账号失败：{e}")
            self._account = {**self._account, "ts": int(now)}
        return self._account

    def _can_login(self, event: AstrMessageEvent) -> bool:
        """扫码登录会把机器人绑到扫码人的账号上，默认只允许管理员触发。"""
        if not self._bool_cfg("admin_only_login", True):
            return True
        checker = getattr(event, "is_admin", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        return True  # 平台没有管理员概念时放行，否则谁也登不了

    async def _qr_start(self) -> dict:
        """生成登录二维码，返回 {key, url, image}。"""
        data = await self._client.qr_login_generate()
        key = data.get("key") or ""
        url = data.get("url") or ""
        if not key or not url:
            raise BiliError("B 站没有返回二维码（接口可能改版了）")
        self._pending_login = {"key": key, "url": url, "created": int(time.time())}
        image = qr_mod.data_uri(url)
        return {"key": key, "url": url, "image": image, "qr_available": bool(image)}

    async def _qr_poll(self, key: str) -> dict:
        result = await self._client.qr_login_poll(key)
        raw_status = result.get("status")
        status = int(raw_status) if raw_status is not None else -1
        out = {"status": status, "message": result.get("message") or "", "cookie_set": False}
        if status == 0:
            cookies = result.get("cookies") or {}
            if cookies:
                await self._save_login_cookies(cookies)
                out["cookie_set"] = True
                out["cookie_names"] = sorted(cookies)
                out["account"] = {
                    "name": self._account.get("name") or "",
                    "mid": self._account.get("mid") or "",
                }
            self._pending_login = None
        elif status == 86038:
            self._pending_login = None
        return out

    async def _save_login_cookies(self, cookies: dict) -> None:
        order = ["SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"]
        parts = [f"{name}={cookies[name]}" for name in order if name in cookies]
        for name, value in cookies.items():
            if name not in order:
                parts.append(f"{name}={value}")
        if not parts:
            return
        self.conf["cookie"] = "; ".join(parts)
        await self._persist_config()
        await self._client.close()
        self._client = BiliClient(
            self._cfg("cookie", ""),
            self._cfg("proxy", ""),
            int(self._cfg("risk_cooldown", 300)),
        )
        self._account = {"logged_in": False, "name": "", "mid": "", "face": "", "ts": 0}
        await self._refresh_account(force=True)
        who = self._account.get("name") or "未知账号"
        mid = self._account.get("mid") or "?"
        logger.info(f"[bili_radar] 扫码登录成功，已绑定账号 {who}（UID {mid}），Cookie 已保存")

    async def api_env(self):
        """仪表盘：检测 Pillow / 中文字体 / emoji 字体以及安装状态。"""
        try:
            return json_response(self._env_payload())
        except Exception as e:
            return error_response(f"环境检测失败：{e!r}")

    async def api_env_install(self):
        """仪表盘：异步安装缺失依赖（仅 Linux）。"""
        if not env_setup.is_linux():
            return error_response("仅 Linux 支持自动安装依赖；Windows 请手动安装字体和 Pillow。")
        if self._env_state["installing"]:
            return json_response({"ok": True, "started": False, "message": "正在安装中"})
        info = env_setup.detect()
        if not info["missing"]:
            return json_response({"ok": True, "started": False, "message": "依赖齐全", "env": info})
        if not info["can_install"]:
            return json_response({
                "ok": False,
                "started": False,
                "message": info["hint"] or "当前环境无法自动安装",
                "env": info,
            })
        self._env_install_task = asyncio.create_task(self._env_run(info["missing"]))
        return json_response({"ok": True, "started": True, "env": info})

    async def api_test_image(self):
        """仪表盘自检：渲染一张示例卡片，确认图片模式真的能用。"""
        if not card_mod.available():
            return error_response(
                "本地渲染不可用：没装 Pillow，或系统里找不到中文字体。"
                "插件会自动退回文字推送；装上 pillow 并重启后可恢复。"
            )
        item = {
            "uid": "test",
            "nick": "B站监控助手",
            "face": self._account.get("face") or "",
            "ts": int(time.time()),
            "kind": "dynamic",
            "text": "文字：示例文字\n"
                    "Emoji：😀🎉\n"
                    "表情包：[微笑][保佑]（测试模式回退文本，实际效果请自行判断）\n"
                    "说明：该图片仅测试，不推送任何群聊",
            "title": "",
            "images": [],
            "cover": "",
            "link": "https://t.bilibili.com/123456789",
        }
        png = await self._render_card(item, title=item["title"], text=item["text"])
        if not png:
            return error_response("渲染失败，详情看插件日志")
        return json_response(
            {
                "ok": True,
                "size": len(png),
                "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
                "fonts": card_mod.font_paths(),
                "emoji_ok": card_mod.has_emoji_font(),
                "hint": ""
                if card_mod.has_emoji_font()
                else "未找到彩色 emoji 字体，emoji 会被省略；安装 fonts-noto-color-emoji 后重启即可。",
            }
        )

    async def api_login_qr(self):
        try:
            return json_response(await self._qr_start())
        except BiliError as e:
            return error_response(f"生成二维码失败：{e}")

    async def api_login_poll(self):
        payload = await web_request.json(default={}) if web_request else {}
        key = str((payload or {}).get("key") or "").strip()
        if not key and self._pending_login:
            key = str(self._pending_login.get("key") or "")
        if not key:
            return error_response("缺少 qrcode_key，请重新生成二维码")
        try:
            out = await self._qr_poll(key)
        except BiliError as e:
            return error_response(f"查询扫码状态失败：{e}")
        if out.get("cookie_set"):
            out["overview"] = self._overview_payload()
        return json_response(out)

    async def _login_watch(self, umo: str, key: str) -> None:
        """聊天里发起扫码后，后台盯 3 分钟。"""
        deadline = time.time() + 180
        while time.time() < deadline:
            await asyncio.sleep(2)
            try:
                out = await self._qr_poll(key)
            except Exception:
                continue
            status = out.get("status")
            if status == 0:
                account = out.get("account") or {}
                who = account.get("name") or "未知账号"
                mid = account.get("mid") or "?"
                await self._send_text(
                    umo,
                    f"B 站登录成功，已绑定账号 {who}（UID {mid}），Cookie 已保存 ✅\n"
                    "（仅用于读取公开接口，不会对你的账号做任何写操作）",
                )
                return
            if status == 86038:
                await self._send_text(umo, "二维码已过期，请重新发送 /bili login")
                return

    async def _send_text(self, umo: str, text: str) -> None:
        sender = getattr(self.context, "send_message", None)
        if not callable(sender):
            return
        try:
            chain = MessageChain()
            chain.chain.append(Plain(text))
            await sender(umo, chain)
        except Exception as e:
            logger.warning(f"[bili_radar] 发送登录结果失败：{e!r}")

    # ------------------------------------------------------------------ 仪表盘 Web API
    # 页面在 views/dashboard/index.html，通过 window.AstrBotPluginView 调这些接口。

    def _register_web_apis(self) -> None:
        register = getattr(self.context, "register_web_api", None)
        if not callable(register) or json_response is None:
            logger.info(
                "[bili_radar] 当前 AstrBot 不支持插件页面 API，仪表盘不可用"
                "（配置仍然可以在插件配置里改）"
            )
            return
        routes = [
            ("overview", self.api_overview, ["GET"], "B站监控：概览与订阅状态"),
            ("config", self.api_save_config, ["POST"], "B站监控：保存订阅配置"),
            ("check", self.api_check_now, ["POST"], "B站监控：立即检查一次"),
            ("test-push", self.api_test_push, ["POST"], "B站监控：发送测试推送"),
            ("login/qr", self.api_login_qr, ["POST"], "B站监控：生成登录二维码"),
            ("login/poll", self.api_login_poll, ["POST"], "B站监控：查询扫码状态"),
            ("test-image", self.api_test_image, ["POST"], "B站监控：图片模式自检"),
            ("env", self.api_env, ["GET"], "B站监控：运行环境检测"),
            ("env-install", self.api_env_install, ["POST"], "B站监控：自动安装渲染依赖"),
        ]
        for suffix, handler, methods, desc in routes:
            try:
                register(f"/{PLUGIN_DIR_NAME}/{suffix}", handler, methods, desc)
            except Exception as e:
                logger.warning(f"[bili_radar] 注册仪表盘接口 /{suffix} 失败：{e!r}")

    def _is_realtime(self, room_id: Any) -> bool:
        try:
            room = int(room_id or 0)
        except (TypeError, ValueError):
            return False
        watcher = self._watchers.get(room)
        return bool(watcher is not None and getattr(watcher, "connected", False))

    def _overview_payload(self) -> dict:
        subs = self._subscriptions()
        items = []
        for sub in subs:
            st = self._state.get(sub["uid"]) or {}
            manual_room = int(sub.get("room_id") or 0)
            items.append(
                {
                    "uid": sub["uid"],
                    "name": st.get("name") or "",
                    "face": st.get("face") or "",
                    "room_id": manual_room or int(st.get("room_id") or 0),
                    "room_manual": bool(manual_room),
                    "live": int(st.get("live") or 0),
                    "live_start": int(st.get("live_start") or 0),
                    "peak": int(st.get("peak") or 0),
                    "last_check": int(st.get("last_check") or 0),
                    "seen": len(st.get("seen") or []),
                    "sessions": list(sub.get("sessions") or []),
                    "own_targets": bool(sub.get("own_targets")),
                    "realtime": self._is_realtime(st.get("room_id") or sub.get("room_id")),
                    "live_src": st.get("live_src") or "",
                }
            )
        connected = sum(1 for w in self._watchers.values() if getattr(w, "connected", False))
        return {
            "running": self._running(),
            "realtime": {
                "enabled": self._bool_cfg("live_realtime", True),
                "connected": connected,
                "total": len(self._watchers),
            },
            "config": {
                "enable": self._bool_cfg("enable", True),
                "check_interval": int(self._cfg("check_interval", 30)),
                "idle_interval": int(self._cfg("idle_interval", 120)),
                "dynamic_max_age_hours": int(self._cfg("dynamic_max_age_hours", 24)),
                "dynamic_feed": self._feed_enabled(),
                "dynamic_feed_interval": int(self._cfg("dynamic_feed_interval", 10)),
                "live_poll_interval": self._live_poll_seconds(),
                "live_fallback_interval": int(self._cfg("live_fallback_interval", 10)),
                "live_confirm_times": int(self._cfg("live_confirm_times", 2)),
                "live_min_push_gap": int(self._cfg("live_min_push_gap", 90)),
                "live_confirm_timeout": int(self._cfg("live_confirm_timeout", 120)),
                "name_refresh_hours": int(self._cfg("name_refresh_hours", 6)),
                "live_start_grace": int(self._cfg("live_start_grace", 0)),
                "live_realtime": self._bool_cfg("live_realtime", True),
                "quiet_hours": str(self._cfg("quiet_hours", "") or ""),
                "image_mode": self._bool_cfg("image_mode", True),
                "image_footer": self._image_footer(),
                "auto_install_deps": self._bool_cfg("auto_install_deps", True),
                "notify_live": self._bool_cfg("notify_live", True),
                "notify_dynamic": self._bool_cfg("notify_dynamic", True),
                "cookie_set": bool(str(self._cfg("cookie", "") or "").strip()),
                "proxy_set": bool(str(self._cfg("proxy", "") or "").strip()),
                "admin_only_login": self._bool_cfg("admin_only_login", True),
                "account": {
                    "logged_in": bool(self._account.get("logged_in")),
                    "name": self._account.get("name") or "",
                    "mid": self._account.get("mid") or "",
                    "face": self._account.get("face") or "",
                },
                "uids": [sub["uid"] for sub in subs],
                "room_overrides": [
                    f"{sub['uid']}:{int(sub['room_id'])}"
                    for sub in subs
                    if int(sub.get("room_id") or 0)
                ],
                "push_targets": self._targets(),
                "strict_isolation": self._bool_cfg("strict_isolation", True),
                "routes": [
                    f"{uid}|{target}"
                    for uid, targets in self._routes().items()
                    for target in targets
                ],
            },
            "items": items,
            "updated_at": int(time.time()),
        }

    async def api_overview(self):
        await self._refresh_account()
        return json_response(self._overview_payload())

    async def api_save_config(self):
        payload = await web_request.json(default={}) if web_request else {}
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象")

        # UID 列表
        if "uids" in payload:
            uids = []
            for raw in payload.get("uids") or []:
                uid = re.sub(r"[^0-9]", "", str(raw))
                if uid and uid not in uids:
                    uids.append(uid)
            self.conf["uids"] = uids

        # 推送会话
        if "push_targets" in payload:
            targets = []
            for raw in payload.get("push_targets") or []:
                target = str(raw).strip()
                if target and target not in targets:
                    targets.append(target)
            self.conf["push_targets"] = targets

        # 每个 UP 主自己的推送群（格式 946974|aiocqhttp:GroupMessage:123）
        if "routes" in payload:
            routes: list[str] = []
            for raw in payload.get("routes") or []:
                item = str(raw).strip()
                if "|" in item:
                    uid_part, _, target = item.partition("|")
                else:
                    m = re.match(r"^\s*(\d+)\s*[:：]\s*(.+)$", item)
                    if not m:
                        continue
                    uid_part, target = m.group(1), m.group(2)
                uid = re.sub(r"[^0-9]", "", uid_part)
                target = target.strip()
                if not uid or not target:
                    continue
                line = f"{uid}|{target}"
                if line not in routes:
                    routes.append(line)
            self.conf["routes"] = routes

        if "strict_isolation" in payload:
            self.conf["strict_isolation"] = bool(payload["strict_isolation"])

        # 直播间号覆盖
        if "room_overrides" in payload:
            rooms = []
            for raw in payload.get("room_overrides") or []:
                item = str(raw).strip()
                m = re.match(r"^(\d+)\s*[:：=]\s*(\d+)$", item)
                if m and int(m.group(2)) > 0:
                    rooms.append(f"{m.group(1)}:{int(m.group(2))}")
            self.conf["room_overrides"] = rooms

        # 开关与数值
        for key in ("enable", "image_mode", "notify_live", "notify_dynamic", "auto_install_deps"):
            if key in payload:
                self.conf[key] = bool(payload[key])
        if "image_footer" in payload:
            footer = str(payload["image_footer"] or "").strip()[:120]
            if footer == "由 bili监控助手 生成":
                footer = ""
            self.conf["image_footer"] = footer
        if "check_interval" in payload:
            try:
                self.conf["check_interval"] = max(10, int(payload["check_interval"]))
            except (TypeError, ValueError):
                return error_response("check_interval 必须是整数")
        if "idle_interval" in payload:
            try:
                self.conf["idle_interval"] = max(30, int(payload["idle_interval"]))
            except (TypeError, ValueError):
                return error_response("idle_interval 必须是整数")
        if "dynamic_max_age_hours" in payload:
            try:
                self.conf["dynamic_max_age_hours"] = max(0, min(720, int(payload["dynamic_max_age_hours"])))
            except (TypeError, ValueError):
                return error_response("dynamic_max_age_hours 必须是整数")
        if "live_poll_interval" in payload:
            try:
                self.conf["live_poll_interval"] = max(5, int(payload["live_poll_interval"]))
            except (TypeError, ValueError):
                return error_response("live_poll_interval 必须是整数")
        if "live_fallback_interval" in payload:
            try:
                self.conf["live_fallback_interval"] = max(5, int(payload["live_fallback_interval"]))
            except (TypeError, ValueError):
                return error_response("live_fallback_interval 必须是整数")
        if "live_confirm_times" in payload:
            try:
                self.conf["live_confirm_times"] = max(1, min(5, int(payload["live_confirm_times"])))
            except (TypeError, ValueError):
                return error_response("live_confirm_times 必须是整数")
        if "live_min_push_gap" in payload:
            try:
                self.conf["live_min_push_gap"] = max(0, min(600, int(payload["live_min_push_gap"])))
            except (TypeError, ValueError):
                return error_response("live_min_push_gap 必须是整数")
        if "live_start_grace" in payload:
            try:
                self.conf["live_start_grace"] = max(0, min(3600, int(payload["live_start_grace"])))
            except (TypeError, ValueError):
                return error_response("live_start_grace 必须是整数")
        if "live_confirm_timeout" in payload:
            try:
                self.conf["live_confirm_timeout"] = max(30, min(600, int(payload["live_confirm_timeout"])))
            except (TypeError, ValueError):
                return error_response("live_confirm_timeout 必须是整数")
        if "name_refresh_hours" in payload:
            try:
                self.conf["name_refresh_hours"] = max(0, min(168, int(payload["name_refresh_hours"])))
            except (TypeError, ValueError):
                return error_response("name_refresh_hours 必须是整数")
        if "dynamic_feed" in payload:
            self.conf["dynamic_feed"] = bool(payload["dynamic_feed"])
        if "dynamic_feed_interval" in payload:
            try:
                self.conf["dynamic_feed_interval"] = max(10, min(120, int(payload["dynamic_feed_interval"])))
            except (TypeError, ValueError):
                return error_response("dynamic_feed_interval 必须是整数")
        if "live_realtime" in payload:
            self.conf["live_realtime"] = bool(payload["live_realtime"])
            await self._stop_watchers()

        # 间隔变了就让所有 UID 立刻按新间隔重新排期
        if {"check_interval", "idle_interval"} & set(payload):
            for state in self._state.values():
                state["next_due"] = 0
        if {"live_poll_interval", "live_fallback_interval", "live_realtime",
                "live_confirm_times"} & set(payload):
            for state in self._state.values():
                state["next_live_due"] = 0
                state["live_pending"] = None
                state["live_confirm"] = 0

        if "quiet_hours" in payload:
            quiet = str(payload["quiet_hours"] or "").strip()
            if quiet and not re.match(r"^\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}$", quiet):
                return error_response("勿扰时段格式应为 23:30-07:30")
            self.conf["quiet_hours"] = quiet
        # Cookie / 代理只写入不读出
        rebuild = False
        cookie = str(payload.get("cookie") or "").strip()
        if cookie:
            self.conf["cookie"] = cookie
            rebuild = True
        proxy = str(payload.get("proxy") or "").strip()
        if proxy:
            self.conf["proxy"] = proxy
            rebuild = True
        if rebuild:
            await self._client.close()
            self._client = BiliClient(
                self._cfg("cookie", ""),
                self._cfg("proxy", ""),
                int(self._cfg("risk_cooldown", 300)),
            )
            logger.info("[bili_radar] Cookie/代理已更新，接口客户端已重建")

        await self._persist_config()
        # 启停开关变化时重启轮询协程
        if "enable" in payload:
            await self._stop_loop()
            if self._bool_cfg("enable", True):
                await self.initialize()
        logger.info("[bili_radar] 仪表盘保存了配置")
        return json_response({"ok": True, "overview": self._overview_payload()})

    async def _stop_loop(self) -> None:
        """只停轮询协程，不动客户端和状态（保存配置后重启用）。"""
        self._stop.set()
        for task in (self._task, self._live_task, self._feed_task, self._ws_worker_task, self._env_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._task = None
        self._live_task = None
        self._feed_task = None
        self._ws_worker_task = None
        self._env_task = None

    async def api_check_now(self):
        payload = await web_request.json(default={}) if web_request else {}
        only = ""
        if isinstance(payload, dict):
            only = re.sub(r"[^0-9]", "", str(payload.get("uid") or ""))
        subs = self._subscriptions()
        if only:
            subs = [s for s in subs if s["uid"] == only]
        if not subs:
            return error_response("没有可检查的订阅（先添加 UP 主 UID）")

        results = []
        for sub in subs:
            uid = sub["uid"]
            before = len((self._state.get(uid) or {}).get("seen") or [])
            try:
                await self._check_uid(sub)
                after = len((self._state.get(uid) or {}).get("seen") or [])
                results.append({"uid": uid, "ok": True, "new": max(0, after - before)})
            except Exception as e:
                results.append({"uid": uid, "ok": False, "error": str(e)})
        self._save_state()
        return json_response({"ok": True, "results": results, "overview": self._overview_payload()})

    async def api_test_push(self):
        payload = await web_request.json(default={}) if web_request else {}
        text = str((payload or {}).get("text") or "").strip()
        if not text:
            text = "【B站监控助手】这是一条测试消息，收到说明推送链路是通的。"
        targets = list(self._targets())
        for group in self._routes().values():
            for target in group:
                if target not in targets:
                    targets.append(target)
        if not targets:
            return error_response("还没有配置推送群聊")
        await self._push({"uid": "test", "sessions": targets}, text)
        return json_response({"ok": True, "sent": len(targets)})

    async def _persist_config(self) -> None:
        saver = getattr(self.conf, "save_config", None)
        if callable(saver):
            try:
                result = saver()
                if inspect.isawaitable(result):
                    await result
                return
            except Exception as e:
                logger.warning(f"[bili_radar] save_config 失败，改为直接写文件：{e!r}")
        try:
            path = os.path.join(
                get_astrbot_data_path(), "config", f"{PLUGIN_DIR_NAME}_config.json"
            )
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self.conf or {}), f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"[bili_radar] 写配置文件失败：{e!r}")
