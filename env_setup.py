"""运行环境检测 + 依赖自动安装（仅 Linux 生效）。

插件推荐跑在 Linux 上的 AstrBot（通常是 Docker 容器）里：
    * 容器有自己的文件系统，宿主机装的字体容器里看不到；
    * 所以这里在容器内检测 Pillow / 中文字体 / 彩色 emoji 字体，
      缺了就用固定白名单命令装（apt-get / dnf / yum / apk / pacman）。
    * Windows / macOS 只检测、不安装。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from typing import Any, Awaitable, Callable, Optional

Runner = Callable[[list[str], int], Awaitable[tuple[int, str]]]

PM_INSTALL: dict[str, list[str]] = {
    "apt-get": [
        "apt-get", "install", "-y", "--no-install-recommends",
        "fonts-noto-cjk", "fonts-noto-color-emoji",
    ],
    "dnf": ["dnf", "install", "-y", "google-noto-sans-cjk-fonts", "google-noto-emoji-color-fonts"],
    "yum": ["yum", "install", "-y", "google-noto-sans-cjk-fonts", "google-noto-emoji-color-fonts"],
    "apk": ["apk", "add", "--no-cache", "font-noto-cjk", "font-noto-emoji"],
    "pacman": ["pacman", "-S", "--noconfirm", "--needed", "noto-fonts-cjk", "noto-fonts-emoji"],
}

PM_HINT = {
    "apt-get": "sudo apt update && sudo apt install -y fonts-noto-cjk fonts-noto-color-emoji",
    "dnf": "sudo dnf install -y google-noto-sans-cjk-fonts google-noto-emoji-color-fonts",
    "yum": "sudo yum install -y google-noto-sans-cjk-fonts google-noto-emoji-color-fonts",
    "apk": "sudo apk add font-noto-cjk font-noto-emoji",
    "pacman": "sudo pacman -S --needed noto-fonts-cjk noto-fonts-emoji",
}

_sudo_checked: Optional[bool] = None


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_root() -> bool:
    try:
        return os.geteuid() == 0
    except AttributeError:  # Windows
        return False


def in_container() -> bool:
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup", "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        return any(key in text for key in ("docker", "kubepods", "containerd", "podman"))
    except Exception:
        return False


def detect_pm() -> Optional[str]:
    for pm in ("apt-get", "dnf", "yum", "apk", "pacman"):
        if shutil.which(pm):
            return pm
    return None


def sudo_ok() -> bool:
    global _sudo_checked
    if _sudo_checked is not None:
        return _sudo_checked
    if is_root() or not shutil.which("sudo"):
        _sudo_checked = False
        return False
    try:
        import subprocess

        proc = subprocess.run(
            ["sudo", "-n", "true"], capture_output=True, timeout=5, check=False
        )
        _sudo_checked = proc.returncode == 0
    except Exception:
        _sudo_checked = False
    return _sudo_checked


def _pillow_version() -> str:
    try:
        import PIL

        return str(getattr(PIL, "__version__", "") or "")
    except Exception:
        return ""


def detect() -> dict[str, Any]:
    """检测插件运行环境；返回结构给仪表盘 / 启动自检用。"""
    from . import render

    try:
        paths = render.font_paths()
    except Exception:
        paths = {"regular": "", "emoji": "", "emoji_loadable": False}
    pillow = _pillow_version()
    missing: list[str] = []
    if not pillow:
        missing.append("pillow")
    if not paths.get("regular"):
        missing.append("cjk")
    if not paths.get("emoji_loadable"):
        missing.append("emoji")

    linux = is_linux()
    pm = detect_pm() if linux else None
    root = is_root()
    sudo = (not root and linux and sudo_ok()) if linux else False
    can_install = bool(linux and pm and (root or sudo) and missing)

    if not linux:
        hint = "" if not missing else "当前不是 Linux 环境，不自动安装依赖；请手动安装字体/Pillow。"
    elif not missing:
        hint = ""
    elif not pm:
        hint = "Linux 下没找到 apt-get/dnf/apk/pacman，请手动安装字体。"
    elif not (root or sudo):
        hint = "当前进程没有 root 权限，无法自动装系统包；请用 root 运行容器或手动安装。"
    else:
        hint = ""

    return {
        "platform": sys.platform,
        "linux": linux,
        "container": in_container(),
        "pm": pm,
        "root": root,
        "sudo": sudo,
        "pillow": pillow,
        "fonts": paths,
        "missing": missing,
        "auto_install_supported": linux,
        "can_install": can_install,
        "hint": hint,
    }


def manual_commands(missing: list[str]) -> list[str]:
    """给用户复制的手动命令。"""
    commands: list[str] = []
    if not is_linux():
        if "pillow" in missing:
            commands.append(f"{sys.executable} -m pip install pillow")
        commands.append("Windows/macOS 不自动安装字体；推荐把 AstrBot 部署到 Linux 容器")
        return commands
    pm = detect_pm() if is_linux() else None
    need_fonts = any(item in ("cjk", "emoji") for item in missing)
    if need_fonts:
        if pm in PM_HINT:
            commands.append(PM_HINT[pm])
        else:
            commands.append("apt install -y fonts-noto-cjk fonts-noto-color-emoji  # 按你的发行版调整")
        commands.append("sudo fc-cache -fv")
    if "pillow" in missing:
        commands.append(f"{sys.executable} -m pip install pillow")
    return commands


async def _default_runner(cmd: list[str], timeout: int) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return 124, f"timeout after {timeout}s"
    return proc.returncode or 0, (out or b"").decode("utf-8", "replace")[-2000:]


async def _run_step(
    label: str,
    cmd: list[str],
    runner: Runner,
    timeout: int,
    on_step,
) -> dict[str, Any]:
    if on_step:
        try:
            on_step({"label": label, "cmd": cmd})
        except Exception:
            pass
    started = time.time()
    try:
        rc, out = await runner(cmd, timeout)
    except Exception as e:  # 子进程都起不来
        rc, out = -1, repr(e)
    step = {
        "label": label,
        "cmd": cmd,
        "rc": rc,
        "ok": rc == 0,
        "out": out[-2000:],
        "seconds": round(time.time() - started, 2),
    }
    if on_step:
        try:
            on_step(step)
        except Exception:
            pass
    return step


async def install(
    missing: list[str],
    *,
    runner: Optional[Runner] = None,
    on_step: Optional[Callable[[dict], None]] = None,
) -> dict[str, Any]:
    """按缺失项安装依赖；仅 Linux。返回步骤日志、安装后的检测结果和手动命令。"""
    runner = runner or _default_runner
    if not is_linux():
        return {
            "ok": False,
            "supported": False,
            "reason": "仅 Linux 支持自动安装依赖；Windows/macOS 请手动处理。",
            "steps": [],
            "after": detect(),
            "manual": manual_commands(missing),
        }

    missing = [item for item in missing if item in ("pillow", "cjk", "emoji")]
    if not missing:
        return {"ok": True, "supported": True, "reason": "", "steps": [], "after": detect(), "manual": []}

    pm = detect_pm()
    if not pm:
        return {
            "ok": False,
            "supported": True,
            "reason": "没找到可用的包管理器（apt-get/dnf/apk/pacman）。",
            "steps": [],
            "after": detect(),
            "manual": manual_commands(missing),
        }

    prefix: list[str] = []
    if not is_root():
        if not sudo_ok():
            return {
                "ok": False,
                "supported": True,
                "reason": "当前进程没有 root 权限，且 sudo 不可用。",
                "steps": [],
                "after": detect(),
                "manual": manual_commands(missing),
            }
        prefix = ["sudo", "-n"]

    steps: list[dict[str, Any]] = []
    need_fonts = any(item in ("cjk", "emoji") for item in missing)
    if need_fonts:
        cmd = prefix + PM_INSTALL[pm]
        step = await _run_step("安装中文字体/emoji 字体", cmd, runner, 600, on_step)
        steps.append(step)
        if not step["ok"] and pm == "apt-get":
            update = await _run_step("apt-get update", prefix + ["apt-get", "update"], runner, 600, on_step)
            steps.append(update)
            retry = await _run_step("重试安装字体", cmd, runner, 600, on_step)
            steps.append(retry)
        if shutil.which("fc-cache"):
            steps.append(
                await _run_step("刷新字体缓存", prefix + ["fc-cache", "-fv"], runner, 120, on_step)
            )

    if "pillow" in missing:
        steps.append(
            await _run_step(
                "安装 Pillow",
                [sys.executable, "-m", "pip", "install", "pillow"],
                runner,
                600,
                on_step,
            )
        )

    try:
        from . import render

        render.refresh_fonts()
    except Exception:
        pass

    after = detect()
    ok = not after["missing"]
    reason = "" if ok else "安装命令执行了，但仍缺少：" + "、".join(after["missing"])
    return {
        "ok": ok,
        "supported": True,
        "reason": reason,
        "steps": steps,
        "after": after,
        "manual": manual_commands(after["missing"]) if not ok else [],
    }
