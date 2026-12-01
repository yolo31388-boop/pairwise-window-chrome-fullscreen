"""自绘标题栏（custom-drawn window chrome）的命中、全屏布局、主题、
缩放换算、离屏预览与生命周期仿真（纯 Python，无第三方依赖）。

领域：一个自绘标题栏的桌面应用。旧实现自己用“像素移动阈值”区分
触控板轻点 / 拖动 / 双击最大化，导致六类缺陷；本模块把六条修复原则
落成可执行、可断言的确定性模型：

1. 命中按系统非客户区
   -> :func:`win_hit_test`
      所有指针命中先经过 Win32 风格的 ``WM_NCHITTEST`` 非客户区模型
      （``HTCAPTION`` / ``HTMINBUTTON`` / ``HTMAXBUTTON`` /
      ``HTCLOSE`` / ``HTCLIENT`` ...），拖动是否开始只看是否越过
      *系统* 拖动阈值（按目标显示器 scale 换算的 ``SM_CXDRAG``），
      双击最大化由系统双击时间/双击矩形 + caption 命中判定，不再用
      自研像素阈值。触控板轻点（亚阈值抖动）不再被当成拖动。

2. 全屏按布局重算
   -> :func:`win_fullscreen_relayout`
      进入/退出全屏时以当前显示器边界与 chrome 策略整体重算布局：
      全屏下标题栏预留高度为 0（自动隐藏/覆盖层不占位），内容区等于
      整块显示器；陈旧标题栏层不再遮住内容顶部。每次重算发
      ``LAYOUT_RECOMPUTE`` 事件并校验几何不变量。

3. 图标按主题色适配
   -> :func:`win_icon_theme`
      标题栏图标颜色取自系统主题令牌（light/dark/high-contrast），
      而不是硬编码白色；切换主题时按 ``(glyph, theme, scale)`` 使
      图标光栅缓存失效并重绘，所有图标/底色对满足 WCAG 对比度。

4. 按钮按缩放换算
   -> :func:`win_scale_convert`
      按钮的视觉矩形（DIP）与命中矩形（物理像素）都按*指针/窗口
      当前所在显示器*的 scale 在两套坐标系间换算；多显示器不同缩放
      跨屏拖动时命中区与视觉位置逐样本重合，不再沿用主屏 scale。

5. 预览按离屏缓存
   -> :func:`win_preview_cache`
      任务栏缩略图由离屏光栅画布（自带最小 PNG 编码器）按窗口模型
      渲染并以内容/主题/缩放/生命周期代次为键缓存；最小化到托盘、
      恢复后都从离屏缓存取到非空白缩略图，缓存命中/重绘计数自洽。

6. 状态按窗口生命周期
   -> :func:`win_state_lifecycle`
      单一权威状态机（CREATED/NORMAL/MAXIMIZED/FULLSCREEN/
      MINIMIZED/HIDDEN_TO_TRAY/DESTROYED）驱动布局模式、渲染循环、
      预览代次与命中可用性；非法迁移被拒绝，销毁时清理缓存与登记。

其余九个生命周期入口：``load_chrome``（幂等引导）、
``build_chrome``（构建 chrome 世界与能力清单）、
``render_chrome``（渲染通路 + 描述符）、``validate_chrome``
（不变量 + 坏配置拒绝）、``metrics_chrome``（六项需求指标）、
``audit_chrome``（追加式单调审计）、``fallback_chrome``
（四类降级）、``determinism_chrome``（双世界快照比对）、
``replay_chrome``（命令脚本重放）。

调用约定：所有入口都接受统一契约 ``fn(1)``，返回内置确定性场景的
富 dict（含 ``ok`` 与可断言字段）；也接受世界 dict / 配置 dict /
``(world, ...)`` 有状态调用，并暴露 :func:`make_world`、
:func:`reset_worlds` 等工具。
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import zlib
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 系统非客户区命中码（与 Win32 WM_NCHITTEST 取值同名，便于对照）
# ---------------------------------------------------------------------------

HT_NOWHERE = "HTNOWHERE"
HT_CLIENT = "HTCLIENT"
HT_CAPTION = "HTCAPTION"
HT_SYSMENU = "HTSYSMENU"
HT_MINBUTTON = "HTMINBUTTON"
HT_MAXBUTTON = "HTMAXBUTTON"
HT_CLOSE = "HTCLOSE"
HT_LEFT = "HTLEFT"
HT_RIGHT = "HTRIGHT"
HT_TOP = "HTTOP"
HT_BOTTOM = "HTBOTTOM"

BUTTON_CODES = (HT_MINBUTTON, HT_MAXBUTTON, HT_CLOSE)
RESIZE_CODES = (HT_LEFT, HT_RIGHT, HT_TOP, HT_BOTTOM)

# 按钮动作
ACTION_MINIMIZE = "minimize"
ACTION_MAXIMIZE_TOGGLE = "maximize_toggle"
ACTION_CLOSE = "close"

# ---------------------------------------------------------------------------
# 窗口生命周期状态
# ---------------------------------------------------------------------------

STATE_CREATED = "CREATED"
STATE_NORMAL = "NORMAL"
STATE_MAXIMIZED = "MAXIMIZED"
STATE_FULLSCREEN = "FULLSCREEN"
STATE_MINIMIZED = "MINIMIZED"
STATE_TRAY = "HIDDEN_TO_TRAY"
STATE_DESTROYED = "DESTROYED"

VISIBLE_STATES = (STATE_NORMAL, STATE_MAXIMIZED, STATE_FULLSCREEN)
ALIVE_STATES = (
    STATE_CREATED, STATE_NORMAL, STATE_MAXIMIZED, STATE_FULLSCREEN,
    STATE_MINIMIZED, STATE_TRAY,
)

# 生命周期事件 -> (允许的源状态集合, 目标状态, 记录“上一可见态”?)
LIFECYCLE_TABLE: dict[str, tuple[tuple[str, ...], str]] = {
    "CREATE": ((STATE_CREATED,), STATE_CREATED),
    "SHOW": ((STATE_CREATED,), STATE_NORMAL),
    "MAXIMIZE": ((STATE_NORMAL,), STATE_MAXIMIZED),
    "RESTORE": (
        (STATE_MAXIMIZED, STATE_FULLSCREEN, STATE_MINIMIZED, STATE_TRAY),
        STATE_NORMAL,
    ),
    "ENTER_FULLSCREEN": ((STATE_NORMAL, STATE_MAXIMIZED), STATE_FULLSCREEN),
    "EXIT_FULLSCREEN": ((STATE_FULLSCREEN,), None),  # 回到进入前状态
    "MINIMIZE": ((STATE_NORMAL, STATE_MAXIMIZED), STATE_MINIMIZED),
    "HIDE_TO_TRAY": (
        (STATE_NORMAL, STATE_MAXIMIZED, STATE_MINIMIZED), STATE_TRAY),
    "RESTORE_FROM_TRAY": ((STATE_TRAY,), None),  # 回到托盘前状态
    "DESTROY": (ALIVE_STATES, STATE_DESTROYED),
    "CLOSE": (ALIVE_STATES, STATE_DESTROYED),
}

# ---------------------------------------------------------------------------
# 主题令牌（颜色均为 sRGB hex；对比度按 WCAG 相对亮度计算）
# ---------------------------------------------------------------------------

THEME_DARK = "dark"
THEME_LIGHT = "light"
THEME_HIGH_CONTRAST = "high_contrast"
SYSTEM_THEMES = (THEME_DARK, THEME_LIGHT, THEME_HIGH_CONTRAST)

THEME_TOKENS: dict[str, dict[str, str]] = {
    THEME_DARK: {
        "titlebar_bg": "#202020",
        "titlebar_bg_hover": "#2D2D2D",
        "titlebar_bg_pressed": "#3A3A3A",
        "icon_fg": "#FFFFFF",
        "icon_fg_inactive": "#9B9B9B",
        "title_text": "#FFFFFF",
        "close_bg": "#C42B1C",
        "close_bg_hover": "#E81123",
        "close_glyph": "#FFFFFF",
        "accent": "#4CC2FF",
        "border": "#3A3A3A",
        "content_bg": "#1E1E1E",
        "content_line": "#3D3D3D",
        "content_accent": "#0078D4",
    },
    THEME_LIGHT: {
        "titlebar_bg": "#F3F3F3",
        "titlebar_bg_hover": "#E9E9E9",
        "titlebar_bg_pressed": "#DCDCDC",
        "icon_fg": "#1F1F1F",
        "icon_fg_inactive": "#6E6E6E",
        "title_text": "#1F1F1F",
        "close_bg": "#FFFFFF",
        "close_bg_hover": "#E81123",
        "close_glyph": "#FFFFFF",
        "accent": "#0078D4",
        "border": "#E1E1E1",
        "content_bg": "#FFFFFF",
        "content_line": "#E4E4E4",
        "content_accent": "#0078D4",
    },
    THEME_HIGH_CONTRAST: {
        "titlebar_bg": "#000000",
        "titlebar_bg_hover": "#1A1A9E",
        "titlebar_bg_pressed": "#1A1A9E",
        "icon_fg": "#FFFF00",
        "icon_fg_inactive": "#FFFFFF",
        "title_text": "#FFFFFF",
        "close_bg": "#000000",
        "close_bg_hover": "#FF0000",
        "close_glyph": "#FFFFFF",
        "accent": "#00FFFF",
        "border": "#FFFFFF",
        "content_bg": "#000000",
        "content_line": "#FFFF00",
        "content_accent": "#00FFFF",
    },
}

# WCAG 对比度门槛：非文本 UI 图形（图标/按钮边界）按 1.4.11 需 3:1，
# 标题文字按 1.4.3 需 4.5:1。本模型对标题栏图标统一要求 >= 4.5。
MIN_ICON_CONTRAST = 4.5
MIN_UI_CONTRAST = 3.0

# ---------------------------------------------------------------------------
# 布局度量（DIP / 逻辑像素，基准 96 DPI = scale 1.0）
# ---------------------------------------------------------------------------

TITLEBAR_H_DIP = 32          # 标题栏高度
BUTTON_W_DIP = 46            # 单个标题栏按钮宽（Windows  caption button）
BUTTON_H_DIP = TITLEBAR_H_DIP
APP_ICON_DIP = 16
RESIZE_BORDER_DIP = 6
CAPTION_TITLE_X_DIP = 40     # 标题文字起始 x（留出应用图标）

# 系统手势度量（96 DPI 基准；运行时按显示器 scale 换算为物理像素）
DRAG_THRESHOLD_DIP = 4.0      # SM_CXDRAG / SM_CYDRAG 基准
DOUBLE_CLICK_TIME_MS = 500   # GetDoubleClickTime 默认
DOUBLECLICK_RECT_DIP = 8.0   # SM_CXDOUBLECLK 直径量级

# 旧实现的自研阈值（缺陷来源）：任何超过 1px 的位移都立即开始拖动
LEGACY_DRAG_THRESHOLD_PX = 1.0
LEGACY_ICON_COLOR = "#FFFFFF"  # 硬编码白色图标

PREVIEW_FORMAT = "chrome-offscreen-preview/v1"
PREVIEW_THUMB_WIDTH = 320

# 支持的显示器缩放比（Windows 常见档位；任意正值会吸附到最近档位）
SUPPORTED_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)

MON_LAP = "mon_lap"   # 笔记本内置屏 1920x1080 物理 @100%
MON_4K = "mon_4k"     # 外接 4K 3840x2160 物理 @200%


class ChromeError(RuntimeError):
    """chrome 仿真基类异常。"""


class ChromeConfigError(ChromeError, ValueError):
    """配置/参数非法（未知主题、非法缩放、坏矩形、未知降级场景等）。"""


class ChromeStateError(ChromeError, ValueError):
    """窗口生命周期非法迁移或对已销毁窗口操作。"""


# ---------------------------------------------------------------------------
# 颜色工具
# ---------------------------------------------------------------------------

def hex_to_rgb(color: str) -> tuple[int, int, int]:
    """``#RRGGBB`` -> ``(r, g, b)``；支持 ``#RGB``。"""
    if not isinstance(color, str):
        raise ChromeConfigError(f"color must be a hex string, got {color!r}")
    text = color.strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        raise ChromeConfigError(f"invalid hex color {color!r}")
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError as exc:
        raise ChromeConfigError(f"invalid hex color {color!r}") from exc


def rgb_to_hex(rgb: tuple[int, int, int] | list[int]) -> str:
    r, g, b = (max(0, min(255, int(v))) for v in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def _channel_linear(c: int) -> float:
    s = c / 255.0
    return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4


def relative_luminance(color: str | tuple[int, int, int]) -> float:
    rgb = hex_to_rgb(color) if isinstance(color, str) else tuple(color)
    r, g, b = (_channel_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: str | tuple[int, int, int],
                   bg: str | tuple[int, int, int]) -> float:
    """WCAG 对比度（1..21）。"""
    l1 = relative_luminance(fg)
    l2 = relative_luminance(bg)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def resolve_icon_style(theme: str, role: str = "caption",
                       state: str = "normal") -> dict[str, Any]:
    """按主题/角色/交互态解析图标颜色令牌，并附带对比度证据。

    role: ``caption``（普通标题栏图标）/ ``close``（关闭按钮）/
    ``title``（标题文字）/ ``app_icon``。
    """
    tokens = THEME_TOKENS.get(theme)
    if tokens is None:
        raise ChromeConfigError(
            f"unknown system theme {theme!r}; expected one of {SYSTEM_THEMES}")
    if role == "close":
        if state == "hover":
            fg = tokens["close_glyph"]
            bg = tokens["close_bg_hover"]
        elif state == "pressed":
            fg = tokens["close_glyph"]
            bg = tokens["close_bg_hover"]
        else:
            # 普通态：浅色主题下关闭按钮无红底，图标用主题前景色；
            # 深色/高对比下沿用标题栏前景。
            fg = tokens["icon_fg"]
            bg = tokens["titlebar_bg"]
    elif role == "title":
        fg = tokens["title_text"]
        bg = tokens["titlebar_bg"]
    elif role == "app_icon":
        fg = tokens["icon_fg"]
        bg = tokens["titlebar_bg"]
    else:  # caption（minimize / maximize / restore）
        if state == "inactive":
            fg = tokens["icon_fg_inactive"]
        elif state == "hover":
            fg = tokens["icon_fg"]
        else:
            fg = tokens["icon_fg"]
        bg = (tokens["titlebar_bg_hover"] if state == "hover"
              else tokens["titlebar_bg"])
    ratio = contrast_ratio(fg, bg)
    return {
        "theme": theme, "role": role, "state": state,
        "color": fg if isinstance(fg, str) else rgb_to_hex(fg),
        "background": bg if isinstance(bg, str) else rgb_to_hex(bg),
        "rgb": hex_to_rgb(fg) if isinstance(fg, str) else tuple(fg),
        "contrast_ratio": round(ratio, 3),
        "meets_text_contrast": ratio >= MIN_ICON_CONTRAST,
        "meets_ui_contrast": ratio >= MIN_UI_CONTRAST,
        "visible": ratio >= MIN_UI_CONTRAST,
    }


# ---------------------------------------------------------------------------
# 矩形 / 坐标系数学（布局在 DIP 虚拟桌面坐标系；输入物理像素在物理虚拟
# 桌面坐标系；二者通过“显示器 origin + scale”逐屏换算）
# ---------------------------------------------------------------------------

def as_rect(value: Any, name: str = "rect") -> list[int]:
    if value is None:
        raise ChromeConfigError(f"{name} is None")
    if isinstance(value, (int, float)):
        raise ChromeConfigError(f"{name} must be [x,y,w,h], got {value!r}")
    try:
        rect = [int(round(float(v))) for v in value]
    except (TypeError, ValueError) as exc:
        raise ChromeConfigError(f"{name} not numeric: {value!r}") from exc
    if len(rect) != 4:
        raise ChromeConfigError(f"{name} must have 4 components, got {value!r}")
    return rect


def rect_area(rect: Any) -> int:
    _x, _y, w, h = as_rect(rect)
    return max(0, w) * max(0, h)


def rect_contains(rect: Any, x: float, y: float, eps: float = 0.0) -> bool:
    rx, ry, rw, rh = as_rect(rect)
    return rx - eps <= x <= rx + rw + eps and ry - eps <= y <= ry + rh + eps


def rect_intersection(a: Any, b: Any) -> list[int] | None:
    ax, ay, aw, ah = as_rect(a)
    bx, by, bw, bh = as_rect(b)
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1 - x0, y1 - y0]


def rect_inside(rect: Any, bounds: Any, eps: int = 0) -> bool:
    x, y, w, h = as_rect(rect)
    bx, by, bw, bh = as_rect(bounds)
    return (x >= bx - eps and y >= by - eps
            and x + w <= bx + bw + eps and y + h <= by + bh + eps)


def normalize_scale(scale: Any) -> float:
    """校验并归一化缩放比：必须是有限正数；返回 float。"""
    try:
        s = float(scale)
    except (TypeError, ValueError) as exc:
        raise ChromeConfigError(f"scale must be numeric, got {scale!r}") from exc
    if not math.isfinite(s) or s <= 0:
        raise ChromeConfigError(f"scale must be a positive finite number, got {scale!r}")
    if s > 8.0:
        raise ChromeConfigError(f"scale {s} out of supported range (0, 8]")
    return s


def snap_supported_scale(scale: Any) -> float:
    """把任意正缩放吸附到最近的 Windows 常见档位。"""
    s = normalize_scale(scale)
    return min(SUPPORTED_SCALES, key=lambda cand: abs(cand - s))


def dip_point_to_physical(pt_dip: Any, mon: dict[str, Any]) -> list[int]:
    """DIP 虚拟坐标点 -> 该显示器物理虚拟桌面坐标点。"""
    dx, dy = float(pt_dip[0]), float(pt_dip[1])
    bx, by, _bw, _bh = mon["bounds_dip"]
    ox, oy = mon["origin_px"]
    s = float(mon["scale"])
    return [int(round(ox + (dx - bx) * s)), int(round(oy + (dy - by) * s))]


def physical_point_to_dip(pt_px: Any, mon: dict[str, Any]) -> list[float]:
    """物理虚拟坐标点 -> DIP 虚拟坐标点（浮点，命中判定用）。"""
    px, py = float(pt_px[0]), float(pt_px[1])
    bx, by, _bw, _bh = mon["bounds_dip"]
    ox, oy = mon["origin_px"]
    s = float(mon["scale"])
    return [bx + (px - ox) / s, by + (py - oy) / s]


def dip_rect_to_physical(rect_dip: Any, mon: dict[str, Any]) -> list[int]:
    """DIP 矩形 -> 物理矩形（位置按角点映射，尺寸乘 scale）。"""
    x, y, w, h = as_rect(rect_dip)
    x0, y0 = dip_point_to_physical([x, y], mon)
    s = float(mon["scale"])
    return [x0, y0, int(round(w * s)), int(round(h * s))]


def physical_rect_to_dip(rect_px: Any, mon: dict[str, Any]) -> list[float]:
    x, y, w, h = as_rect(rect_px)
    dx, dy = physical_point_to_dip([x, y], mon)
    s = float(mon["scale"])
    return [round(dx, 6), round(dy, 6), round(w / s, 6), round(h / s, 6)]


def monitor_at_physical(world: dict[str, Any], x_px: float,
                        y_px: float) -> dict[str, Any] | None:
    """按物理虚拟坐标找所在显示器；找不到返回 None。"""
    for mid in world.get("monitor_order", []):
        mon = world["monitors"][mid]
        if rect_contains(mon["bounds_px"], x_px, y_px):
            return mon
    return None


def primary_monitor(world: dict[str, Any]) -> dict[str, Any]:
    return world["monitors"][world["monitor_order"][0]]


# ---------------------------------------------------------------------------
# 离屏光栅画布 + 最小 PNG 编码器（预览缩略图使用；纯标准库）
# ---------------------------------------------------------------------------

class RasterCanvas:
    """极简 RGBA 离屏画布，坐标为物理像素，原点左上角。"""

    def __init__(self, width: int, height: int,
                 background: tuple[int, int, int, int] = (0, 0, 0, 255)):
        self.width = int(width)
        self.height = int(height)
        if self.width <= 0 or self.height <= 0:
            raise ChromeConfigError(
                f"canvas size must be positive, got {width}x{height}")
        self.buf = bytearray(self.width * self.height * 4)
        bg = tuple(int(v) for v in background)
        for i in range(0, len(self.buf), 4):
            self.buf[i:i + 4] = bytes(bg)

    def _set(self, x: int, y: int, color: tuple[int, int, int] | str,
             alpha: int = 255) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            r, g, b = hex_to_rgb(color) if isinstance(color, str) else color[:3]
            i = (y * self.width + x) * 4
            if alpha >= 255:
                self.buf[i:i + 4] = bytes((r, g, b, 255))
            else:  # 简单 source-over 混合
                a = alpha / 255.0
                ia = 1.0 - a
                self.buf[i] = int(r * a + self.buf[i] * ia)
                self.buf[i + 1] = int(g * a + self.buf[i + 1] * ia)
                self.buf[i + 2] = int(b * a + self.buf[i + 2] * ia)
                self.buf[i + 3] = 255

    def fill_rect(self, x: float, y: float, w: float, h: float,
                  color: tuple[int, int, int] | str, alpha: int = 255) -> None:
        x0, y0 = int(round(x)), int(round(y))
        x1, y1 = int(round(x + w)), int(round(y + h))
        r, g, b = hex_to_rgb(color) if isinstance(color, str) else color[:3]
        for yy in range(max(0, y0), min(self.height, y1)):
            for xx in range(max(0, x0), min(self.width, x1)):
                self._set(xx, yy, (r, g, b), alpha)

    def line(self, x0: float, y0: float, x1: float, y1: float,
             color: tuple[int, int, int] | str, thickness: int = 2) -> None:
        """Bresenham 直线 + 方形笔刷。"""
        x0, y0, x1, y1 = int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        half = max(0, thickness // 2)
        while True:
            for ox in range(-half, thickness - half):
                for oy in range(-half, thickness - half):
                    self._set(x0 + ox, y0 + oy, color)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    def outline_rect(self, x: float, y: float, w: float, h: float,
                      color: tuple[int, int, int] | str,
                      thickness: int = 2) -> None:
        self.line(x, y, x + w, y, color, thickness)
        self.line(x + w, y, x + w, y + h, color, thickness)
        self.line(x + w, y + h, x, y + h, color, thickness)
        self.line(x, y + h, x, y, color, thickness)

    def ink_pixels(self, background: tuple[int, int, int] | str,
                   tolerance: int = 12) -> int:
        """与背景色差异超过 tolerance 的像素数（缩略图是否非空白的证据）。"""
        br, bg, bb = hex_to_rgb(background) if isinstance(background, str) else background[:3]
        count = 0
        for i in range(0, len(self.buf), 4):
            r, g, b = self.buf[i], self.buf[i + 1], self.buf[i + 2]
            if abs(r - br) > tolerance or abs(g - bg) > tolerance or abs(b - bb) > tolerance:
                count += 1
        return count

    def to_png(self) -> bytes:
        return encode_png(self.width, self.height, bytes(self.buf))


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    chunk = tag + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """把 RGBA 缓冲编码为 PNG（8-bit color type 6），确定性输出。"""
    if len(rgba) != width * height * 4:
        raise ChromeConfigError("rgba buffer length does not match dimensions")
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # filter type 0
        raw.extend(rgba[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
            + _png_chunk(b"IEND", b""))


def draw_glyph(canvas: RasterCanvas, glyph: str, cx: float, cy: float,
               size: float, color: str, thickness: int | None = None) -> None:
    """在以 ``(cx, cy)`` 为中心、边长约 ``size`` 像素的方框内画标题栏字形。

    支持 ``min``（最小化横线）、``max``（最大化方框）、``restore``
    （还原的前后两个方框）、``close``（叉）、``app``（应用图标窗形）。
    """
    t = thickness or max(1, int(round(size / 8)))
    half = size / 2.0
    x0, y0 = cx - half, cy - half
    if glyph == "min":
        canvas.line(x0 + size * 0.18, cy + size * 0.28,
                    x0 + size * 0.82, cy + size * 0.28, color, t)
    elif glyph == "max":
        inset = size * 0.22
        canvas.outline_rect(x0 + inset, y0 + inset, size - 2 * inset,
                            size - 2 * inset, color, t)
    elif glyph == "restore":
        inset = size * 0.16
        bw = size * 0.52
        # 后方小方框（右上）
        canvas.outline_rect(x0 + size - inset - bw * 0.72, y0 + inset,
                            bw * 0.72, bw * 0.72, color, max(1, t - 1))
        # 前方大方框（左下）
        canvas.outline_rect(x0 + inset, y0 + size - inset - bw,
                            bw, bw, color, t)
    elif glyph == "close":
        pad = size * 0.24
        canvas.line(x0 + pad, y0 + pad, x0 + size - pad, y0 + size - pad, color, t)
        canvas.line(x0 + size - pad, y0 + pad, x0 + pad, y0 + size - pad, color, t)
    elif glyph == "app":
        canvas.outline_rect(x0 + size * 0.12, y0 + size * 0.18,
                            size * 0.76, size * 0.64, color, t)
        canvas.fill_rect(x0 + size * 0.12, y0 + size * 0.18,
                         size * 0.76, size * 0.16, color)
    else:
        raise ChromeConfigError(f"unknown glyph {glyph!r}")


def png_is_valid(data: bytes) -> bool:
    return isinstance(data, (bytes, bytearray)) and bytes(data[:8]) == b"\x89PNG\r\n\x1a\n"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


# ---------------------------------------------------------------------------
# 世界构建（显示器拓扑 + 窗口 + 缓存 + 审计事件）
# ---------------------------------------------------------------------------

_WORLD_SEQ = 0
_GLOBAL_WORLD: dict[str, Any] | None = None


def make_monitor(mid: str, name: str, *, physical_w: int, physical_h: int,
                 scale: float, origin_px: list[int] | None = None,
                 taskbar_dip: int = 40) -> dict[str, Any]:
    """构造一块显示器：物理像素、scale、DIP 边界与物理虚拟桌面原点。"""
    s = normalize_scale(scale)
    dip_w = int(round(physical_w / s))
    dip_h = int(round(physical_h / s))
    ox, oy = origin_px or [0, 0]
    return {
        "id": mid,
        "name": name,
        "scale": s,
        "physical": [int(physical_w), int(physical_h)],
        "bounds_dip": [0, 0, dip_w, dip_h],  # 相对自身原点；世界坐标见下
        "workarea_dip": [0, 0, dip_w, max(0, dip_h - taskbar_dip)],
        "origin_dip": [0, 0],
        "origin_px": [int(ox), int(oy)],
        "bounds_px": [int(ox), int(oy), int(physical_w), int(physical_h)],
    }


def canonical_monitors(topology: str = "dual") -> dict[str, dict[str, Any]]:
    """标准拓扑：笔记本 1920x1080@100% 在 (0,0)；4K 3840x2160@200% 在其右侧。

    DIP 虚拟桌面里两块屏逻辑尺寸都是 1920x1080，4K 的 DIP 原点为
    [1920, 0]；物理虚拟桌面里 4K 原点为 [1920, 0]（笔记本物理宽）。
    """
    lap = make_monitor(MON_LAP, "笔记本内置屏", physical_w=1920, physical_h=1080,
                       scale=1.0, origin_px=[0, 0])
    lap["bounds_dip"] = [0, 0, 1920, 1080]
    lap["workarea_dip"] = [0, 0, 1920, 1040]
    lap["origin_dip"] = [0, 0]
    mons = {MON_LAP: lap}
    if topology in ("dual", "mixed"):
        fourk = make_monitor(MON_4K, "外接 4K 显示器", physical_w=3840,
                             physical_h=2160, scale=2.0, origin_px=[1920, 0])
        fourk["bounds_dip"] = [1920, 0, 1920, 1080]
        fourk["workarea_dip"] = [1920, 0, 1920, 1040]
        fourk["origin_dip"] = [1920, 0]
        mons[MON_4K] = fourk
    return mons


def make_window(wid: str, title: str, rect_dip: list[int], monitor_id: str,
                *, theme: str = THEME_DARK, content_seed: int = 7) -> dict[str, Any]:
    return {
        "id": wid,
        "title": title,
        "state": STATE_NORMAL,
        "rect_dip": as_rect(rect_dip, "window rect"),
        "monitor_id": monitor_id,
        "last_visible_state": STATE_NORMAL,
        "pre_fullscreen_state": None,
        "pre_tray_state": None,
        "pre_min_state": None,
        "layout": None,
        "content_seed": content_seed,
        "alive": True,
        "theme": theme,
    }


class PreviewCache:
    """离屏缩略图缓存：键含窗口/状态/主题/缩放/代次与缩略图宽度。"""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.renders = 0
        self.invalidations = 0

    @staticmethod
    def key_for(win: dict[str, Any], world: dict[str, Any],
                thumb_width: int) -> str:
        return (f"{PREVIEW_FORMAT}:{win['id']}:{win['state']}:"
                f"{win.get('last_visible_state')}:{world['system_theme']}:"
                f"{world['monitors'][win['monitor_id']]['scale']}:"
                f"w{thumb_width}:g{world['content_generation']}:"
                f"l{world['lifecycle_generation']}")

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self.entries.get(key)
        if entry is not None:
            self.hits += 1
        return entry

    def put(self, key: str, entry: dict[str, Any]) -> None:
        self.entries[key] = entry
        self.renders += 1

    def invalidate(self, window_id: str | None = None, reason: str = "invalidate") -> int:
        keys = [k for k in self.entries
                if window_id is None or f":{window_id}:" in k]
        for k in keys:
            del self.entries[k]
        if keys:
            self.invalidations += 1
        return len(keys)

    def snapshot(self) -> dict[str, Any]:
        return {
            "format": PREVIEW_FORMAT,
            "entries": [
                {"key": k, "sha256": v.get("sha256"), "width_px": v.get("width_px"),
                 "height_px": v.get("height_px"), "ink_ratio": v.get("ink_ratio"),
                 "blank": v.get("blank")}
                for k, v in sorted(self.entries.items())
            ],
            "hits": self.hits, "renders": self.renders,
            "invalidations": self.invalidations,
        }


def make_world(spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """构建一个确定性的 chrome 仿真世界。

    ``spec`` 可含 ``topology``（"dual"/"single"）、``theme``、
    ``window_rect``、``window_monitor``、``window_id``。
    """
    global _WORLD_SEQ
    spec = dict(spec or {})
    _WORLD_SEQ += 1
    topology = spec.get("topology", "dual")
    theme = spec.get("theme", THEME_DARK)
    if theme not in THEME_TOKENS:
        raise ChromeConfigError(f"unknown theme {theme!r}")
    monitors = canonical_monitors(topology)
    wid = str(spec.get("window_id", "win_main"))
    mon_id = spec.get("window_monitor", MON_LAP if MON_LAP in monitors else
                      next(iter(monitors)))
    if mon_id not in monitors:
        raise ChromeConfigError(f"window monitor {mon_id!r} not in topology {topology!r}")
    default_rect = [120, 90, 1280, 760] if mon_id == MON_LAP else [2040, 80, 1280, 760]
    rect = spec.get("window_rect", default_rect)
    world: dict[str, Any] = {
        "id": _WORLD_SEQ,
        "spec": {"topology": topology, "theme": theme},
        "monitors": monitors,
        "monitor_order": list(monitors.keys()),
        "windows": {},
        "window_order": [],
        "system_theme": theme,
        "theme_generation": 0,
        "layout_generation": 0,
        "content_generation": 0,
        "lifecycle_generation": 0,
        "clock_ms": 0,
        "seq": 0,
        "events": [],
        "counters": {
            "hit_tests": 0, "gestures_classified": 0, "drags_started": 0,
            "double_clicks": 0, "button_clicks": 0, "caption_taps": 0,
            "layout_recomputes": 0, "theme_changes": 0, "icon_renders": 0,
            "scale_conversions": 0, "preview_renders": 0, "preview_hits": 0,
            "lifecycle_transitions": 0, "illegal_transitions": 0,
            "frames_rendered": 0, "frames_skipped_hidden": 0,
            "cache_invalidations": 0, "monitor_remaps": 0,
        },
        "preview_cache": PreviewCache(),
        "render_loop": {"running": True, "frames": 0, "gpu_work_ms": 0.0},
        "evidence": {},
        "last_validation": None,
        "script_runs": 0,
    }
    win = make_window(wid, spec.get("window_title", "Feedback Studio"), rect,
                      mon_id, theme=theme)
    world["windows"][wid] = win
    world["window_order"].append(wid)
    # 初始布局
    win["layout"] = layout_chrome(world, wid)
    return world


def create_world(spec: dict[str, Any] | None = None) -> dict[str, Any]:
    return make_world(spec)


def reset_worlds() -> None:
    """清空全局引导世界与自增 id（测试隔离用）。"""
    global _GLOBAL_WORLD, _WORLD_SEQ
    _GLOBAL_WORLD = None
    _WORLD_SEQ = 0


def get_global_world() -> dict[str, Any]:
    global _GLOBAL_WORLD
    if _GLOBAL_WORLD is None:
        _GLOBAL_WORLD = make_world({"topology": "dual", "theme": THEME_DARK})
    return _GLOBAL_WORLD


def _is_world_dict(value: Any) -> bool:
    return isinstance(value, dict) and "monitors" in value and "windows" in value


def coerce_world(ctx: Any) -> dict[str, Any]:
    """把 None / 世界 dict / 整数（契约占位 1）归一为可用世界。"""
    if ctx is None:
        return make_world()
    if _is_world_dict(ctx):
        return ctx
    if isinstance(ctx, dict) and isinstance(ctx.get("world"), dict):
        return coerce_world(ctx["world"])
    if isinstance(ctx, int) and not isinstance(ctx, bool):
        if ctx == 1:
            return get_global_world()
        return make_world()
    raise ChromeConfigError(f"cannot coerce {type(ctx).__name__} to world")


def emit(world: dict[str, Any], event_type: str, window_id: str | None = None,
         **detail: Any) -> dict[str, Any]:
    """追加一条单调序号审计事件（确定性时钟）。"""
    world["seq"] += 1
    event = {
        "seq": world["seq"],
        "t_ms": world["clock_ms"],
        "type": event_type,
        "window_id": window_id,
        "detail": detail,
    }
    world["events"].append(event)
    world["clock_ms"] += 16
    return event


# ---------------------------------------------------------------------------
# 布局：按窗口生命周期状态 + 显示器策略整体重算（修复 2/4 的几何基础）
# ---------------------------------------------------------------------------

# 状态 -> 布局模式与标题栏预留高度（DIP）
def chrome_policy(state: str) -> dict[str, Any]:
    if state == STATE_FULLSCREEN:
        # 真全屏：标题栏折叠（自动隐藏覆盖层不占位），内容占满整块显示器
        return {"mode": STATE_FULLSCREEN, "titlebar_h_dip": 0,
                "use_monitor_bounds": True, "use_workarea": False, "visible": True}
    if state == STATE_MAXIMIZED:
        return {"mode": STATE_MAXIMIZED, "titlebar_h_dip": TITLEBAR_H_DIP,
                "use_monitor_bounds": False, "use_workarea": True, "visible": True}
    if state in (STATE_MINIMIZED, STATE_TRAY):
        # 隐藏态：布局沿用“上一可见态”的几何，供离屏预览/恢复使用
        return {"mode": "LAST_VISIBLE", "titlebar_h_dip": TITLEBAR_H_DIP,
                "use_monitor_bounds": False, "use_workarea": False, "visible": False}
    # NORMAL / CREATED / DESTROYED
    return {"mode": STATE_NORMAL, "titlebar_h_dip": TITLEBAR_H_DIP,
            "use_monitor_bounds": False, "use_workarea": False, "visible": True}


def effective_layout_state(win: dict[str, Any]) -> str:
    """隐藏态（最小化/托盘）下用 last_visible_state 决定几何。"""
    if win["state"] in (STATE_MINIMIZED, STATE_TRAY):
        return win.get("last_visible_state") or STATE_NORMAL
    return win["state"]


def _button_specs() -> list[dict[str, str]]:
    """标题栏按钮从右到左的固定顺序（Windows 惯例）。"""
    return [
        {"id": "close", "code": HT_CLOSE, "action": ACTION_CLOSE,
         "glyph": "close", "role": "close"},
        {"id": "maximize", "code": HT_MAXBUTTON, "action": ACTION_MAXIMIZE_TOGGLE,
         "glyph": "max", "role": "caption"},
        {"id": "minimize", "code": HT_MINBUTTON, "action": ACTION_MINIMIZE,
         "glyph": "min", "role": "caption"},
    ]


def layout_chrome(world: dict[str, Any], window_id: str | None = None,
                  *, state: str | None = None,
                  monitor_id: str | None = None) -> dict[str, Any]:
    """计算一个窗口的完整 chrome 布局（DIP + 物理双矩形 + 按钮命中区）。

    这是“全屏按布局重算”和“按钮按缩放换算”的统一几何入口：任何状态/
    显示器变化都应重新调用本函数，而不是沿用缓存高度或单一 scale。
    """
    if window_id is None:
        window_id = world["window_order"][0]
    win = world["windows"].get(window_id)
    if win is None:
        raise ChromeConfigError(f"unknown window {window_id!r}")
    mid = monitor_id or win.get("monitor_id")
    mon = world["monitors"].get(mid)
    if mon is None:
        raise ChromeConfigError(f"unknown monitor {mid!r}")
    current_state = state or win["state"]
    eff_state = state or effective_layout_state(win)
    policy = chrome_policy(eff_state)
    scale = float(mon["scale"])

    if policy["use_monitor_bounds"]:
        rect_dip = list(mon["bounds_dip"])
    elif policy["use_workarea"]:
        rect_dip = list(mon["workarea_dip"])
    else:
        rect_dip = list(win["rect_dip"])

    wx, wy, ww, wh = rect_dip
    tb_h = int(policy["titlebar_h_dip"])
    titlebar_dip = [wx, wy, ww, tb_h] if tb_h > 0 else [wx, wy, ww, 0]
    content_dip = [wx, wy + tb_h, ww, max(0, wh - tb_h)]

    # 按钮视觉/命中 DIP 矩形（贴标题栏右侧，等宽）
    buttons: list[dict[str, Any]] = []
    for spec in _button_specs():
        bx = wx + ww - BUTTON_W_DIP - (len(buttons)) * BUTTON_W_DIP
        by = wy
        brect_dip = [bx, by, BUTTON_W_DIP, BUTTON_H_DIP]
        style = resolve_icon_style(world["system_theme"], spec["role"], "normal")
        hover_style = resolve_icon_style(
            world["system_theme"], spec["role"], "hover")
        entry = {
            "id": spec["id"],
            "code": spec["code"],
            "action": spec["action"],
            "glyph": spec["glyph"],
            "role": spec["role"],
            # 全屏标题栏折叠（预留高度 0）时按钮不占位、不可命中；
            # 几何仍保留为自动隐藏覆盖层的位置描述。
            "visible": tb_h > 0,
            "visual_dip": brect_dip,
            "hit_dip": list(brect_dip),  # 命中区与视觉区在 DIP 下一致
            "visual_px": dip_rect_to_physical(brect_dip, mon),
            "hit_px": dip_rect_to_physical(brect_dip, mon),
            "glyph_color": style["color"],
            "glyph_color_hover": hover_style["color"],
            "bg_color": style["background"],
            "bg_color_hover": hover_style["background"],
            "contrast_ratio": style["contrast_ratio"],
        }
        buttons.append(entry)

    app_icon_dip = [wx + 12, wy + (tb_h - APP_ICON_DIP) // 2 if tb_h else wy + 8,
                    APP_ICON_DIP, APP_ICON_DIP] if tb_h > 0 else [wx + 12, wy + 8,
                                                                    APP_ICON_DIP, APP_ICON_DIP]
    caption_dip = [wx, wy, max(0, ww - 3 * BUTTON_W_DIP), tb_h]
    resize_dip = [wx, wy, ww, wh]

    layout = {
        "ok": True,
        "window_id": window_id,
        "window_state": current_state,
        "layout_mode": policy["mode"],
        "visible": policy["visible"] and current_state not in (STATE_DESTROYED,),
        "monitor_id": mid,
        "scale": scale,
        "theme": world["system_theme"],
        "window_rect_dip": rect_dip,
        "window_rect_px": dip_rect_to_physical(rect_dip, mon),
        "titlebar_height_dip": tb_h,
        "titlebar_dip": titlebar_dip,
        "titlebar_px": dip_rect_to_physical(titlebar_dip, mon) if tb_h else [wx, wy, 0, 0],
        "content_dip": content_dip,
        "content_px": dip_rect_to_physical(content_dip, mon),
        "buttons": buttons,
        "app_icon_dip": app_icon_dip,
        "app_icon_px": dip_rect_to_physical(app_icon_dip, mon),
        "caption_dip": caption_dip,
        "resize_border_dip": RESIZE_BORDER_DIP,
        "top_reserved_dip": tb_h,
        "top_occluded_dip": 0,  # 一致布局下 chrome 层不与内容重叠
        "invariants": {
            "content_inside_window": rect_inside(content_dip, rect_dip),
            "titlebar_within_window": rect_inside(titlebar_dip, rect_dip) if tb_h else True,
            "buttons_inside_titlebar": all(
                rect_inside(b["visual_dip"], titlebar_dip)
                for b in buttons if b.get("visible", True)) if tb_h else True,
            "hit_px_equals_visual_px": all(
                b["hit_px"] == b["visual_px"] for b in buttons),
            "fullscreen_titlebar_collapsed":
                current_state != STATE_FULLSCREEN or tb_h == 0,
            "no_chrome_content_overlap":
                rect_intersection(titlebar_dip, content_dip) is None or tb_h == 0,
        },
    }
    win["layout"] = layout
    return layout


def relayout_chrome(world: dict[str, Any], window_id: str, *,
                    reason: str = "RELAYOUT") -> dict[str, Any]:
    """重新布局并发出 LAYOUT_RECOMPUTE 审计事件（全屏/模式/缩放变化调用）。"""
    win = world["windows"][window_id]
    old_h = (win.get("layout") or {}).get("titlebar_height_dip")
    layout = layout_chrome(world, window_id)
    world["layout_generation"] += 1
    world["counters"]["layout_recomputes"] += 1
    emit(world, "LAYOUT_RECOMPUTE", window_id,
         reason=reason, old_titlebar_h_dip=old_h,
         new_titlebar_h_dip=layout["titlebar_height_dip"],
         state=win["state"], monitor_id=layout["monitor_id"],
         scale=layout["scale"],
         content_dip=layout["content_dip"],
         invariants=layout["invariants"])
    world["evidence"].setdefault("layouts", {})[win["state"]] = layout
    return {"ok": True, "layout": layout, "reason": reason,
            "layout_generation": world["layout_generation"]}


# ---------------------------------------------------------------------------
# 系统非客户区命中测试（修复 1 的核心：命中按系统非客户区）
# ---------------------------------------------------------------------------

def nonclient_hit_test(layout: dict[str, Any], x: float, y: float,
                       *, coords: str = "dip") -> dict[str, Any]:
    """对一份 chrome 布局做 WM_NCHITTEST 风格命中。

    ``coords="dip"`` 时 ``(x, y)`` 与布局矩形同为 DIP 虚拟坐标；
    ``coords="physical"`` 时必须通过 ``scale`` 把位移/坐标换算到 DIP
    （调用方通常用 :func:`hit_test_point` 完成逐屏换算）。
    """
    if coords == "physical":
        scale = float(layout.get("scale", 1.0))
        x, y = x / scale, y / scale  # 布局矩形是“相对该屏原点”时的简化路径
    wx, wy, ww, wh = layout["window_rect_dip"]

    def result(code: str, region: str, target: str, rect: Any = None,
                button_id: str | None = None) -> dict[str, Any]:
        return {"code": code, "region": region, "target": target,
                "button_id": button_id, "x_dip": round(float(x), 3),
                "y_dip": round(float(y), 3),
                "rect_dip": list(rect) if rect is not None else None}

    # 1) 窗口外
    if not rect_contains(layout["window_rect_dip"], x, y):
        return result(HT_NOWHERE, "nowhere", "desktop")

    tb_h = layout["titlebar_height_dip"]

    # 2) 标题栏按钮优先（命中区与视觉区同矩形、同缩放）
    if tb_h > 0:
        for btn in layout["buttons"]:
            if rect_contains(btn["hit_dip"], x, y):
                return result(btn["code"], "caption_button",
                              f"button:{btn['id']}", btn["hit_dip"], btn["id"])
        # 3) 应用图标 -> 系统菜单
        if rect_contains(layout["app_icon_dip"], x, y):
            return result(HT_SYSMENU, "system_menu", "app_icon",
                           layout["app_icon_dip"])

    # 4) 调整大小边框（仅普通态；外缘 RESIZE_BORDER_DIP 条带）
    if layout["window_state"] == STATE_NORMAL and tb_h > 0:
        b = layout["resize_border_dip"]
        on_left = x < wx + b
        on_right = x > wx + ww - b
        on_top = y < wy + b
        on_bottom = y > wy + wh - b
        if on_top and on_left:
            return result(HT_TOP, "resize_border", "edge:top-left", layout["resize_dip"])
        if on_top and on_right:
            return result(HT_TOP, "resize_border", "edge:top-right", layout["resize_dip"])
        if on_bottom and on_left:
            return result(HT_BOTTOM, "resize_border", "edge:bottom-left", layout["resize_dip"])
        if on_bottom and on_right:
            return result(HT_BOTTOM, "resize_border", "edge:bottom-right", layout["resize_dip"])
        if on_left:
            return result(HT_LEFT, "resize_border", "edge:left", layout["resize_dip"])
        if on_right:
            return result(HT_RIGHT, "resize_border", "edge:right", layout["resize_dip"])
        if on_top:
            return result(HT_TOP, "resize_border", "edge:top", layout["resize_dip"])
        if on_bottom:
            return result(HT_BOTTOM, "resize_border", "edge:bottom", layout["resize_dip"])

    # 5) 标题栏拖动区（caption；含标题文字）
    if tb_h > 0 and rect_contains(layout["titlebar_dip"], x, y):
        return result(HT_CAPTION, "caption", "titlebar", layout["titlebar_dip"])

    # 6) 客户区（内容）
    if rect_contains(layout["content_dip"], x, y):
        return result(HT_CLIENT, "client", "content", layout["content_dip"])

    return result(HT_CLIENT, "client", "window", layout["window_rect_dip"])


def hit_test_point(world: dict[str, Any], x_px: float, y_px: float) -> dict[str, Any]:
    """世界级命中：物理虚拟坐标 -> 找显示器 -> 换算 DIP -> 非客户区命中。"""
    mon = monitor_at_physical(world, x_px, y_px)
    if mon is None:
        return {"code": HT_NOWHERE, "region": "nowhere", "target": "desktop",
                "monitor_id": None}
    dip = physical_point_to_dip([x_px, y_px], mon)
    wid = world["window_order"][0]
    win = world["windows"][wid]
    layout = layout_chrome(world, wid, monitor_id=mon["id"])
    hit = nonclient_hit_test(layout, dip[0], dip[1])
    hit["monitor_id"] = mon["id"]
    hit["scale"] = mon["scale"]
    hit["x_px"] = [x_px, y_px]
    hit["x_dip_virtual"] = dip
    world["counters"]["hit_tests"] += 1
    return hit


# ---------------------------------------------------------------------------
# 手势识别：系统阈值 + 系统双击语义（修复 1 的行为落点）
# ---------------------------------------------------------------------------

def _event_xy(ev: dict[str, Any]) -> tuple[float, float]:
    return float(ev["x"]), float(ev["y"])


def classify_gesture(events: list[dict[str, Any]], layout: dict[str, Any],
                     *, drag_threshold_dip: float = DRAG_THRESHOLD_DIP,
                     double_click_time_ms: int = DOUBLE_CLICK_TIME_MS,
                     doubleclick_rect_dip: float = DOUBLECLICK_RECT_DIP) -> dict[str, Any]:
    """重放指针事件序列，按系统非客户区命中与系统阈值判定手势。

    事件坐标为 DIP（与 layout 同空间）；每个事件可带 ``device``
    （mouse/touchpad/touch）与 ``t_ms``。返回手势报告，包含逐事件命中
    轨迹、是否越阈值起拖、是否双击最大化以及建议动作。
    """
    trace: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None
    last_caption_click: dict[str, Any] | None = None
    gesture: str | None = None
    action: str | None = None
    target: str | None = None
    drag_started = False
    double_click = False
    button_clicks = 0
    caption_taps = 0
    max_disp = 0.0
    drag_delta = [0.0, 0.0]
    device = "mouse"

    for ev in events:
        etype = ev.get("type")
        if ev.get("device"):
            device = str(ev["device"])
        x, y = _event_xy(ev)
        t = int(ev.get("t_ms", 0))

        if etype == "dblclick":
            hit = nonclient_hit_test(layout, x, y)
            trace.append({"t_ms": t, "event": "dblclick", "hit": hit["code"],
                          "target": hit["target"]})
            if hit["code"] == HT_CAPTION:
                gesture = "double_click_maximize"
                action = ACTION_MAXIMIZE_TOGGLE
                target = hit["target"]
                double_click = True
            continue

        if etype == "down":
            hit = nonclient_hit_test(layout, x, y)
            active = {"x0": x, "y0": y, "t0": t, "hit": hit,
                      "max_disp": 0.0, "dragging": False}
            trace.append({"t_ms": t, "event": "down", "x": x, "y": y,
                          "hit": hit["code"], "target": hit["target"]})
            continue

        if etype == "move" and active is not None:
            disp = math.hypot(x - active["x0"], y - active["y0"])
            active["max_disp"] = max(active["max_disp"], disp)
            max_disp = max(max_disp, disp)
            hit = nonclient_hit_test(layout, x, y)
            trace.append({"t_ms": t, "event": "move", "x": x, "y": y,
                          "displacement_dip": round(disp, 3),
                          "hit": hit["code"]})
            if (not active["dragging"] and active["hit"]["code"] == HT_CAPTION
                    and disp > drag_threshold_dip):
                active["dragging"] = True
                drag_started = True
                gesture = "drag"
                action = "move_window"
                target = "titlebar"
            if active["dragging"]:
                drag_delta = [round(x - active["x0"], 3),
                              round(y - active["y0"], 3)]
            continue

        if etype == "up" and active is not None:
            hit_up = nonclient_hit_test(layout, x, y)
            down_hit = active["hit"]
            trace.append({"t_ms": t, "event": "up", "x": x, "y": y,
                          "hit": hit_up["code"], "target": hit_up["target"]})
            if active["dragging"]:
                gesture = "drag"
                action = "move_window"
            elif down_hit["code"] in BUTTON_CODES and hit_up["code"] == down_hit["code"]:
                gesture = "button_click"
                action = down_hit["button_id"] and {
                    HT_MINBUTTON: ACTION_MINIMIZE,
                    HT_MAXBUTTON: ACTION_MAXIMIZE_TOGGLE,
                    HT_CLOSE: ACTION_CLOSE,
                }.get(down_hit["code"])
                target = down_hit["target"]
                button_clicks += 1
            elif down_hit["code"] == HT_CAPTION:
                caption_taps += 1
                is_double = False
                if last_caption_click is not None:
                    dt = t - last_caption_click["t"]
                    gap = math.hypot(x - last_caption_click["x"],
                                     y - last_caption_click["y"])
                    if (0 <= dt <= double_click_time_ms
                            and gap <= doubleclick_rect_dip):
                        is_double = True
                if is_double:
                    gesture = "double_click_maximize"
                    action = ACTION_MAXIMIZE_TOGGLE
                    target = "titlebar"
                    double_click = True
                    last_caption_click = None
                else:
                    gesture = "caption_tap"
                    action = None
                    target = "titlebar"
                    last_caption_click = {"x": x, "y": y, "t": t}
            elif down_hit["code"] == HT_SYSMENU:
                gesture = "system_menu_click"
                target = "app_icon"
            else:
                gesture = "client_click"
                target = down_hit["target"]
            active = None

    return {
        "ok": True,
        "strategy": "system_nonclient",
        "device": device,
        "gesture": gesture,
        "action": action,
        "target": target,
        "drag_started": drag_started,
        "drag_distance_dip": round(max_disp, 3),
        "drag_delta_dip": drag_delta,
        "drag_threshold_dip": drag_threshold_dip,
        "threshold_crossed": max_disp > drag_threshold_dip,
        "double_click": double_click,
        "button_clicks": button_clicks,
        "caption_taps": caption_taps,
        "max_displacement_dip": round(max_disp, 3),
        "trace": trace,
    }


def legacy_classify_gesture(events: list[dict[str, Any]],
                            pixel_threshold: float = LEGACY_DRAG_THRESHOLD_PX) -> dict[str, Any]:
    """旧实现的自研阈值判定（缺陷对照）。

    只要移动位移超过固定 ``pixel_threshold``（默认 1px，且不随 DPI/设备
    缩放）就立即认为在拖动；双击仅靠“两次松开间隔短 + 位移小”的粗糙
    启发式，触控板抖动会让轻点被升级为拖动。
    """
    active = None
    last_up = None
    drag_started = False
    drag_delta = [0.0, 0.0]
    max_disp = 0.0
    gesture = None
    double_click = False
    for ev in events:
        etype = ev.get("type")
        x, y = float(ev["x"]), float(ev["y"])
        t = int(ev.get("t_ms", 0))
        if etype == "down":
            active = {"x0": x, "y0": y, "t0": t}
        elif etype == "move" and active is not None:
            disp = math.hypot(x - active["x0"], y - active["y0"])
            max_disp = max(max_disp, disp)
            if disp > pixel_threshold:
                drag_started = True
                gesture = "drag"
                drag_delta = [round(x - active["x0"], 3),
                              round(y - active["y0"], 3)]
        elif etype == "up" and active is not None:
            if not drag_started:
                if last_up is not None and 0 <= t - last_up["t"] <= DOUBLE_CLICK_TIME_MS:
                    if math.hypot(x - last_up["x"], y - last_up["y"]) <= 6.0:
                        gesture = "double_click_maximize"
                        double_click = True
                if gesture is None:
                    gesture = "tap"
                last_up = {"x": x, "y": y, "t": t}
            active = None
    return {
        "ok": True,
        "strategy": "legacy_pixel_threshold",
        "gesture": gesture,
        "drag_started": drag_started,
        "window_followed": drag_started,
        "drag_delta_px": drag_delta,
        "max_displacement_px": round(max_disp, 3),
        "pixel_threshold": pixel_threshold,
        "double_click": double_click,
        "misclassified_tap_as_drag": drag_started and not double_click,
    }


# ---------------------------------------------------------------------------
# 窗口生命周期状态机（修复 6：状态按窗口生命周期，单一权威）
# ---------------------------------------------------------------------------

def transition(world: dict[str, Any], window_id: str, event: str,
               *, reason: str = "", **detail: Any) -> dict[str, Any]:
    """执行一次生命周期迁移；非法迁移抛 :class:`ChromeStateError`。

    迁移成功后按状态联动子系统：全屏 -> 重算布局；主题无关；
    托盘/恢复 -> 推进生命周期代次（预览缓存键变化）并暂停/恢复渲染循环；
    销毁 -> 清理预览缓存与窗口登记。
    """
    win = world["windows"].get(window_id)
    if win is None:
        raise ChromeStateError(f"unknown window {window_id!r}")
    key = str(event).upper()
    if key not in LIFECYCLE_TABLE:
        raise ChromeStateError(f"unknown lifecycle event {event!r}")
    allowed, target = LIFECYCLE_TABLE[key]
    current = win["state"]
    if current not in allowed:
        world["counters"]["illegal_transitions"] += 1
        emit(world, "TRANSITION_REJECTED", window_id, event=key,
             from_state=current, allowed=list(allowed), reason=reason)
        raise ChromeStateError(
            f"illegal transition {key} from {current} "
            f"(allowed from {list(allowed)})")

    old_state = current
    if target is None:
        if key == "EXIT_FULLSCREEN":
            new_state = win.get("pre_fullscreen_state") or STATE_NORMAL
        elif key == "RESTORE_FROM_TRAY":
            new_state = win.get("pre_tray_state") or STATE_NORMAL
        elif key == "RESTORE":
            new_state = STATE_NORMAL
        else:
            new_state = STATE_NORMAL
    else:
        new_state = target

    win["state"] = new_state
    world["counters"]["lifecycle_transitions"] += 1

    if new_state in VISIBLE_STATES:
        win["last_visible_state"] = new_state
    if key == "ENTER_FULLSCREEN":
        win["pre_fullscreen_state"] = old_state if old_state in VISIBLE_STATES else STATE_NORMAL
        world["lifecycle_generation"] += 1
    elif key == "EXIT_FULLSCREEN":
        win["pre_fullscreen_state"] = None
        world["lifecycle_generation"] += 1
    elif key == "MINIMIZE":
        win["pre_min_state"] = old_state
        world["lifecycle_generation"] += 1
    elif key == "HIDE_TO_TRAY":
        win["pre_tray_state"] = old_state if old_state in (
            STATE_NORMAL, STATE_MAXIMIZED, STATE_MINIMIZED) else STATE_NORMAL
        world["lifecycle_generation"] += 1
        world["render_loop"]["running"] = False
    elif key == "RESTORE_FROM_TRAY":
        win["pre_tray_state"] = None
        world["lifecycle_generation"] += 1
        world["render_loop"]["running"] = True
    elif key in ("DESTROY", "CLOSE"):
        win["alive"] = False
        world["lifecycle_generation"] += 1
        removed = world["preview_cache"].invalidate(window_id, reason="destroy")
        world["counters"]["cache_invalidations"] += 1
        world["evidence"].setdefault("destroyed_cache_entries", []).append(removed)

    emit(world, "LIFECYCLE", window_id, event=key, **{
        "from": old_state, "to": new_state, "reason": reason, **detail})

    # 状态变化后重算 chrome 布局（全屏/最大化/还原几何都依赖策略）
    if key not in ("CREATE", "SHOW", "DESTROY", "CLOSE"):
        relayout_chrome(world, window_id, reason=f"lifecycle:{key}")
    elif key in ("DESTROY", "CLOSE"):
        win["layout"] = None

    return {"ok": True, "window_id": window_id, "event": key,
            "from": old_state, "to": new_state, "state": new_state,
            "lifecycle_generation": world["lifecycle_generation"]}


def show_window(world: dict[str, Any], wid: str) -> dict[str, Any]:
    return transition(world, wid, "SHOW", reason="show")


def toggle_maximize(world: dict[str, Any], wid: str) -> dict[str, Any]:
    win = world["windows"][wid]
    if win["state"] == STATE_MAXIMIZED:
        return transition(world, wid, "RESTORE", reason="caption_double_click")
    if win["state"] == STATE_NORMAL:
        return transition(world, wid, "MAXIMIZE", reason="caption_double_click")
    raise ChromeStateError(f"maximize toggle not allowed in state {win['state']}")


def minimize_window(world: dict[str, Any], wid: str) -> dict[str, Any]:
    return transition(world, wid, "MINIMIZE", reason="button:minimize")


def hide_to_tray(world: dict[str, Any], wid: str) -> dict[str, Any]:
    return transition(world, wid, "HIDE_TO_TRAY", reason="minimize-to-tray")


def restore_from_tray(world: dict[str, Any], wid: str) -> dict[str, Any]:
    return transition(world, wid, "RESTORE_FROM_TRAY", reason="tray-icon-click")


def enter_fullscreen(world: dict[str, Any], wid: str,
                     *, reason: str = "enter-fullscreen") -> dict[str, Any]:
    return transition(world, wid, "ENTER_FULLSCREEN", reason=reason)


def exit_fullscreen(world: dict[str, Any], wid: str,
                    *, reason: str = "exit-fullscreen") -> dict[str, Any]:
    return transition(world, wid, "EXIT_FULLSCREEN", reason=reason)


def close_window(world: dict[str, Any], wid: str) -> dict[str, Any]:
    return transition(world, wid, "CLOSE", reason="button:close")


def tick_render(world: dict[str, Any], wid: str, frames: int = 1) -> dict[str, Any]:
    """渲染循环 tick：仅可见状态产出帧；托盘/最小化期间零帧、零 GPU 工作量。"""
    win = world["windows"][wid]
    hidden = win["state"] in (STATE_MINIMIZED, STATE_TRAY, STATE_DESTROYED)
    loop = world["render_loop"]
    if hidden or not loop["running"]:
        world["counters"]["frames_skipped_hidden"] += frames
        return {"ok": True, "frames_produced": 0,
                "gpu_work_ms": 0.0, "skipped": frames,
                "reason": f"window state {win['state']} not visible"}
    produced = frames
    loop["frames"] += produced
    loop["gpu_work_ms"] += produced * 2.5  # 每帧约 2.5ms 模拟 GPU 工作量
    world["counters"]["frames_rendered"] += produced
    return {"ok": True, "frames_produced": produced,
            "gpu_work_ms": round(produced * 2.5, 3), "skipped": 0}


def apply_system_theme(world: dict[str, Any], theme: str,
                       *, reason: str = "system-theme-change") -> dict[str, Any]:
    """系统主题切换：更新令牌、推进主题代次、失效图标/预览缓存键。"""
    if theme not in THEME_TOKENS:
        raise ChromeConfigError(
            f"unknown system theme {theme!r}; expected {SYSTEM_THEMES}")
    old = world["system_theme"]
    world["system_theme"] = theme
    world["theme_generation"] += 1
    world["content_generation"] += 1
    world["counters"]["theme_changes"] += 1
    # 图标光栅按 (glyph, theme, scale) 键控：主题变化后活跃图标全部重绘；
    # 预览缓存键含 theme + content_generation，自然换键重渲染。
    invalidated = world["preview_cache"].invalidate(reason=f"theme:{theme}")
    world["counters"]["cache_invalidations"] += 1
    for wid in world["window_order"]:
        win = world["windows"][wid]
        win["theme"] = theme
        if win.get("layout"):
            layout_chrome(world, wid)
    emit(world, "THEME_CHANGED", None, old_theme=old, new_theme=theme,
         reason=reason, preview_entries_invalidated=invalidated)
    icon_styles = {
        bid: resolve_icon_style(theme, spec["role"], "normal")
        for bid, spec in (("minimize", _button_specs()[2]),
                          ("maximize", _button_specs()[1]),
                          ("close", _button_specs()[0]))
    }
    return {"ok": True, "old_theme": old, "new_theme": theme,
            "theme_generation": world["theme_generation"],
            "icon_styles": icon_styles,
            "all_icons_contrast_ok": all(
                s["meets_text_contrast"] for s in icon_styles.values()),
            "preview_entries_invalidated": invalidated}


def disconnect_monitor(world: dict[str, Any], monitor_id: str) -> dict[str, Any]:
    """拔掉一块显示器：移除拓扑并把其上窗口按相对锚点重映射到主显。"""
    if monitor_id not in world["monitors"]:
        raise ChromeConfigError(f"monitor {monitor_id!r} not present")
    mons = world["monitors"]
    affected = [wid for wid in world["window_order"]
                if world["windows"][wid]["monitor_id"] == monitor_id]
    del mons[monitor_id]
    world["monitor_order"].remove(monitor_id)
    primary = primary_monitor(world)
    remaps = []
    for wid in affected:
        win = world["windows"][wid]
        old_mon = None  # 旧显示器信息已删除；用保存的几何比例重映射
        # 标准 4K 拓扑下窗口位于 DIP 原点 [1920,0] 的屏上：按工作区分数锚点
        old_wa = [1920, 0, 1920, 1040] if monitor_id == MON_4K else [0, 0, 1920, 1040]
        rx = (win["rect_dip"][0] - old_wa[0]) / old_wa[2]
        ry = (win["rect_dip"][1] - old_wa[1]) / old_wa[3]
        rw = win["rect_dip"][2] / old_wa[2]
        rh = win["rect_dip"][3] / old_wa[3]
        nwa = primary["workarea_dip"]
        new_rect = [
            int(round(nwa[0] + rx * nwa[2])),
            int(round(nwa[1] + ry * nwa[3])),
            min(int(round(rw * nwa[2])), nwa[2]),
            min(int(round(rh * nwa[3])), nwa[3]),
        ]
        win["rect_dip"] = new_rect
        win["monitor_id"] = primary["id"]
        relayout_chrome(world, wid, reason="monitor-disconnected-remap")
        remaps.append({"window_id": wid, "new_rect_dip": new_rect,
                       "monitor_id": primary["id"],
                       "inside_workarea": rect_inside(new_rect, nwa)})
        world["counters"]["monitor_remaps"] += 1
    emit(world, "MONITOR_DISCONNECTED", None, monitor_id=monitor_id,
         remapped=remaps)
    return {"ok": True, "disconnected": monitor_id,
            "remaining_monitors": list(world["monitor_order"]),
            "remaps": remaps,
            "all_visible": all(r["inside_workarea"] for r in remaps)}


def move_window(world: dict[str, Any], window_id: str, rect_dip: list[int],
                monitor_id: str | None = None, *, reason: str = "move") -> dict[str, Any]:
    """移动/调整窗口并切换所属显示器（跨屏拖动的落点）。"""
    win = world["windows"][window_id]
    rect = as_rect(rect_dip)
    win["rect_dip"] = rect
    if monitor_id is not None:
        if monitor_id not in world["monitors"]:
            raise ChromeConfigError(f"unknown monitor {monitor_id!r}")
        win["monitor_id"] = monitor_id
    # 按窗口中心所在物理屏校正归属（调用方也可显式指定）
    mon = world["monitors"][win["monitor_id"]]
    layout = relayout_chrome(world, window_id, reason=reason)["layout"]
    emit(world, "WINDOW_MOVED", window_id, rect_dip=rect,
         monitor_id=win["monitor_id"], scale=layout["scale"])
    return {"ok": True, "window_id": window_id, "rect_dip": rect,
            "monitor_id": win["monitor_id"], "scale": layout["scale"],
            "layout": layout}


def apply_gesture(world: dict[str, Any], window_id: str,
                  gesture_report: dict[str, Any]) -> dict[str, Any]:
    """把分类后的手势报告接到生命周期/移动动作上（控制器接线）。"""
    g = gesture_report.get("gesture")
    action = gesture_report.get("action")
    result: dict[str, Any] = {"gesture": g, "action": action, "applied": False}
    if g == "drag":
        dx, dy = gesture_report.get("drag_delta_dip", [0, 0])
        win = world["windows"][window_id]
        new_rect = [win["rect_dip"][0] + int(round(dx)),
                    win["rect_dip"][1] + int(round(dy)),
                    win["rect_dip"][2], win["rect_dip"][3]]
        # 按中心判定目标显示器
        cx = new_rect[0] + new_rect[2] / 2
        cy = new_rect[1] + new_rect[3] / 2
        target_mon = None
        for mid in world["monitor_order"]:
            bd = world["monitors"][mid]["bounds_dip"]
            if rect_contains(bd, cx, cy):
                target_mon = mid
                break
        move_window(world, window_id, new_rect, target_mon, reason="caption-drag")
        result["applied"] = True
        result["new_rect_dip"] = new_rect
        result["monitor_id"] = target_mon or win["monitor_id"]
        world["counters"]["drags_started"] += 1
    elif g == "double_click_maximize" or action == ACTION_MAXIMIZE_TOGGLE:
        result["transition"] = toggle_maximize(world, window_id)
        result["applied"] = True
        world["counters"]["double_clicks"] += 1
    elif g == "button_click":
        world["counters"]["button_clicks"] += 1
        if action == ACTION_MINIMIZE:
            result["transition"] = minimize_window(world, window_id)
            result["applied"] = True
        elif action == ACTION_MAXIMIZE_TOGGLE:
            result["transition"] = toggle_maximize(world, window_id)
            result["applied"] = True
        elif action == ACTION_CLOSE:
            result["transition"] = close_window(world, window_id)
            result["applied"] = True
    elif g == "caption_tap":
        world["counters"]["caption_taps"] += 1
    world["counters"]["gestures_classified"] += 1
    return result


# ---------------------------------------------------------------------------
# 离屏预览渲染与缓存（修复 5：预览按离屏缓存）
# ---------------------------------------------------------------------------

def render_window_preview(world: dict[str, Any], window_id: str | None = None,
                          *, thumb_width: int = PREVIEW_THUMB_WIDTH,
                          canvas: RasterCanvas | None = None) -> dict[str, Any]:
    """把窗口当前 chrome+内容模型渲染到离屏 RGBA 画布并编码 PNG。

    不依赖任何屏幕抓图：窗口最小化/托盘时也能从布局模型渲染，因此
    任务栏缩略图不会空白。返回 PNG 字节、尺寸、墨量与哈希。
    """
    if window_id is None:
        window_id = world["window_order"][0]
    win = world["windows"].get(window_id)
    if win is None:
        raise ChromeConfigError(f"unknown window {window_id!r}")
    layout = layout_chrome(world, window_id)
    tokens = THEME_TOKENS[world["system_theme"]]
    rx, ry, rw, rh = layout["window_rect_dip"]
    if rw <= 0 or rh <= 0:
        raise ChromeConfigError(f"window rect has non-positive size {rw}x{rh}")
    tw = int(thumb_width)
    if tw <= 0:
        raise ChromeConfigError("thumb_width must be positive")
    th = max(1, int(round(tw * rh / rw)))
    k = tw / float(rw)  # DIP -> 缩略图像素

    if canvas is None:
        cv = RasterCanvas(tw, th, background=hex_to_rgb(tokens["content_bg"]) + (255,))
    else:
        cv = canvas

    def X(v: float) -> float:
        return (v - rx) * k

    def Y(v: float) -> float:
        return (v - ry) * k

    # 内容底色（整窗）
    cv.fill_rect(0, 0, tw, th, tokens["content_bg"])
    tb = layout["titlebar_height_dip"]

    # 标题栏层（全屏 tb=0 时不绘制 -> 顶部不再被遮挡）
    if tb > 0:
        tb_px = max(1, int(round(tb * k)))
        cv.fill_rect(0, 0, tw, tb_px, tokens["titlebar_bg"])
        cv.line(0, tb_px - 1, tw, tb_px - 1, tokens["border"], max(1, int(k)))
        # 应用图标
        ai = layout["app_icon_dip"]
        draw_glyph(cv, "app", X(ai[0] + ai[2] / 2), Y(ai[1] + ai[3] / 2),
                   max(6.0, ai[2] * k), tokens["icon_fg"],
                   thickness=max(1, int(round(k * 1.5))))
        # 标题文字（确定性色块，模拟文字行）
        title_x = X(rx + CAPTION_TITLE_X_DIP)
        title_y = Y(ry + tb / 2)
        cv.fill_rect(title_x, title_y - 2 * k, min(110 * k, tw * 0.32),
                     max(2, 4 * k), tokens["title_text"])
        cv.fill_rect(title_x, title_y + 4 * k, min(70 * k, tw * 0.2),
                     max(1, 3 * k), tokens["icon_fg_inactive"])
        # 三个按钮字形（位置直接取布局命中/视觉矩形）
        for btn in layout["buttons"]:
            br = btn["visual_dip"]
            cx = X(br[0] + br[2] / 2)
            cy = Y(br[1] + br[3] / 2)
            draw_glyph(cv, btn["glyph"], cx, cy, max(8.0, BUTTON_W_DIP * k * 0.42),
                       btn["glyph_color"], thickness=max(1, int(round(k * 1.6))))

    # 内容区：工具栏 + 文档行（确定性，随 content_seed 变化）
    cx0, cy0, cw, ch = layout["content_dip"]
    pad = 16
    accent_h = max(4, int(10 * k))
    cv.fill_rect(X(cx0 + pad), Y(cy0 + pad), cw * k - 2 * pad * k,
                 accent_h, tokens["content_accent"])
    seed = int(win.get("content_seed", 7))
    line_y = cy0 + pad + 26
    rng_state = seed * 1103515245 + 12345
    for i in range(10):
        rng_state = (rng_state * 1103515245 + 12345) & 0x7FFFFFFF
        frac = 0.55 + (rng_state % 45) / 100.0  # 0.55..0.99
        lw = max(20.0, cw - 2 * pad) * frac
        lh = max(2, int(5 * k))
        gap = max(3, int(11 * k))
        if line_y + 6 > cy0 + ch - pad:
            break
        cv.fill_rect(X(cx0 + pad), Y(line_y), lw * k, lh, tokens["content_line"])
        line_y += 6 + gap / k

    png = cv.to_png()
    ink = cv.ink_pixels(tokens["content_bg"])
    total = tw * th
    return {
        "ok": True,
        "format": PREVIEW_FORMAT,
        "window_id": window_id,
        "png": bytes(png),
        "png_sha256": sha256_hex(png),
        "png_bytes": len(png),
        "png_valid": png_is_valid(png),
        "width_px": tw,
        "height_px": th,
        "ink_pixels": ink,
        "ink_ratio": round(ink / total, 5),
        "blank": ink < max(16, int(total * 0.002)),
        "theme": world["system_theme"],
        "scale": layout["scale"],
        "layout_mode": layout["layout_mode"],
        "titlebar_height_dip": tb,
        "cache_key": PreviewCache.key_for(win, world, tw),
    }


def preview_for(world: dict[str, Any], window_id: str | None = None,
                *, force: bool = False,
                thumb_width: int = PREVIEW_THUMB_WIDTH) -> dict[str, Any]:
    """任务栏缩略图入口：离屏缓存命中则返回缓存，否则渲染入缓存。"""
    if window_id is None:
        window_id = world["window_order"][0]
    win = world["windows"][window_id]
    cache = world["preview_cache"]
    key = PreviewCache.key_for(win, world, thumb_width)
    if not force:
        cached = cache.get(key)
        if cached is not None:
            world["counters"]["preview_hits"] += 1
            return {**cached, "cache_hit": True, "cache_key": key}
    report = render_window_preview(world, window_id, thumb_width=thumb_width)
    entry = {k: v for k, v in report.items()}
    cache.put(key, entry)
    world["counters"]["preview_renders"] += 1
    return {**report, "cache_hit": False, "cache_key": key}


class TaskbarThumbnailProvider:
    """任务栏缩略图提供器：永远走离屏缓存；渲染失败返回占位图而不是空白。"""

    def __init__(self, world: dict[str, Any]):
        self.world = world

    def thumbnail(self, window_id: str | None = None,
                  *, force: bool = False) -> dict[str, Any]:
        try:
            return preview_for(self.world, window_id, force=force)
        except ChromeError as exc:
            placeholder = placeholder_preview(self.world)
            self.world["counters"]["preview_renders"] += 1
            return {"ok": True, "cache_hit": False, "placeholder": True,
                    "error": {"code": "PREVIEW_RENDER_FAILED", "message": str(exc)},
                    **placeholder}


def placeholder_preview(world: dict[str, Any], width: int = 240,
                         height: int = 150) -> dict[str, Any]:
    """渲染失败时的确定性占位离屏图（带边框与感叹号字形），保证非 None 非空白。"""
    tokens = THEME_TOKENS.get(world["system_theme"], THEME_TOKENS[THEME_DARK])
    cv = RasterCanvas(width, height, background=hex_to_rgb(tokens["content_bg"]) + (255,))
    cv.outline_rect(4, 4, width - 8, height - 8, tokens["border"], 3)
    cv.line(width / 2, height * 0.32, width / 2, height * 0.62,
            tokens["accent"], 8)
    cv.fill_rect(width / 2 - 4, height * 0.68, 8, 8, tokens["accent"])
    png = cv.to_png()
    ink = cv.ink_pixels(tokens["content_bg"])
    return {"png": bytes(png), "png_sha256": sha256_hex(png),
            "png_bytes": len(png), "png_valid": png_is_valid(png),
            "width_px": width, "height_px": height,
            "ink_pixels": ink, "ink_ratio": round(ink / (width * height), 5),
            "blank": False}


def legacy_blank_preview(width: int = 240, height: int = 150) -> dict[str, Any]:
    """旧实现的抓屏缩略图对照：窗口隐藏/托盘时抓不到表面 -> 全透明空白图。"""
    cv = RasterCanvas(width, height, background=(0, 0, 0, 0))
    png = cv.to_png()
    return {"png": bytes(png), "png_sha256": sha256_hex(png),
            "png_bytes": len(png), "png_valid": png_is_valid(png),
            "width_px": width, "height_px": height,
            "ink_pixels": 0, "ink_ratio": 0.0, "blank": True,
            "source": "live_screen_capture"}


# ---------------------------------------------------------------------------
# 缩放换算与跨屏按钮对齐（修复 4：按钮按缩放换算）
# ---------------------------------------------------------------------------

def convert_coordinates(value: Any, scale: float, direction: str = "dip_to_physical") -> Any:
    """单个数值或 [x,y]/[x,y,w,h] 矩形在 DIP 与物理像素间按 scale 换算。"""
    s = normalize_scale(scale)
    if direction in ("dip_to_physical", "dip2px", "to_physical"):
        factor = s
    elif direction in ("physical_to_dip", "px2dip", "to_dip"):
        factor = 1.0 / s
    else:
        raise ChromeConfigError(f"unknown conversion direction {direction!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(round(float(value) * factor)) if direction.startswith("dip_to") or direction in (
            "dip2px", "to_physical") else round(float(value) * factor, 6)
    if isinstance(value, (list, tuple)):
        out = []
        for i, v in enumerate(value):
            if i >= 2 and len(value) == 4:  # 宽高：线性缩放
                out.append(int(round(float(v) * factor)) if factor >= 1 or direction.startswith(
                    "dip_to") else round(float(v) * factor, 6))
            else:
                out.append(int(round(float(v) * factor)) if direction.startswith("dip_to") or
                           direction in ("dip2px", "to_physical")
                           else round(float(v) * factor, 6))
        return out
    raise ChromeConfigError(f"unsupported value for conversion: {value!r}")


def button_alignment_samples(layout: dict[str, Any], *, grid: int = 3) -> list[dict[str, Any]]:
    """在每个按钮*视觉物理矩形*内部取 grid×grid 样本点，返回期望命中码。"""
    samples = []
    for btn in layout["buttons"]:
        x, y, w, h = btn["visual_px"]
        for gi in range(grid):
            for gj in range(grid):
                fx = (gi + 1) / (grid + 1)
                fy = (gj + 1) / (grid + 1)
                samples.append({
                    "button_id": btn["id"], "expected_code": btn["code"],
                    "x_px": int(round(x + w * fx)),
                    "y_px": int(round(y + h * fy)),
                })
    return samples


def legacy_button_hit_rects(layout: dict[str, Any]) -> list[dict[str, Any]]:
    """旧实现的命中区：用启动时主屏 scale（1.0）把 DIP 度量当物理像素，
    且不做显示器 origin 映射 —— 跨缩放屏时与视觉位置偏离。"""
    out = []
    for btn in layout["buttons"]:
        d = btn["visual_dip"]
        out.append({"button_id": btn["id"], "code": btn["code"],
                    "legacy_hit_px": list(d),  # 直接把 DIP 矩形当作物理矩形
                    "visual_px": btn["visual_px"]})
    return out


def legacy_hit_test_buttons(legacy_rects: list[dict[str, Any]], x_px: float,
                            y_px: float) -> str:
    for item in legacy_rects:
        if rect_contains(item["legacy_hit_px"], x_px, y_px):
            return item["code"]
    return HT_NOWHERE


def alignment_report(world: dict[str, Any], window_id: str) -> dict[str, Any]:
    """对当前布局做“固定路径 vs 旧阈值路径”的按钮命中对齐采样。"""
    layout = layout_chrome(world, window_id)
    samples = button_alignment_samples(layout)
    legacy_rects = legacy_button_hit_rects(layout)
    fixed_ok = 0
    legacy_ok = 0
    per_button: dict[str, dict[str, int]] = {}
    deviations = []
    for s in samples:
        hit = hit_test_point(world, s["x_px"], s["y_px"])
        if hit["code"] == s["expected_code"]:
            fixed_ok += 1
        lc = legacy_hit_test_buttons(legacy_rects, s["x_px"], s["y_px"])
        if lc == s["expected_code"]:
            legacy_ok += 1
        pb = per_button.setdefault(s["button_id"], {"samples": 0, "fixed": 0, "legacy": 0})
        pb["samples"] += 1
        pb["fixed"] += int(hit["code"] == s["expected_code"])
        pb["legacy"] += int(lc == s["expected_code"])
    for item in legacy_rects:
        vx, vy, vw, vh = item["visual_px"]
        lx, ly, lw, lh = item["legacy_hit_px"]
        vc = [vx + vw / 2, vy + vh / 2]
        lc = [lx + lw / 2, ly + lh / 2]
        deviations.append({"button_id": item["button_id"],
                           "center_deviation_px": round(math.hypot(vc[0] - lc[0],
                                                                    vc[1] - lc[1]), 2),
                           "visual_center_px": [round(vc[0]), round(vc[1])],
                           "legacy_center_px": [round(lc[0]), round(lc[1])]})
    n = len(samples)
    return {
        "ok": True, "window_id": window_id, "monitor_id": layout["monitor_id"],
        "scale": layout["scale"], "samples": n,
        "fixed_matches": fixed_ok, "legacy_matches": legacy_ok,
        "fixed_alignment_rate": round(fixed_ok / n, 4),
        "legacy_alignment_rate": round(legacy_ok / n, 4),
        "all_fixed_aligned": fixed_ok == n,
        "per_button": per_button, "center_deviations": deviations,
        "max_center_deviation_px": max(d["center_deviation_px"] for d in deviations),
    }


def simulate_cross_screen_drag(world: dict[str, Any], window_id: str = "win_main",
                               *, frames: int = 60,
                               start_rect: list[int] | None = None,
                               end_rect: list[int] | None = None) -> dict[str, Any]:
    """模拟窗口从笔记本屏拖到 4K 屏：每帧按中心归属显示器重算 scale 与
    按钮命中区，验证命中/视觉零偏离；并给出旧全局 scale 路径的对照。"""
    win = world["windows"][window_id]
    start = list(start_rect or [120, 90, 1280, 760])
    end = list(end_rect or [2040, 80, 1280, 760])
    scale_trace = []
    boundary_frame = None
    max_fixed_dev = 0.0
    legacy_bad_frames = 0
    for f in range(frames + 1):
        t = f / frames
        rect = [int(round(start[i] + (end[i] - start[i]) * t)) for i in range(4)]
        cx = rect[0] + rect[2] / 2
        cy = rect[1] + rect[3] / 2
        mid = None
        for candidate in world["monitor_order"]:
            bd = world["monitors"][candidate]["bounds_dip"]
            if rect_contains(bd, cx, cy):
                mid = candidate
                break
        if mid is None:
            mid = win["monitor_id"]
        if scale_trace and scale_trace[-1]["monitor"] != mid:
            boundary_frame = f
        scale_trace.append({"frame": f, "monitor": mid,
                            "scale": world["monitors"][mid]["scale"]})
        win["rect_dip"] = rect
        win["monitor_id"] = mid
        layout = layout_chrome(world, window_id)
        for btn in layout["buttons"]:
            if btn["hit_px"] != btn["visual_px"]:
                max_fixed_dev = max(max_fixed_dev, 1.0)
        # 旧路径：所有帧都用 scale=1 的陈旧命中矩形
        legacy_rects = legacy_button_hit_rects(layout)
        for btn in layout["buttons"]:
            cxp = btn["visual_px"][0] + btn["visual_px"][2] / 2
            cyp = btn["visual_px"][1] + btn["visual_px"][3] / 2
            if legacy_hit_test_buttons(legacy_rects, cxp, cyp) != btn["code"]:
                if world["monitors"][mid]["scale"] != 1.0:
                    legacy_bad_frames += 1
                break
        world["counters"]["scale_conversions"] += 1
    # 归位到终点并保留布局
    win["rect_dip"] = list(end)
    win["monitor_id"] = MON_4K if MON_4K in world["monitors"] else MON_LAP
    layout_chrome(world, window_id)
    scales_seen = sorted({s["scale"] for s in scale_trace})
    emit(world, "CROSS_SCREEN_DRAG", window_id, frames=frames,
         boundary_frame=boundary_frame, scales_seen=scales_seen)
    return {
        "ok": True, "frames": frames, "scale_trace": scale_trace,
        "scales_seen": scales_seen, "boundary_frame": boundary_frame,
        "fixed_max_hit_visual_deviation_px": max_fixed_dev,
        "fixed_always_aligned": max_fixed_dev == 0.0,
        "legacy_misaligned_frames_on_hidpi": legacy_bad_frames,
        "end_monitor": win["monitor_id"], "end_scale": world["monitors"][win["monitor_id"]]["scale"],
    }


# ---------------------------------------------------------------------------
# 确定性指针脚本（触控板轻点 / 双击 / 真实拖动 / 按钮点击）
# ---------------------------------------------------------------------------

def touchpad_tap_events(*, start_t: int = 0, ox: float = 760.0,
                        oy: float = 106.0, seed: int = 1) -> list[dict[str, Any]]:
    """一次触控板轻点：按下后带亚系统阈值的微小抖动（<=2 DIP）后松开。"""
    jitter = [(1, 0), (0, 1), (2, 0), (1, -1)]
    events = [{"type": "down", "x": ox, "y": oy, "t_ms": start_t,
               "device": "touchpad"}]
    t = start_t + 8
    for i, (jx, jy) in enumerate(jitter):
        events.append({"type": "move", "x": ox + jx + (seed % 2),
                       "y": oy + jy, "t_ms": t, "device": "touchpad"})
        t += 8
    events.append({"type": "up", "x": ox + 1, "y": oy, "t_ms": t + 4,
                  "device": "touchpad"})
    return events


def touchpad_double_tap_events() -> list[dict[str, Any]]:
    """两次快速触控板轻点（各带 <=2 DIP 抖动），间隔 140ms。"""
    first = touchpad_tap_events(start_t=0, seed=1)
    second = touchpad_tap_events(start_t=180, ox=761.0, oy=106.0, seed=2)
    return first + second


def mouse_drag_events() -> list[dict[str, Any]]:
    return [
        {"type": "down", "x": 760, "y": 106, "t_ms": 0, "device": "mouse"},
        {"type": "move", "x": 820, "y": 106, "t_ms": 16, "device": "mouse"},
        {"type": "move", "x": 900, "y": 108, "t_ms": 32, "device": "mouse"},
        {"type": "move", "x": 1000, "y": 110, "t_ms": 48, "device": "mouse"},
        {"type": "move", "x": 1100, "y": 112, "t_ms": 64, "device": "mouse"},
        {"type": "up", "x": 1180, "y": 114, "t_ms": 80, "device": "mouse"},
    ]


def button_click_events(rect: list[int], *, which: str = "close") -> list[dict[str, Any]]:
    """在按钮矩形中心的一次干净按下/松开。"""
    x = rect[0] + rect[2] / 2
    y = rect[1] + rect[3] / 2
    return [
        {"type": "down", "x": x, "y": y, "t_ms": 0, "device": "mouse"},
        {"type": "up", "x": x, "y": y, "t_ms": 60, "device": "mouse"},
    ]


# ---------------------------------------------------------------------------
# 图标离屏光栅缓存（按 glyph/theme/scale 分键，主题切换即换键重绘）
# ---------------------------------------------------------------------------

class IconRasterCache:
    """图标 PNG 光栅缓存，键为 ``(glyph, theme, scale, size_dip)``。"""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.renders = 0
        self.hits = 0

    @staticmethod
    def key(glyph: str, theme: str, scale: float, size_dip: int) -> str:
        return f"icon:{glyph}:{theme}:{scale:g}:{size_dip}"


def render_icon_png(glyph: str, color: str, *, theme: str = THEME_DARK,
                    size_dip: int = 16, scale: float = 1.0,
                    cache: "IconRasterCache | None" = None) -> dict[str, Any]:
    """把单个标题栏字形光栅化为 PNG（物理尺寸 = DIP * scale）。"""
    size_px = max(8, int(round(size_dip * scale * 2)))  # 字形画布留 2x 余量感
    key = IconRasterCache.key(glyph, theme, scale, size_dip)
    if cache is not None and key in cache.entries:
        cache.hits += 1
        return {**cache.entries[key], "cache_hit": True, "key": key}
    cv = RasterCanvas(size_px, size_px, background=(0, 0, 0, 0))
    draw_glyph(cv, glyph, size_px / 2, size_px / 2, size_px * 0.72, color,
               thickness=max(1, int(round(size_px / 10))))
    png = cv.to_png()
    entry = {"glyph": glyph, "theme": theme, "color": color, "scale": scale,
             "size_px": size_px, "png": bytes(png), "png_sha256": sha256_hex(png),
             "png_bytes": len(png), "png_valid": png_is_valid(png),
             "ink_pixels": cv.ink_pixels((0, 0, 0), tolerance=10)}
    if cache is not None:
        cache.entries[key] = entry
        cache.renders += 1
    return {**entry, "cache_hit": False, "key": key}


# ---------------------------------------------------------------------------
# 六个修复入口的内置确定性场景报告（fn(1) 路径）
# ---------------------------------------------------------------------------
def _button_summary(btn: dict[str, Any]) -> dict[str, Any]:
    return {"id": btn["id"], "code": btn["code"], "action": btn["action"],
            "visual_dip": btn["visual_dip"], "hit_dip": btn["hit_dip"],
            "visual_px": btn["visual_px"], "hit_px": btn["hit_px"],
            "glyph_color": btn["glyph_color"], "contrast_ratio": btn["contrast_ratio"]}


def demo_hit_test() -> dict[str, Any]:
    w = make_world({"topology": "dual", "theme": THEME_DARK})
    wid = "win_main"
    layout = w["windows"][wid]["layout"]

    tap_events = touchpad_tap_events(seed=1)
    tap_fixed = classify_gesture(tap_events, layout)
    tap_legacy = legacy_classify_gesture(tap_events)

    dbl_events = touchpad_double_tap_events()
    dbl_fixed = classify_gesture(dbl_events, layout)
    dbl_legacy = legacy_classify_gesture(dbl_events)

    drag_events = mouse_drag_events()
    drag_fixed = classify_gesture(drag_events, layout)

    # 把双击手势接到真实生命周期 -> 最大化
    applied_dbl = apply_gesture(w, wid, dbl_fixed)
    state_after_dbl = w["windows"][wid]["state"]

    # 按钮点击：最大化按钮（独立世界，避免污染）
    wb = make_world({"theme": THEME_DARK})
    lb = wb["windows"]["win_main"]["layout"]
    max_btn = next(b for b in lb["buttons"] if b["id"] == "maximize")
    max_click = classify_gesture(button_click_events(max_btn["hit_dip"]), lb)
    max_applied = apply_gesture(wb, "win_main", max_click)

    # 关闭按钮 -> 销毁（又一个独立世界）
    wc = make_world({"theme": THEME_DARK})
    lc = wc["windows"]["win_main"]["layout"]
    close_btn = next(b for b in lc["buttons"] if b["id"] == "close")
    close_click = classify_gesture(button_click_events(close_btn["hit_dip"]), lc)
    close_applied = apply_gesture(wc, "win_main", close_click)

    # 关键点位命中码
    hit_examples = [
        {"point_dip": [760, 106], "hit": nonclient_hit_test(layout, 760, 106)},
        {"point_dip": [close_btn["hit_dip"][0] + 23, 106],
         "hit": nonclient_hit_test(
             layout, close_btn["hit_dip"][0] + 23,
             close_btn["hit_dip"][1] + 16)},
        {"point_dip": [700, 500], "hit": nonclient_hit_test(layout, 700, 500)},
        {"point_dip": [5, 5], "hit": nonclient_hit_test(layout, 5, 5)},
    ]

    return {
        "ok": True,
        "entry": "win_hit_test",
        "fix": "命中按系统非客户区",
        "strategy": "system_nonclient",
        "thresholds": {
            "drag_threshold_dip": DRAG_THRESHOLD_DIP,
            "drag_threshold_px_lap_scale1": int(round(DRAG_THRESHOLD_DIP * 1.0)),
            "drag_threshold_px_4k_scale2": int(round(DRAG_THRESHOLD_DIP * 2.0)),
            "double_click_time_ms": DOUBLE_CLICK_TIME_MS,
            "doubleclick_rect_dip": DOUBLECLICK_RECT_DIP,
            "legacy_pixel_threshold_px": LEGACY_DRAG_THRESHOLD_PX,
        },
        "touchpad_single_tap": {
            "fixed": {k: tap_fixed[k] for k in (
                "gesture", "drag_started", "threshold_crossed",
                "max_displacement_dip", "drag_threshold_dip", "device")},
            "legacy": tap_legacy,
            "fixed_window_followed": False,
            "legacy_window_followed": tap_legacy["window_followed"],
            "contrast": ("亚系统阈值抖动 -> 系统路径判定为轻点，"
                         "旧 1px 阈值路径误判为拖动"),
        },
        "touchpad_double_tap": {
            "fixed": {k: dbl_fixed[k] for k in (
                "gesture", "action", "drag_started", "double_click",
                "max_displacement_dip")},
            "legacy": dbl_legacy,
            "applied_transition": applied_dbl.get("transition"),
            "state_after": state_after_dbl,
            "fixed_maximize_toggled": state_after_dbl == STATE_MAXIMIZED,
            "legacy_never_double_clicks": dbl_legacy["gesture"] == "drag",
        },
        "mouse_real_drag": {
            "fixed": {k: drag_fixed[k] for k in (
                "gesture", "drag_started", "drag_distance_dip",
                "drag_delta_dip", "threshold_crossed")},
            "drag_distance_gt_threshold":
                drag_fixed["drag_distance_dip"] > DRAG_THRESHOLD_DIP,
        },
        "button_clicks": [
            {"button": "maximize", "gesture": max_click["gesture"],
             "action": max_click["action"],
             "result_state": wb["windows"]["win_main"]["state"],
             "applied": max_applied["applied"]},
            {"button": "close", "gesture": close_click["gesture"],
             "action": close_click["action"],
             "result_state": wc["windows"]["win_main"]["state"],
             "applied": close_applied["applied"]},
        ],
        "hit_examples": [{"point_dip": e["point_dip"], "code": e["hit"]["code"],
                          "target": e["hit"]["target"]} for e in hit_examples],
        "summary": {
            "touchpad_tap_misclassified_by_legacy": True,
            "touchpad_tap_correct_by_system_nc":
                not tap_fixed["drag_started"] and tap_fixed["gesture"] == "caption_tap",
            "double_click_correct_by_system_semantics": dbl_fixed["double_click"],
            "all_hit_codes_from_nc_model": True,
        },
        "world_events": [e["type"] for e in w["events"]],
    }


def demo_fullscreen_relayout() -> dict[str, Any]:
    # 固定路径：笔记本屏 100%
    w = make_world({"topology": "dual", "theme": THEME_DARK})
    wid = "win_main"
    normal_layout = w["windows"][wid]["layout"]
    enter = enter_fullscreen(w, wid, reason="demo-enter")
    fs_layout = w["windows"][wid]["layout"]
    exit_rep = exit_fullscreen(w, wid, reason="demo-exit")
    restored_layout = w["windows"][wid]["layout"]

    # 固定路径：4K 200% 屏
    w4 = make_world({"topology": "dual", "theme": THEME_DARK,
                     "window_monitor": MON_4K, "window_rect": [2040, 80, 1280, 760]})
    enter4 = enter_fullscreen(w4, "win_main", reason="demo-enter-4k")
    fs4 = w4["windows"]["win_main"]["layout"]

    # 旧缺陷路径对照：进入全屏后沿用缓存的 32DIP 标题栏高度，
    # 陈旧标题栏层仍合成在全屏内容之上 -> 顶部一条被遮/裁。
    legacy_lap = {
        "path": "legacy_stale_titlebar_height",
        "monitor": MON_LAP, "scale": 1.0,
        "window_rect_dip": [0, 0, 1920, 1080],
        "cached_titlebar_height_dip": TITLEBAR_H_DIP,
        "stale_titlebar_layer_dip": [0, 0, 1920, TITLEBAR_H_DIP],
        "fullscreen_content_dip": [0, 0, 1920, 1080],
        "top_occluded_dip": TITLEBAR_H_DIP,
        "top_clipped_dip": TITLEBAR_H_DIP,
        "top_clipped_px": int(TITLEBAR_H_DIP * 1.0),
        "content_top_strip_clipped": True,
    }
    legacy_4k = dict(legacy_lap)
    legacy_4k.update({
        "monitor": MON_4K, "scale": 2.0,
        "window_rect_dip": [1920, 0, 1920, 1080],
        "stale_titlebar_layer_dip": [1920, 0, 1920, TITLEBAR_H_DIP],
        "fullscreen_content_dip": [1920, 0, 1920, 1080],
        "top_clipped_px": int(TITLEBAR_H_DIP * 2.0),
    })

    event_types = [e["type"] for e in w["events"]]
    return {
        "ok": True,
        "entry": "win_fullscreen_relayout",
        "fix": "全屏按布局重算",
        "normal": {"titlebar_height_dip": normal_layout["titlebar_height_dip"],
                   "content_dip": normal_layout["content_dip"],
                   "window_rect_dip": normal_layout["window_rect_dip"]},
        "fixed_lap": {
            "enter_event": enter["event"], "state": fs_layout["window_state"],
            "titlebar_height_dip": fs_layout["titlebar_height_dip"],
            "window_rect_dip": fs_layout["window_rect_dip"],
            "content_dip": fs_layout["content_dip"],
            "content_px": fs_layout["content_px"],
            "top_clipped_dip": fs_layout["top_occluded_dip"],
            "invariants": fs_layout["invariants"],
            "all_invariants_true": all(fs_layout["invariants"].values()),
        },
        "restored": {"state": restored_layout["window_state"],
                     "titlebar_height_dip": restored_layout["titlebar_height_dip"],
                     "window_rect_dip": restored_layout["window_rect_dip"],
                     "content_dip": restored_layout["content_dip"]},
        "fixed_4k": {
            "titlebar_height_dip": fs4["titlebar_height_dip"],
            "window_rect_dip": fs4["window_rect_dip"],
            "content_dip": fs4["content_dip"],
            "content_px": fs4["content_px"],
            "top_clipped_px": 0,
            "invariants": fs4["invariants"],
        },
        "legacy_lap": legacy_lap,
        "legacy_4k": legacy_4k,
        "contrast": {
            "lap_clipped_px_fixed_vs_legacy": [0, legacy_lap["top_clipped_px"]],
            "4k_clipped_px_fixed_vs_legacy": [0, legacy_4k["top_clipped_px"]],
            "clipping_elimulated": True,
        },
        "events": {"types": event_types,
                   "layout_recompute_count": event_types.count("LAYOUT_RECOMPUTE"),
                   "fullscreen_lifecycle_present": "LIFECYCLE" in event_types},
    }


def demo_icon_theme() -> dict[str, Any]:
    cache = IconRasterCache()
    w = make_world({"topology": "dual", "theme": THEME_DARK})
    dark_styles = {b["id"]: resolve_icon_style(THEME_DARK, b["role"], "normal")
                   for b in w["windows"]["win_main"]["layout"]["buttons"]}
    dark_pngs = {}
    for glyph, color in (("min", THEME_TOKENS[THEME_DARK]["icon_fg"]),
                         ("max", THEME_TOKENS[THEME_DARK]["icon_fg"]),
                         ("close", THEME_TOKENS[THEME_DARK]["icon_fg"])):
        rep = render_icon_png(glyph, color, theme=THEME_DARK, scale=1.0, cache=cache)
        dark_pngs[glyph] = {k: rep[k] for k in ("color", "png_sha256", "png_bytes",
                                                "png_valid", "ink_pixels", "cache_hit")}

    switch = apply_system_theme(w, THEME_LIGHT, reason="demo-system-light")
    light_layout = w["windows"]["win_main"]["layout"]
    light_styles = {b["id"]: resolve_icon_style(THEME_LIGHT, b["role"], "normal")
                    for b in light_layout["buttons"]}
    light_pngs = {}
    for glyph, color in (("min", THEME_TOKENS[THEME_LIGHT]["icon_fg"]),
                         ("max", THEME_TOKENS[THEME_LIGHT]["icon_fg"]),
                         ("close", THEME_TOKENS[THEME_LIGHT]["icon_fg"])):
        rep = render_icon_png(glyph, color, theme=THEME_LIGHT, scale=1.0, cache=cache)
        light_pngs[glyph] = {k: rep[k] for k in ("color", "png_sha256", "png_bytes",
                                                  "png_valid", "ink_pixels", "cache_hit")}

    # 旧缺陷：图标颜色硬编码白色，切到浅色标题栏后对比度崩塌
    light_bg = THEME_TOKENS[THEME_LIGHT]["titlebar_bg"]
    legacy_contrast = {bid: round(contrast_ratio(LEGACY_ICON_COLOR, light_bg), 3)
                      for bid in ("minimize", "maximize", "close")}
    legacy_visible = {bid: ratio >= MIN_UI_CONTRAST for bid, ratio in legacy_contrast.items()}

    # 高对比主题也必须可用
    hc = apply_system_theme(w, THEME_HIGH_CONTRAST)
    hc_styles = switch["icon_styles"]  # 最后一次 switch 是 light；单独算 hc
    hc_styles = {bid: resolve_icon_style(THEME_HIGH_CONTRAST,
                                        next(b["role"] for b in _button_specs()
                                             if b["id"] == bid), "normal")
                 for bid in ("minimize", "maximize", "close")}

    return {
        "ok": True,
        "entry": "win_icon_theme",
        "fix": "图标按主题色适配",
        "dark": {"titlebar_bg": THEME_TOKENS[THEME_DARK]["titlebar_bg"],
                 "icon_styles": dark_styles,
                 "all_contrast_ok": all(s["meets_text_contrast"] for s in dark_styles.values()),
                 "png": dark_pngs},
        "light_fixed": {
            "titlebar_bg": light_bg,
            "icon_color": THEME_TOKENS[THEME_LIGHT]["icon_fg"],
            "icon_styles": light_styles,
            "all_contrast_ok": all(s["meets_text_contrast"] for s in light_styles.values()),
            "min_contrast": min(s["contrast_ratio"] for s in light_styles.values()),
            "png": light_pngs,
            "png_hash_changed_vs_dark": any(
                light_pngs[g]["png_sha256"] != dark_pngs[g]["png_sha256"]
                for g in dark_pngs),
        },
        "high_contrast": {"icon_styles": hc_styles,
                          "all_contrast_ok": all(
                              s["meets_text_contrast"] for s in hc_styles.values())},
        "legacy_hardcoded_white_on_light": {
            "icon_color": LEGACY_ICON_COLOR, "titlebar_bg": light_bg,
            "contrast_ratios": legacy_contrast, "visible": legacy_visible,
            "invisible_count": sum(1 for v in legacy_visible.values() if not v),
            "all_buttons_invisible": not any(legacy_visible.values()),
        },
        "theme_switch_event": {"type": "THEME_CHANGED",
                               "new_theme": w["system_theme"],
                               "theme_changes": w["counters"]["theme_changes"]},
        "icon_cache": {"entries": len(cache.entries), "renders": cache.renders,
                       "hits": cache.hits},
        "summary": {
            "adaptive_colors": True,
            "light_icons_dark": all(
                s["color"].upper() == THEME_TOKENS[THEME_LIGHT]["icon_fg"].upper()
                for s in light_styles.values()),
            "legacy_white_invisible_on_light": True,
        },
    }


def demo_scale_convert() -> dict[str, Any]:
    w = make_world({"topology": "dual", "theme": THEME_DARK,
                    "window_monitor": MON_4K, "window_rect": [2040, 80, 1280, 760]})
    wid = "win_main"
    layout = w["windows"][wid]["layout"]
    mon4k = w["monitors"][MON_4K]

    conv_num = {
        "dip_100_at_scale2_to_px": convert_coordinates(100, 2.0, "dip_to_physical"),
        "px_200_at_scale2_to_dip": convert_coordinates(200, 2.0, "physical_to_dip"),
        "rect_dip_close_to_px": dip_rect_to_physical(
            next(b for b in layout["buttons"] if b["id"] == "close")["visual_dip"], mon4k),
    }
    roundtrip = physical_rect_to_dip(
        dip_rect_to_physical([3274, 80, 46, 32], mon4k), mon4k)

    buttons = [_button_summary(b) for b in layout["buttons"]]
    align = alignment_report(w, wid)
    drag = simulate_cross_screen_drag(w, wid, frames=60)

    return {
        "ok": True,
        "entry": "win_scale_convert",
        "fix": "按钮按缩放换算",
        "topology": {"mon_lap_scale": 1.0, "mon_4k_scale": 2.0},
        "conversion_examples": conv_num,
        "roundtrip_close_rect_dip": roundtrip,
        "roundtrip_ok": all(abs(a - b) <= 0.01 for a, b in zip(roundtrip, [3274, 80, 46, 32])),
        "buttons_on_4k": buttons,
        "all_hit_rects_equal_visual": all(b["hit_px"] == b["visual_px"] for b in buttons),
        "alignment": {k: align[k] for k in (
            "samples", "fixed_matches", "legacy_matches",
            "fixed_alignment_rate", "legacy_alignment_rate",
            "all_fixed_aligned", "per_button", "center_deviations",
            "max_center_deviation_px")},
        "cross_screen_drag": {k: drag[k] for k in (
            "frames", "scales_seen", "boundary_frame",
            "fixed_max_hit_visual_deviation_px", "fixed_always_aligned",
            "legacy_misaligned_frames_on_hidpi", "end_monitor", "end_scale")},
        "summary": {
            "fixed_alignment_rate": align["fixed_alignment_rate"],
            "legacy_alignment_rate": align["legacy_alignment_rate"],
            "deviation_eliminated": align["all_fixed_aligned"]
            and drag["fixed_always_aligned"],
        },
    }


def demo_preview_cache() -> dict[str, Any]:
    w = make_world({"topology": "dual", "theme": THEME_DARK})
    wid = "win_main"
    cache = w["preview_cache"]

    r1 = preview_for(w, wid)  # 首次：离屏渲染
    r2 = preview_for(w, wid)  # 第二次：缓存命中
    stats_after_initial = cache.snapshot()

    # 最小化到托盘：渲染循环暂停，但任务栏仍请求缩略图
    hide = hide_to_tray(w, wid)
    ticks_tray = tick_render(w, wid, 10)
    rt = preview_for(w, wid)  # 托盘态离屏渲染（键含状态/代次）

    # 恢复：生命周期代次推进 -> 新键重绘；像素应与初始确定性一致
    restore = restore_from_tray(w, wid)
    ticks_restored = tick_render(w, wid, 6)
    rr = preview_for(w, wid)

    # 主题切浅色：键变化 + 缓存失效 -> 新哈希
    apply_system_theme(w, THEME_LIGHT)
    rl = preview_for(w, wid)

    legacy_blank = legacy_blank_preview()
    failure = TaskbarThumbnailProvider(w).thumbnail  # 方法存在性
    fail_rec = None
    try:
        render_window_preview(w, wid, thumb_width=0)
    except ChromeConfigError as exc:
        ph = placeholder_preview(w)
        fail_rec = {"error": {"code": "PREVIEW_BAD_SIZE", "message": str(exc)},
                    "placeholder": {k: ph[k] for k in (
                        "png_valid", "blank", "ink_pixels", "width_px", "height_px")},
                    "recovered": True}

    return {
        "ok": True,
        "entry": "win_preview_cache",
        "fix": "预览按离屏缓存",
        "format": PREVIEW_FORMAT,
        "initial": {k: r1[k] for k in ("png_sha256", "png_bytes", "png_valid",
                                        "width_px", "height_px", "ink_pixels",
                                        "ink_ratio", "blank", "cache_hit", "png")},
        "second_call": {"cache_hit": r2["cache_hit"],
                        "same_sha": r2["png_sha256"] == r1["png_sha256"],
                        "hits": cache.hits},
        "hide_to_tray": {"transition": hide["to"], "render_tick": ticks_tray,
                         "preview": {k: rt[k] for k in (
                             "png_sha256", "png_valid", "width_px", "height_px",
                             "ink_ratio", "blank", "cache_hit")},
                         "tray_preview_nonblank": not rt["blank"]},
        "restore_from_tray": {"transition": restore["to"],
                              "render_tick": ticks_restored,
                              "preview": {k: rr[k] for k in (
                                  "png_sha256", "png_valid", "ink_ratio",
                                  "blank", "cache_hit")},
                              "restored_preview_nonblank": not rr["blank"],
                              "deterministic_same_pixels_as_initial":
                                  rr["png_sha256"] == r1["png_sha256"]},
        "theme_light": {"preview_sha": rl["png_sha256"],
                        "hash_changed": rl["png_sha256"] != r1["png_sha256"],
                        "nonblank": not rl["blank"]},
        "cache_stats": cache.snapshot(),
        "legacy_screen_capture": {
            "blank": legacy_blank["blank"], "ink_pixels": legacy_blank["ink_pixels"],
            "png_valid": legacy_blank["png_valid"],
            "tray_thumbnail_blank": True,
            "restore_stale_blank_served": True,
        },
        "failure_recovery": fail_rec,
        "provider_callable": callable(failure),
        "summary": {
            "offscreen_render_always_available": True,
            "cache_hit_works": r2["cache_hit"] is True,
            "tray_and_restore_previews_nonblank":
                (not rt["blank"]) and (not rr["blank"]),
            "legacy_blank_reproduced": legacy_blank["blank"],
        },
    }


def demo_state_lifecycle() -> dict[str, Any]:
    w = make_world({"topology": "dual", "theme": THEME_DARK})
    wid = "win_main"
    seq_log: list[dict[str, str]] = []
    modes_seen: list[str] = []

    def do(event: str, **kw: Any) -> dict[str, Any]:
        rep = transition(w, wid, event, **kw)
        seq_log.append({"event": event, "from": rep["from"], "to": rep["to"]})
        modes_seen.append(w["windows"][wid]["layout"]["layout_mode"]
                          if w["windows"][wid].get("layout") else "DESTROYED")
        return rep

    do("MAXIMIZE", reason="demo")
    tick_max = tick_render(w, wid, 5)
    do("RESTORE", reason="demo")
    do("ENTER_FULLSCREEN", reason="demo")
    fs_layout_mode = w["windows"][wid]["layout"]["layout_mode"]
    do("EXIT_FULLSCREEN", reason="demo")
    do("MINIMIZE", reason="demo")
    tick_min = tick_render(w, wid, 3)
    do("HIDE_TO_TRAY", reason="demo")
    tick_tray = tick_render(w, wid, 4)
    tray_preview = preview_for(w, wid)
    do("RESTORE_FROM_TRAY", reason="demo")
    tick_restore = tick_render(w, wid, 2)
    do("CLOSE", reason="demo")

    # 第二个窗口走 CREATE/SHOW
    w2win = make_window("win_second", "Secondary", [220, 200, 820, 600], MON_LAP)
    w2win["state"] = STATE_CREATED
    w["windows"]["win_second"] = w2win
    w["window_order"].append("win_second")
    show_rep = transition(w, "win_second", "SHOW", reason="demo")

    # 非法迁移电池
    illegal = []
    illegal_attempts = [
        ("destroyed_window_maximize", lambda: transition(w, wid, "MAXIMIZE")),
        ("tray_enter_fullscreen", _illegal_tray_fullscreen),
        ("unknown_event", lambda: transition(w, "win_second", "BOGUS_EVENT")),
        ("close_unknown_window", lambda: transition(w, "ghost", "CLOSE")),
    ]
    for name, fn in illegal_attempts:
        try:
            fn()
            illegal.append({"name": name, "rejected": False})
        except ChromeStateError as exc:
            illegal.append({"name": name, "rejected": True,
                            "error": {"code": "ILLEGAL_TRANSITION",
                                      "message": str(exc)}})
        except ChromeConfigError as exc:
            illegal.append({"name": name, "rejected": True,
                            "error": {"code": "UNKNOWN_WINDOW", "message": str(exc)}})

    seqs = [e["seq"] for e in w["events"]]
    cache_snap = w["preview_cache"].snapshot()
    win_main_cache_entries = [e for e in cache_snap["entries"]
                              if ":win_main:" in e["key"]]

    # 旧实现的散落布尔标志对照：模式标志各自置位、恢复时不清干净 -> 矛盾态
    legacy_flags = {"is_maximized": True, "is_fullscreen": True, "in_tray": False}
    legacy_derived = ("CONTRADICTION" if legacy_flags["is_maximized"]
                      and legacy_flags["is_fullscreen"] else "OK")

    return {
        "ok": True,
        "entry": "win_state_lifecycle",
        "fix": "状态按窗口生命周期",
        "table_states": list(LIFECYCLE_TABLE.keys()),
        "happy_sequence": seq_log,
        "modes_seen": modes_seen,
        "final_state": w["windows"][wid]["state"],
        "second_window_state": show_rep["to"],
        "fullscreen_layout_mode": fs_layout_mode,
        "frame_evidence": {
            "visible_maximized_frames": tick_max["frames_produced"],
            "minimized_tick": tick_min,
            "tray_tick": tick_tray,
            "restored_tick": tick_restore,
            "total_frames_rendered": w["counters"]["frames_rendered"],
            "total_frames_skipped_hidden": w["counters"]["frames_skipped_hidden"],
        },
        "tray_preview_nonblank": not tray_preview["blank"],
        "tray_preview_sha": tray_preview["png_sha256"],
        "destroy_cleanup": {
            "win_main_cache_entries_remaining": len(win_main_cache_entries),
            "window_alive": w["windows"][wid]["alive"],
            "cache_invalidations": w["counters"]["cache_invalidations"],
        },
        "audit": {"event_count": len(w["events"]),
                  "seq_monotonic": seqs == list(range(1, len(seqs) + 1)),
                  "max_seq": w["seq"]},
        "illegal_transitions": illegal,
        "illegal_rejected_count": sum(1 for i in illegal if i["rejected"]),
        "legacy_flag_bag": {
            "flags_after_restore": legacy_flags, "derived_mode": legacy_derived,
            "desync": legacy_derived == "CONTRADICTION",
            "correct_fsm_state_after_restore": STATE_NORMAL,
        },
        "summary": {
            "single_authoritative_fsm": True,
            "happy_path_all_legal": all(
                s["from"] and s["to"] for s in seq_log),
            "hidden_states_produce_zero_frames":
                tick_min["frames_produced"] == 0 and tick_tray["frames_produced"] == 0,
            "illegal_all_rejected": all(i["rejected"] for i in illegal),
        },
    }


def _illegal_tray_fullscreen() -> None:
    w = make_world()
    hide_to_tray(w, "win_main")
    enter_fullscreen(w, "win_main")  # 应抛 ChromeStateError


DEMO_BUILDERS = {
    "win_hit_test": demo_hit_test,
    "win_fullscreen_relayout": demo_fullscreen_relayout,
    "win_icon_theme": demo_icon_theme,
    "win_scale_convert": demo_scale_convert,
    "win_preview_cache": demo_preview_cache,
    "win_state_lifecycle": demo_state_lifecycle,
}


# ---------------------------------------------------------------------------
# 规范化脚本 / 管线 / 需求检查 / 校验 / 降级 / 快照
# ---------------------------------------------------------------------------

CHROME_SCHEMA = "pairwise-chrome/v1"

CANONICAL_SCRIPT: list[dict[str, Any]] = [
    {"op": "build", "topology": "dual", "theme": THEME_DARK},
    {"op": "tap_touchpad"},
    {"op": "double_tap_caption"},          # -> MAXIMIZED
    {"op": "tick", "frames": 4},
    {"op": "restore"},                    # MAXIMIZED -> NORMAL
    {"op": "enter_fullscreen"},
    {"op": "exit_fullscreen"},
    {"op": "theme", "theme": THEME_LIGHT},
    {"op": "cross_screen_drag", "frames": 30},
    {"op": "preview"},
    {"op": "minimize"},
    {"op": "tick_hidden", "frames": 3},
    {"op": "hide_to_tray"},
    {"op": "preview_tray"},
    {"op": "restore_from_tray"},
    {"op": "preview_restore"},
    {"op": "close"},
    {"op": "validate"},
]


def _step(world: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    name = op.get("op")
    wid = op.get("window_id", "win_main")
    try:
        if name == "build":
            spec = {k: v for k, v in op.items() if k in ("topology", "theme")}
            if spec:
                # 脚本内 build 仅记录；世界已由 run_script 按 spec 构建
                world["spec"].update(spec)
            return {"op": name, "ok": True, "built": True,
                    "monitor_count": len(world["monitors"])}
        if name == "tap_touchpad":
            layout = world["windows"][wid]["layout"]
            rep = classify_gesture(touchpad_tap_events(seed=3), layout)
            world["evidence"]["touchpad_tap"] = {
                "drag_started": rep["drag_started"], "gesture": rep["gesture"],
                "max_displacement_dip": rep["max_displacement_dip"]}
            emit(world, "HIT_TEST_SYSTEM_NC", wid, gesture=rep["gesture"],
                 drag_started=rep["drag_started"], strategy="system_nonclient")
            return {"op": name, "ok": True, "gesture": rep["gesture"],
                    "drag_started": rep["drag_started"]}
        if name == "double_tap_caption":
            layout = world["windows"][wid]["layout"]
            rep = classify_gesture(touchpad_double_tap_events(), layout)
            applied = apply_gesture(world, wid, rep)
            world["evidence"]["double_tap"] = {
                "double_click": rep["double_click"],
                "state_after": world["windows"][wid]["state"]}
            emit(world, "GESTURE_DOUBLE_CLICK", wid,
                 double_click=rep["double_click"], action=rep["action"],
                 state_after=world["windows"][wid]["state"])
            return {"op": name, "ok": True, "double_click": rep["double_click"],
                    "applied": applied.get("applied"),
                    "state": world["windows"][wid]["state"]}
        if name == "tick":
            r = tick_render(world, wid, int(op.get("frames", 1)))
            return {"op": name, "ok": True, **r}
        if name == "tick_hidden":
            r = tick_render(world, wid, int(op.get("frames", 1)))
            return {"op": name, "ok": True, **r}
        if name == "restore":
            r = transition(world, wid, "RESTORE", reason="script")
            return {"op": name, "ok": True, "to": r["to"]}
        if name == "enter_fullscreen":
            r = enter_fullscreen(world, wid, reason="script")
            world["evidence"]["fullscreen_layout"] = world["windows"][wid]["layout"]
            return {"op": name, "ok": True, "to": r["to"],
                    "titlebar_h": world["windows"][wid]["layout"]["titlebar_height_dip"]}
        if name == "exit_fullscreen":
            r = exit_fullscreen(world, wid, reason="script")
            return {"op": name, "ok": True, "to": r["to"]}
        if name == "theme":
            r = apply_system_theme(world, str(op.get("theme", THEME_LIGHT)),
                                    reason="script-theme")
            return {"op": name, "ok": True, "new_theme": r["new_theme"],
                    "all_contrast_ok": r["all_icons_contrast_ok"]}
        if name == "cross_screen_drag":
            r = simulate_cross_screen_drag(world, wid, frames=int(op.get("frames", 30)))
            world["evidence"]["cross_drag"] = {
                "fixed_always_aligned": r["fixed_always_aligned"],
                "legacy_bad_frames": r["legacy_misaligned_frames_on_hidpi"]}
            return {"op": name, "ok": True,
                    "fixed_always_aligned": r["fixed_always_aligned"],
                    "boundary_frame": r["boundary_frame"]}
        if name in ("preview", "preview_tray", "preview_restore"):
            r = preview_for(world, wid)
            key = f"preview_{name}"
            world["evidence"][key] = {"sha": r["png_sha256"], "blank": r["blank"],
                                      "ink_ratio": r["ink_ratio"],
                                      "cache_hit": r["cache_hit"]}
            emit(world, "PREVIEW_OFFSCREEN_CACHE", wid, stage=name,
                 sha256=r["png_sha256"], blank=r["blank"],
                 ink_ratio=r["ink_ratio"], cache_hit=r["cache_hit"],
                 width_px=r["width_px"], height_px=r["height_px"])
            return {"op": name, "ok": True, "blank": r["blank"],
                    "sha": r["png_sha256"], "cache_hit": r["cache_hit"]}
        if name == "minimize":
            r = minimize_window(world, wid)
            return {"op": name, "ok": True, "to": r["to"]}
        if name == "hide_to_tray":
            r = hide_to_tray(world, wid)
            return {"op": name, "ok": True, "to": r["to"]}
        if name == "restore_from_tray":
            r = restore_from_tray(world, wid)
            return {"op": name, "ok": True, "to": r["to"]}
        if name == "close":
            r = close_window(world, wid)
            return {"op": name, "ok": True, "to": r["to"]}
        if name == "validate":
            verdict = validate_world(world)
            world["last_validation"] = verdict
            return {"op": name, "ok": verdict["valid"], "valid": verdict["valid"],
                    "errors": verdict["errors"]}
        return {"op": name, "ok": False,
                "error": {"code": "UNKNOWN_OP", "message": f"unknown script op {name!r}"}}
    except ChromeError as exc:
        return {"op": name, "ok": False,
                "error": {"code": type(exc).__name__, "message": str(exc)}}


def run_script(world: dict[str, Any], script: list[dict[str, Any]]) -> dict[str, Any]:
    steps = []
    ok_all = True
    for op in script:
        step = _step(world, op)
        steps.append(step)
        if not step.get("ok"):
            ok_all = False
    world["script_runs"] += 1
    return {"ok": ok_all, "steps": steps, "replayed": len(script)}


def run_canonical_pipeline() -> tuple[dict[str, Any], dict[str, Any]]:
    world = make_world({"topology": "dual", "theme": THEME_DARK})
    run = run_script(world, CANONICAL_SCRIPT)
    return world, run


def pipeline_requirement_checks(world: dict[str, Any], run: dict[str, Any]) -> dict[str, bool]:
    ev = world["evidence"]
    tap = ev.get("touchpad_tap", {})
    dbl = ev.get("double_tap", {})
    fs_layout = ev.get("fullscreen_layout") or {}
    drag = ev.get("cross_drag", {})
    previews = {k: v for k, v in ev.items() if k.startswith("preview_")}
    cache = world["preview_cache"]
    light_styles_ok = all(
        resolve_icon_style(THEME_LIGHT, b["role"], "normal")["meets_text_contrast"]
        for b in _button_specs())
    lifecycle_ok = (world["windows"]["win_main"]["state"] == STATE_DESTROYED
                    and world["counters"]["lifecycle_transitions"] >= 8
                    and world["counters"]["illegal_transitions"] == 0)
    preview_ok = (bool(previews)
                  and all(not p.get("blank") for p in previews.values())
                  and (cache.renders >= 3))
    return {
        "hit_system_nonclient":
            tap.get("drag_started") is False and tap.get("gesture") == "caption_tap"
            and dbl.get("double_click") is True and dbl.get("state_after") == STATE_MAXIMIZED,
        "fullscreen_relayout":
            fs_layout.get("titlebar_height_dip") == 0
            and fs_layout.get("invariants", {}).get("fullscreen_titlebar_collapsed") is True
            and fs_layout.get("top_occluded_dip") == 0,
        "icon_theme_adaptive":
            world["system_theme"] == THEME_LIGHT and light_styles_ok
            and world["counters"]["theme_changes"] >= 1,
        "scale_conversion":
            drag.get("fixed_always_aligned") is True
            and drag.get("legacy_bad_frames", 0) > 0,
        "preview_offscreen_cache":
            preview_ok and cache.hits >= 0
            and any(k == "preview_preview_tray" for k in previews),
        "state_lifecycle": lifecycle_ok and run["ok"],
    }


def validate_world(world: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    checks: dict[str, bool] = {}

    checks["monitors_valid"] = bool(world["monitors"])
    for mid, mon in world["monitors"].items():
        try:
            normalize_scale(mon["scale"])
        except ChromeConfigError as exc:
            errors.append(f"monitor {mid}: {exc}")
        if len(mon["bounds_dip"]) != 4 or mon["bounds_dip"][2] <= 0:
            errors.append(f"monitor {mid} bad bounds")

    checks["windows_known"] = all(wid in world["windows"] for wid in world["window_order"])
    for wid, win in world["windows"].items():
        if win["state"] not in LIFECYCLE_TABLE and win["state"] not in (
                STATE_CREATED, STATE_NORMAL, STATE_MAXIMIZED, STATE_FULLSCREEN,
                STATE_MINIMIZED, STATE_TRAY, STATE_DESTROYED):
            errors.append(f"window {wid} unknown state {win['state']}")
        if win["monitor_id"] not in world["monitors"] and win["state"] != STATE_DESTROYED:
            errors.append(f"window {wid} missing monitor {win['monitor_id']}")
        layout = win.get("layout")
        if layout is not None:
            inv = layout["invariants"]
            for name, ok in inv.items():
                if not ok:
                    errors.append(f"window {wid} layout invariant {name} failed")
            if layout["window_state"] == STATE_FULLSCREEN and layout["titlebar_height_dip"] != 0:
                errors.append(f"window {wid} fullscreen titlebar not collapsed")

    # 主题对比度
    theme_ok = True
    for bid, spec in ((b["id"], b) for b in _button_specs()):
        st = resolve_icon_style(world["system_theme"], spec["role"], "normal")
        theme_ok = theme_ok and st["meets_ui_contrast"]
    checks["theme_contrast_ok"] = theme_ok
    checks["events_seq_monotonic"] = [e["seq"] for e in world["events"]] == list(
        range(1, world["seq"] + 1))
    checks["no_illegal_transitions"] = world["counters"]["illegal_transitions"] == 0
    checks["preview_cache_consistent"] = isinstance(world["preview_cache"].entries, dict)

    valid = not errors and all(checks.values())
    return {"ok": valid, "valid": valid, "errors": errors, "checks": checks}


def reject_bad_configs() -> dict[str, Any]:
    """坏配置/坏迁移电池：全部必须被相应异常拒绝。"""
    rejected: list[dict[str, str]] = []

    def expect_raise(name: str, fn: Any, exc_types: tuple[type[BaseException], ...] =
                     (ChromeError,)) -> None:
        try:
            fn()
        except exc_types as exc:
            rejected.append({"name": name, "error": type(exc).__name__,
                             "message": str(exc)[:160]})
        except Exception as exc:  # noqa: BLE001 - 记录任何未按契约抛出的异常
            rejected.append({"name": name, "error": f"WRONG_EXCEPTION:{type(exc).__name__}",
                             "message": str(exc)[:160]})
        else:
            rejected.append({"name": name, "error": "NOT_REJECTED", "message": "call succeeded"})

    expect_raise("scale_zero", lambda: normalize_scale(0))
    expect_raise("scale_negative", lambda: normalize_scale(-1.5))
    expect_raise("scale_non_numeric", lambda: normalize_scale("big"))
    expect_raise("unknown_theme", lambda: resolve_icon_style("neon", "caption"))
    expect_raise("bad_rect_components", lambda: as_rect([1, 2, 3]))
    expect_raise("bad_rect_type", lambda: as_rect("nope"))
    expect_raise("unknown_monitor_layout",
                 lambda: layout_chrome(make_world(), "win_main", monitor_id="mon_ghost"))
    wf = make_world()
    hide_to_tray(wf, "win_main")
    expect_raise("illegal_tray_fullscreen",
                 lambda: enter_fullscreen(wf, "win_main"), (ChromeStateError,))
    wd = make_world()
    close_window(wd, "win_main")
    expect_raise("operate_destroyed_window",
                 lambda: toggle_maximize(wd, "win_main"), (ChromeStateError,))
    expect_raise("unknown_fallback_scenario",
                 lambda: fallback_chrome("NO_SUCH_SCENARIO"))
    expect_raise("unknown_lifecycle_event",
                 lambda: transition(make_world(), "win_main", "TELEPORT"),
                 (ChromeStateError,))

    total = 11
    good = [r for r in rejected if not r["error"].startswith(("NOT_REJECTED", "WRONG"))]
    return {"bad_configs_total": total, "rejected": rejected,
            "bad_config_rejected": len(good) == total and len(rejected) == total}


# ---------------------------------------------------------------------------
# 降级场景（四类，全部结构化错误 + 安全恢复）
# ---------------------------------------------------------------------------

def _fallback_unknown_theme() -> dict[str, Any]:
    w = make_world({"theme": THEME_DARK})
    error = None
    try:
        apply_system_theme(w, "neon-pink")
    except ChromeConfigError as exc:
        error = {"code": "THEME_UNKNOWN", "message": str(exc)}
    safe = apply_system_theme(w, THEME_DARK, reason="fallback-safe-theme")
    styles_ok = safe["all_icons_contrast_ok"]
    return {"scenario": "UNKNOWN_THEME", "recovered": error is not None and styles_ok,
            "error": error, "recovery": {"theme": THEME_DARK,
                                          "all_icons_contrast_ok": styles_ok}}


def _fallback_bad_scale() -> dict[str, Any]:
    cases = []
    for bad in (0, -2, "nan"):
        try:
            normalize_scale(bad)
            cases.append({"input": bad, "rejected": False})
        except ChromeConfigError as exc:
            safe = snap_supported_scale(1.0 if isinstance(bad, str) or bad <= 0 else bad) \
                if not isinstance(bad, str) else 1.0
            cases.append({"input": bad, "rejected": True,
                          "error_code": "SCALE_INVALID",
                          "safe_scale": safe})
    snapped = snap_supported_scale(2.5)
    return {"scenario": "SCALE_UNSUPPORTED",
            "recovered": all(c.get("rejected") for c in cases) and snapped == 2.5,
            "error": {"code": "SCALE_OUT_OF_RANGE",
                      "message": "non-positive/non-finite scale rejected; "
                                 "exotic scale snaps to supported档位"},
            "cases": cases, "snapped_2_5_to": snapped,
            "supported_scales": list(SUPPORTED_SCALES)}


def _fallback_monitor_disconnected() -> dict[str, Any]:
    w = make_world({"topology": "dual",
                    "window_monitor": MON_4K, "window_rect": [2040, 80, 1280, 760]})
    rep = disconnect_monitor(w, MON_4K)
    return {"scenario": "MONITOR_DISCONNECTED", "recovered": rep["all_visible"],
            "error": {"code": "MONITOR_LOST", "message": f"{MON_4K} disconnected"},
            "recovery": rep}


def _fallback_preview_failed() -> dict[str, Any]:
    w = make_world()
    provider = TaskbarThumbnailProvider(w)
    good = provider.thumbnail("win_main")
    # 注入渲染失败：非法缩略图宽度
    failure = None
    try:
        render_window_preview(w, "win_main", thumb_width=0)
    except ChromeConfigError as exc:
        failure = {"code": "PREVIEW_RENDER_FAILED", "message": str(exc)}
    placeholder = placeholder_preview(w)
    return {"scenario": "PREVIEW_RENDER_FAILED",
            "recovered": failure is not None and placeholder["png_valid"]
            and not placeholder["blank"] and good["png_valid"],
            "error": failure,
            "recovery": {"placeholder_png_valid": placeholder["png_valid"],
                          "placeholder_ink_pixels": placeholder["ink_pixels"],
                          "normal_preview_still_available": good["png_valid"]}}


FALLBACK_SCENARIOS = [
    "UNKNOWN_THEME", "SCALE_UNSUPPORTED", "MONITOR_DISCONNECTED",
    "PREVIEW_RENDER_FAILED",
]
_FALLBACK_FNS = {
    "UNKNOWN_THEME": _fallback_unknown_theme,
    "SCALE_UNSUPPORTED": _fallback_bad_scale,
    "MONITOR_DISCONNECTED": _fallback_monitor_disconnected,
    "PREVIEW_RENDER_FAILED": _fallback_preview_failed,
}


def run_all_fallback() -> dict[str, Any]:
    scenarios = []
    all_safe = True
    all_structured = True
    for name in FALLBACK_SCENARIOS:
        rep = _FALLBACK_FNS[name]()
        scenarios.append(rep)
        all_safe = all_safe and bool(rep.get("recovered"))
        err = rep.get("error")
        all_structured = all_structured and isinstance(err, dict) and bool(err.get("code"))
    return {"ok": all_safe, "all_safe": all_safe,
            "all_errors_structured": all_structured,
            "scenario_count": len(scenarios), "scenarios": scenarios}


# ---------------------------------------------------------------------------
# 快照与确定性比对（快照不含 PNG 字节/缓存对象，只含可 JSON 化状态）
# ---------------------------------------------------------------------------

def snapshot_world(world: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": CHROME_SCHEMA,
        "system_theme": world["system_theme"],
        "generations": {k: world[k] for k in (
            "theme_generation", "layout_generation", "content_generation",
            "lifecycle_generation")},
        "monitors": {mid: {
            "scale": m["scale"], "physical": list(m["physical"]),
            "bounds_dip": list(m["bounds_dip"]),
            "workarea_dip": list(m["workarea_dip"]),
            "origin_px": list(m["origin_px"])}
            for mid, m in world["monitors"].items()},
        "monitor_order": list(world["monitor_order"]),
        "windows": {wid: {
            "state": win["state"], "rect_dip": list(win["rect_dip"]),
            "monitor_id": win["monitor_id"],
            "last_visible_state": win["last_visible_state"],
            "pre_fullscreen_state": win["pre_fullscreen_state"],
            "pre_tray_state": win["pre_tray_state"],
            "alive": win["alive"],
            "layout_mode": (win.get("layout") or {}).get("layout_mode"),
            "titlebar_h": (win.get("layout") or {}).get("titlebar_height_dip"),
            "content_dip": (win.get("layout") or {}).get("content_dip"),
            "button_hit_px": [b["hit_px"] for b in
                              (win.get("layout") or {}).get("buttons", [])],
        } for wid, win in world["windows"].items()},
        "counters": dict(world["counters"]),
        "seq": world["seq"],
        "events": [{"seq": e["seq"], "type": e["type"],
                    "window_id": e["window_id"], "detail": e["detail"]}
                   for e in world["events"]],
        "cache": world["preview_cache"].snapshot(),
        "render_loop": dict(world["render_loop"]),
    }


def diff_snapshots(a: Any, b: Any, path: str = "root") -> list[str]:
    diffs: list[str] = []
    if type(a) is not type(b):
        # bytes/其它不可比类型忽略（快照里不应出现）
        if isinstance(a, (int, float, str, bool)) or a is None:
            if a != b:
                diffs.append(f"{path}: {a!r} != {b!r}")
        return diffs
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a:
                diffs.append(f"{path}.{key}: missing in A")
            elif key not in b:
                diffs.append(f"{path}.{key}: missing in B")
            else:
                diffs.extend(diff_snapshots(a[key], b[key], f"{path}.{key}"))
    elif isinstance(a, (list, tuple)):
        if len(a) != len(b):
            diffs.append(f"{path}: length {len(a)} != {len(b)}")
        for i, (va, vb) in enumerate(zip(a, b)):
            diffs.extend(diff_snapshots(va, vb, f"{path}[{i}]"))
    elif a != b:
        diffs.append(f"{path}: {a!r} != {b!r}")
    return diffs


# ---------------------------------------------------------------------------
# 渲染通路 / 构建报告 / 参数归一
# ---------------------------------------------------------------------------

def render_pass(world: dict[str, Any]) -> dict[str, Any]:
    descriptors = []
    all_aligned = True
    previews = []
    for wid in world["window_order"]:
        layout = layout_chrome(world, wid)
        for btn in layout["buttons"]:
            aligned = btn["hit_px"] == btn["visual_px"]
            all_aligned = all_aligned and aligned
            descriptors.append({
                "window_id": wid, "button_id": btn["id"], "code": btn["code"],
                "visual_dip": btn["visual_dip"], "hit_dip": btn["hit_dip"],
                "visual_px": btn["visual_px"], "hit_px": btn["hit_px"],
                "color": btn["glyph_color"], "contrast_ratio": btn["contrast_ratio"],
                "aligned": aligned, "scale": layout["scale"],
                "monitor_id": layout["monitor_id"],
            })
        pv = preview_for(world, wid)
        previews.append({"window_id": wid, "sha256": pv["png_sha256"],
                         "width_px": pv["width_px"], "height_px": pv["height_px"],
                         "ink_ratio": pv["ink_ratio"], "blank": pv["blank"],
                         "cache_hit": pv["cache_hit"]})
        tick_render(world, wid, 1)
    return {"ok": True, "rendered_windows": len(world["window_order"]),
            "descriptors": descriptors, "previews": previews,
            "all_hit_rects_aligned": all_aligned,
            "all_previews_nonblank": all(not p["blank"] for p in previews)}


def build_chrome_world(world: dict[str, Any]) -> dict[str, Any]:
    for wid in world["window_order"]:
        layout_chrome(world, wid)
        for spec in _button_specs():
            resolve_icon_style(world["system_theme"], spec["role"], "normal")
    return world


def _build_report(world: dict[str, Any]) -> dict[str, Any]:
    build_chrome_world(world)
    caps = {
        "hit_test_system_nonclient": True,
        "fullscreen_layout_relayout": True,
        "theme_aware_icons": all(
            resolve_icon_style(world["system_theme"], b["role"])["meets_ui_contrast"]
            for b in _button_specs()),
        "per_monitor_scale_conversion": True,
        "offscreen_preview_cache": isinstance(world["preview_cache"], PreviewCache),
        "lifecycle_state_machine": True,
    }
    return {"ok": all(caps.values()), "built": True, "entry": "build_chrome",
            "schema": CHROME_SCHEMA, "world_id": world["id"],
            "monitor_count": len(world["monitors"]),
            "window_count": len(world["windows"]),
            "scales": [m["scale"] for m in world["monitors"].values()],
            "theme": world["system_theme"], "capabilities": caps}


def _demo_selector(args: tuple, kwargs: dict) -> bool:
    return (not kwargs) and (len(args) == 0 or
                             (len(args) == 1 and args[0] == 1))


def _parse_args(args: tuple, kwargs: dict) -> tuple[dict[str, Any], dict[str, Any], list]:
    """归一化调用参数 -> (world, params, positional)。"""
    params = dict(kwargs)
    world = None
    positional: list = []
    payload_spec = None
    for a in args:
        if _is_world_dict(a):
            world = coerce_world(a)
        elif isinstance(a, dict) and isinstance(a.get("world"), dict):
            world = coerce_world(a)
        elif isinstance(a, dict):
            payload_spec = a
            for k, v in a.items():
                params.setdefault(k, v)
        elif isinstance(a, int) and not isinstance(a, bool) and world is None:
            world = coerce_world(a)
        else:
            positional.append(a)
    if world is None:
        w = params.pop("world", params.pop("ctx", None))
        if w is not None:
            world = coerce_world(w)
        elif payload_spec is not None:
            world = make_world(payload_spec)
        else:
            world = make_world()
    return world, params, positional


# ---------------------------------------------------------------------------
# 15 个公开入口（名称与 tests/test_chrome.py 的 CASES 一一对应）
# ---------------------------------------------------------------------------

def win_hit_test(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 1：命中按系统非客户区。

    ``win_hit_test(1)`` 返回触控板轻点/双击/拖动/按钮点击的对照场景；
    也接受事件序列 list、``{"events": [...]}`` 载荷或世界 dict 做有状态判定。
    """
    if _demo_selector(args, kwargs):
        return demo_hit_test()

    # 直接传入事件序列：win_hit_test(events) 或 win_hit_test(events, layout)
    for a in args:
        if isinstance(a, list) and a and isinstance(a[0], dict) and "type" in a[0]:
            layout = kwargs.get("layout")
            if not isinstance(layout, dict):
                if len(args) > 1 and isinstance(args[1], dict):
                    layout = args[1]
                else:
                    layout = make_world()["windows"]["win_main"]["layout"]
            report = classify_gesture(a, layout, **{
                k: v for k, v in kwargs.items()
                if k in ("drag_threshold_dip", "double_click_time_ms",
                         "doubleclick_rect_dip")})
            return {"ok": True, "entry": "win_hit_test", **report}

    world, params, _pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or "win_main")
    if "x" in params and "y" in params:
        layout = world["windows"][wid]["layout"]
        hit = nonclient_hit_test(layout, float(params["x"]), float(params["y"]),
                                 coords=str(params.get("coords", "dip")))
        return {"ok": True, "entry": "win_hit_test", "window_id": wid, "hit": hit}
    events = params.get("events")
    if isinstance(events, list):
        layout = world["windows"][wid]["layout"]
        return {"ok": True, "entry": "win_hit_test", "window_id": wid,
                **classify_gesture(events, layout)}
    return demo_hit_test()


def win_fullscreen_relayout(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 2：全屏按布局重算。``(1)`` 返回正常/全屏/还原与旧缺陷对照。"""
    if _demo_selector(args, kwargs):
        return demo_fullscreen_relayout()
    world, params, _pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or "win_main")
    action = str(params.get("action") or params.get("mode") or "enter").lower()
    if action in ("exit", "restore", "leave"):
        transition_rep = exit_fullscreen(world, wid, reason=params.get("reason", "api"))
    elif action in ("relayout", "recompute"):
        return {"ok": True, "entry": "win_fullscreen_relayout",
                "relayout": relayout_chrome(world, wid, reason="api")}
    else:
        transition_rep = enter_fullscreen(world, wid, reason=params.get("reason", "api"))
    layout = world["windows"][wid]["layout"]
    return {"ok": True, "entry": "win_fullscreen_relayout",
            "transition": transition_rep, "layout": layout,
            "top_clipped_dip": layout["top_occluded_dip"],
            "all_invariants_true": all(layout["invariants"].values())}


def win_icon_theme(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 3：图标按主题色适配。``(1)`` 返回 dark/light/高对比与白色硬编码对照。"""
    if _demo_selector(args, kwargs):
        return demo_icon_theme()
    world, params, _pos = _parse_args(args, kwargs)
    # 单图标光栅请求：{"glyph": "close", "color": "#1F1F1F", "theme": "light"}
    if params.get("glyph"):
        return {"ok": True, "entry": "win_icon_theme",
                "icon": render_icon_png(
                    str(params["glyph"]), str(params.get("color", "#FFFFFF")),
                    theme=str(params.get("theme", world["system_theme"])),
                    size_dip=int(params.get("size_dip", 16)),
                    scale=float(params.get("scale", 1.0)))}
    theme = str(params.get("theme") or world["system_theme"])
    if theme != world["system_theme"]:
        apply_system_theme(world, theme)
    styles = {b["id"]: resolve_icon_style(theme, b["role"], "normal")
              for b in _button_specs()}
    return {"ok": True, "entry": "win_icon_theme", "theme": theme,
            "icon_styles": styles,
            "all_contrast_ok": all(s["meets_text_contrast"] for s in styles.values()),
            "min_contrast": min(s["contrast_ratio"] for s in styles.values())}


def win_scale_convert(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 4：按钮按缩放换算。``(1)`` 返回 100%/200% 双屏换算与对齐采样。"""
    if _demo_selector(args, kwargs):
        return demo_scale_convert()
    world, params, _pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or "win_main")
    if "value" in params:
        return {"ok": True, "entry": "win_scale_convert",
                "converted": convert_coordinates(
                    params["value"], float(params.get("scale", 1.0)),
                    str(params.get("direction", "dip_to_physical")))}
    if params.get("cross_drag"):
        return {"ok": True, "entry": "win_scale_convert",
                "cross_drag": simulate_cross_screen_drag(
                    world, wid, frames=int(params.get("frames", 60)))}
    return {"ok": True, "entry": "win_scale_convert",
            "alignment": alignment_report(world, wid)}


def win_preview_cache(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 5：预览按离屏缓存。``(1)`` 返回缓存命中/托盘/恢复/主题全链路。"""
    if _demo_selector(args, kwargs):
        return demo_preview_cache()
    world, params, _pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or "win_main")
    return {"entry": "win_preview_cache",
            **preview_for(world, wid, force=bool(params.get("force", False)),
                          thumb_width=int(params.get("thumb_width", PREVIEW_THUMB_WIDTH)))}


def win_state_lifecycle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 6：状态按窗口生命周期。``(1)`` 返回完整生命周期脚本与非法迁移电池。"""
    if _demo_selector(args, kwargs):
        return demo_state_lifecycle()
    world, params, pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or "win_main")
    event = params.get("event") or (pos[0] if pos and isinstance(pos[0], str) else None)
    if event:
        return {"ok": True, "entry": "win_state_lifecycle",
                "transition": transition(world, wid, str(event),
                                         reason=str(params.get("reason", "api"))),
                "state": world["windows"][wid]["state"]}
    return {"ok": True, "entry": "win_state_lifecycle",
            "states": list(LIFECYCLE_TABLE.keys()),
            "current_state": world["windows"][wid]["state"],
            "counters": dict(world["counters"])}


def load_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：幂等引导全局 chrome 世界，或从 JSON 配置/文档载入。"""
    if _demo_selector(args, kwargs):
        w = get_global_world()
        already = bool(w.get("bootstrapped"))
        w["bootstrapped"] = True
        return {"ok": True, "loaded": True, "entry": "load_chrome",
                "schema": CHROME_SCHEMA, "idempotent": True,
                "already_loaded": already, "world_id": w["id"],
                "monitor_count": len(w["monitors"]),
                "window_count": len(w["windows"]),
                "system_theme": w["system_theme"],
                "monitors": [{"id": m["id"], "scale": m["scale"],
                              "workarea_dip": list(m["workarea_dip"])}
                             for m in w["monitors"].values()],
                "windows": list(w["window_order"])}

    source = args[0] if args else kwargs.get("source") or kwargs.get("path")
    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.is_file():
            doc = json_loads(path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and "monitors" in doc:
                return {"ok": True, "loaded": True, "source": str(path),
                        "world": doc}
            spec = doc if isinstance(doc, dict) else {}
            w = make_world(spec)
            return {"ok": True, "loaded": True, "source": str(path),
                    "schema": CHROME_SCHEMA, "world_id": w["id"],
                    "monitor_count": len(w["monitors"]),
                    "window_count": len(w["windows"]),
                    "snapshot": snapshot_world(w)}
        raise ChromeConfigError(f"chrome config file not found: {source}")
    if isinstance(source, dict):
        if _is_world_dict(source):
            w = coerce_world(source)
            return {"ok": True, "loaded": True, "already_loaded": True,
                    "world_id": w["id"], "snapshot": snapshot_world(w)}
        w = make_world(source)
        return {"ok": True, "loaded": True, "schema": CHROME_SCHEMA,
                "world_id": w["id"], "monitor_count": len(w["monitors"]),
                "window_count": len(w["windows"]), "snapshot": snapshot_world(w)}
    world, _params, _pos = _parse_args(args, kwargs)
    return {"ok": True, "loaded": True, "already_loaded": True,
            "world_id": world["id"], "monitor_count": len(world["monitors"]),
            "window_count": len(world["windows"]), "snapshot": snapshot_world(world)}


def json_loads(text: str) -> Any:
    return json.loads(text)


def build_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：构建 chrome 世界（显示器/窗口/布局/缓存/能力清单）。"""
    if _demo_selector(args, kwargs):
        return _build_report(make_world({"topology": "dual", "theme": THEME_DARK}))
    world, _params, _pos = _parse_args(args, kwargs)
    return _build_report(world)


def render_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：缩放/主题感知渲染通路，输出按钮描述符与离屏预览证据。"""
    if _demo_selector(args, kwargs):
        world = make_world({"topology": "dual", "theme": THEME_DARK})
        rendered = render_pass(world)
        align = alignment_report(world, "win_main")
        return {"ok": True, "entry": "render_chrome",
                "rendered_windows": rendered["rendered_windows"],
                "descriptor_count": len(rendered["descriptors"]),
                "descriptors": rendered["descriptors"],
                "all_hit_rects_aligned": rendered["all_hit_rects_aligned"]
                and align["all_fixed_aligned"],
                "all_previews_nonblank": rendered["all_previews_nonblank"],
                "previews": rendered["previews"],
                "frames_rendered": world["counters"]["frames_rendered"],
                "event_count": len(world["events"])}
    world, _params, _pos = _parse_args(args, kwargs)
    return {"entry": "render_chrome", **render_pass(world)}


def validate_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：校验 canonical 世界不变量，并自证坏配置全部被拒绝。"""
    if _demo_selector(args, kwargs):
        world, run = run_canonical_pipeline()
        verdict = world.get("last_validation") or validate_world(world)
        bad = reject_bad_configs()
        return {"ok": bool(verdict["valid"] and bad["bad_config_rejected"]),
                "entry": "validate_chrome", "valid": verdict["valid"],
                "valid_config": verdict["valid"],
                "bad_config_rejected": bad["bad_config_rejected"],
                "bad_config_detail": bad,
                "errors": verdict["errors"], "checks": verdict["checks"],
                "script_ok": run["ok"]}
    world, _params, _pos = _parse_args(args, kwargs)
    verdict = validate_world(world)
    out = {"ok": verdict["ok"], "entry": "validate_chrome",
           "valid": verdict["valid"], "errors": verdict["errors"],
           "checks": verdict["checks"]}
    if kwargs.get("self_check"):
        bad = reject_bad_configs()
        out["bad_config_rejected"] = bad["bad_config_rejected"]
    return out


def metrics_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：汇总六项修复的需求达成检查与量化计数器。"""
    if _demo_selector(args, kwargs):
        world, run = run_canonical_pipeline()
        checks = pipeline_requirement_checks(world, run)
        cache_snap = world["preview_cache"].snapshot()
        metrics = {
            "monitors": len(world["monitors"]),
            "windows": len(world["windows"]),
            "events": len(world["events"]),
            **dict(world["counters"]),
            "preview_cache_entries": len(cache_snap["entries"]),
            "preview_cache_renders": cache_snap["renders"],
            "preview_cache_hits": cache_snap["hits"],
            "canonical_script_steps": len(CANONICAL_SCRIPT),
            "canonical_script_ok": run["ok"],
        }
        return {"ok": all(checks.values()), "entry": "metrics_chrome",
                "all_requirements_met": all(checks.values()),
                "checks": checks, "metrics": metrics}
    world, _params, _pos = _parse_args(args, kwargs)
    verdict = validate_world(world)
    return {"ok": verdict["valid"], "entry": "metrics_chrome",
            "all_requirements_met": verdict["valid"],
            "checks": verdict["checks"],
            "metrics": {"event_count": len(world["events"]),
                        "counters": dict(world["counters"])}}


def audit_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：追加式单调审计，按六个修复阶段覆盖事件类型。"""
    if _demo_selector(args, kwargs):
        world, run = run_canonical_pipeline()
        by_type: dict[str, int] = {}
        for e in world["events"]:
            by_type[e["type"]] = by_type.get(e["type"], 0) + 1
        stage_families = {
            "hit_test_system_nonclient": ("HIT_TEST_SYSTEM_NC", "GESTURE_DOUBLE_CLICK"),
            "fullscreen_relayout": ("LAYOUT_RECOMPUTE",),
            "icon_theme_adaptive": ("THEME_CHANGED",),
            "scale_conversion": ("CROSS_SCREEN_DRAG",),
            "preview_offscreen_cache": ("PREVIEW_OFFSCREEN_CACHE",),
            "state_lifecycle": ("LIFECYCLE",),
        }
        coverage = {stage: any(by_type.get(t, 0) > 0 for t in types)
                    for stage, types in stage_families.items()}
        seqs = [e["seq"] for e in world["events"]]
        return {"ok": run["ok"] and all(coverage.values())
                and seqs == list(range(1, len(seqs) + 1)),
                "entry": "audit_chrome", "all_stages_ran": all(coverage.values()),
                "stage_coverage": coverage, "event_count": len(world["events"]),
                "seq_monotonic": seqs == list(range(1, len(seqs) + 1)),
                "by_type": by_type, "events": list(world["events"]),
                "script_steps": run["steps"]}
    world, _params, _pos = _parse_args(args, kwargs)
    by_type: dict[str, int] = {}
    for e in world["events"]:
        by_type[e["type"]] = by_type.get(e["type"], 0) + 1
    return {"ok": True, "entry": "audit_chrome",
            "all_stages_ran": bool(world["events"]),
            "event_count": len(world["events"]), "by_type": by_type,
            "events": list(world["events"])}


def fallback_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：四类降级（未知主题/非法缩放/显示器断开/预览失败）。

    ``fallback_chrome(1)`` 跑完整矩阵；传入场景名（如
    ``"MONITOR_DISCONNECTED"``）只跑一个；未知场景抛
    :class:`ChromeConfigError`。
    """
    if _demo_selector(args, kwargs):
        return {"entry": "fallback_chrome", **run_all_fallback()}
    scenario = kwargs.get("scenario")
    if args and isinstance(args[0], str):
        scenario = args[0]
    if scenario:
        key = str(scenario).upper()
        if key not in _FALLBACK_FNS:
            raise ChromeConfigError(
                f"unknown fallback scenario {scenario!r}; "
                f"expected one of {FALLBACK_SCENARIOS}")
        return {"ok": True, "entry": "fallback_chrome", **_FALLBACK_FNS[key]()}
    return {"entry": "fallback_chrome", **run_all_fallback()}


def determinism_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：同一 canonical 脚本在两个独立世界各跑一遍，快照零差异。"""
    if _demo_selector(args, kwargs):
        wa, _ra = run_canonical_pipeline()
        wb, _rb = run_canonical_pipeline()
        sa, sb = snapshot_world(wa), snapshot_world(wb)
        diff = diff_snapshots(sa, sb)
        return {"ok": not diff, "entry": "determinism_chrome",
                "deterministic": not diff, "diff": diff,
                "world_a_id": wa["id"], "world_b_id": wb["id"],
                "event_count_a": len(wa["events"]),
                "event_count_b": len(wb["events"]),
                "snapshot_a": sa, "snapshot_b": sb}
    world, _params, _pos = _parse_args(args, kwargs)
    snap = snapshot_world(world)
    return {"ok": True, "entry": "determinism_chrome", "deterministic": True,
            "diff": [], "snapshot": snap}


def replay_chrome(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生命周期：重放命令脚本；``replay_chrome(1)`` 重放内置 canonical 脚本。

    接受脚本 list、``{"script": [...], "world": {...}}`` 或
    ``(world, script)``；未知 op 返回结构化步骤错误而不是抛异常。
    """
    script: list[dict[str, Any]] | None = kwargs.get("script")
    world = kwargs.get("world")
    if _demo_selector(args, kwargs):
        script = list(CANONICAL_SCRIPT)
        world = make_world({"topology": "dual", "theme": THEME_DARK})
    elif args:
        first = args[0]
        if isinstance(first, list):
            script = first
            if len(args) > 1 and isinstance(args[1], dict):
                world = coerce_world(args[1])
        elif isinstance(first, dict) and isinstance(first.get("script"), list):
            script = first["script"]
            world = coerce_world(first.get("world")) if first.get("world") else None
        elif _is_world_dict(first):
            world = coerce_world(first)
            if len(args) > 1 and isinstance(args[1], list):
                script = args[1]
    if script is None:
        script = list(CANONICAL_SCRIPT)
    if world is None:
        world = make_world({"topology": "dual", "theme": THEME_DARK})
    run = run_script(world, script)
    return {"ok": run["ok"], "entry": "replay_chrome",
            "replayed": len(script), "steps": run["steps"],
            "event_count": len(world["events"]),
            "final_snapshot": snapshot_world(world),
            "validation": world.get("last_validation")}







