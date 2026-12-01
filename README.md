# pairwise-window-chrome-fullscreen

## 领域

应用开发（桌面自绘标题栏 / 窗口管理 / 多显示器 / 主题与缩略图）

## 主题

自绘标题栏命中与全屏重算

## 题目描述的六个故障与修复落点

自绘标题栏接管窗口后，双击最大化与拖动区分靠自研像素阈值判断，触控板
轻点被当成拖动、窗口跟着指针跑；进入全屏时标题栏高度没重算，内容区
顶部被裁掉一条；系统主题切换为浅色后标题栏图标仍是白色，按钮看不见；
多显示器不同缩放比例下窗口跨屏拖动，标题栏按钮命中区域与视觉位置
偏离；窗口最小化到托盘再恢复，任务栏缩略图预览是空白。

要修的是六条原则，`desktop/chrome.py` 以**纯 Python（无第三方依赖）
的确定性仿真**逐条落地，六个修复原语与题目要求一一对应：

| 缺陷 | 入口 | 关键不变量 / 证据 |
| --- | --- | --- |
| 像素阈值区分轻点/拖动/双击，触控板轻点误拖 | `win_hit_test` | 命中先走 Win32 风格 `WM_NCHITTEST` 非客户区模型（`HTCAPTION/HTMINBUTTON/HTMAXBUTTON/HTCLOSE/HTCLIENT`）；起拖阈值用按 scale 换算的系统 `SM_CXDRAG`（基准 4 DIP，100%=4px、200%=8px）；双击由系统 500ms 时间 + 8 DIP 双击矩形 + caption 命中判定。触控板 3px 抖动：固定路径 `caption_tap` 不拖，旧 1px 阈值路径误判 `drag`；触控板双击固定路径切到 `MAXIMIZED`，旧路径仍当拖动 |
| 进全屏标题栏高度不重算，内容顶部被裁 | `win_fullscreen_relayout` | 状态策略统一重算布局：全屏标题栏预留高度 0（自动隐藏覆盖层不占位），内容区等于整块显示器（100% 屏 `[0,0,1920,1080]`、200% 4K 物理 `[1920,0,3840,2160]`），顶部裁切 0；旧缓存 32 DIP 标题栏在 100%/200% 屏分别裁 32/64 物理像素；每次重算发 `LAYOUT_RECOMPUTE` |
| 浅色主题下图标仍白色、按钮看不见 | `win_icon_theme` | 图标颜色取自 `light/dark/high_contrast` 主题令牌；浅色标题栏 `#F3F3F3` 上图标 `#1F1F1F`，WCAG 对比度 14.85（≥4.5）；硬编码 `#FFFFFF` 对浅底对比度仅 1.11，三按钮全不可见；图标 PNG 按 `(glyph,theme,scale)` 缓存，切主题即换键重绘、哈希变化 |
| 混合缩放跨屏，按钮命中区与视觉偏离 | `win_scale_convert` | DIP 布局与物理输入坐标通过“显示器 origin + scale”逐屏换算；4K@200% 关闭按钮视觉/命中物理矩形均为 `[4628,160,92,64]`；27 个视觉内部采样固定路径 27/27 命中对应按钮码，旧全局 1.0 scale 路径 0/27、中心偏差 1380px；60 帧跨屏拖动在第 37 帧越过边界，固定路径命中/视觉零偏离 |
| 托盘恢复后任务栏缩略图空白 | `win_preview_cache` | 离屏 RGBA 画布 + 自带标准库 PNG 编码器按窗口模型渲染（不依赖屏幕抓图）；缓存键含窗口/状态/主题/缩放/内容与生命周期代次；首次渲染后二次调用命中且同哈希；托盘态渲染循环零帧但离屏缩略图仍非空白；恢复后像素与初始逐字节同 SHA-256；切浅色主题哈希变化；旧抓屏路径在托盘下产出全空白图（0 墨量）作为对照；渲染失败回退占位图 |
| 各子系统状态各自为政 | `win_state_lifecycle` | 单一权威状态机 `CREATED/NORMAL/MAXIMIZED/FULLSCREEN/MINIMIZED/HIDDEN_TO_TRAY/DESTROYED` + 合法迁移表；状态驱动布局策略、渲染循环（隐藏态零帧零 GPU 工作量）、预览代次与缓存清理；非法迁移抛 `ChromeStateError` 并记 `TRANSITION_REJECTED`；销毁清除预览缓存并标记窗口死亡；旧散落布尔标志会推出 `CONTRADICTION` 模式作为对照 |

九个生命周期入口：`load_chrome`（幂等全局引导 / JSON 配置载入）、
`build_chrome`（构建世界与六项能力清单）、`render_chrome`（缩放/主题
感知渲染通路 + 按钮描述符 + 离屏预览）、`validate_chrome`（布局/主题/
审计不变量 + 11 个坏配置/坏迁移全拒绝）、`metrics_chrome`（六项需求
达成检查与量化计数器）、`audit_chrome`（追加式单调序号事件，覆盖六个
修复阶段）、`fallback_chrome`（未知主题/非法缩放/显示器断开/预览失败
四类结构化降级）、`determinism_chrome`（双世界同脚本快照零差异）、
`replay_chrome`（18 步 canonical 脚本重放 + 自定义脚本 + 坏 op 结构化
失败）。

## 目录

- `desktop/__init__.py`
- `desktop/chrome.py`：15 个入口的完整确定性实现（约 3.5k 行，含几何/
  颜色/PNG 光栅/状态机/缓存/管线），无第三方依赖
- `tests/test_chrome.py`：仓库自带 15 个参数化契约用例（原样保留）
- `tests/test_chrome_behavior.py`：49 个行为回归用例（六项修复 + 生命周期）
- `verify_behaviors.py`：174 条行为断言的独立自检脚本
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q                 # 15 契约 + 49 行为 = 64 passed
python3 -I verify_behaviors.py      # 174 checks, 0 failures -> ALL PASS
```

单独查看某个修复的数值报告：

```bash
python3 -c "import desktop.chrome as m; import json; \
r=m.win_scale_convert(1); print(r['alignment']['fixed_alignment_rate'], \
r['alignment']['legacy_alignment_rate'], r['cross_screen_drag']['boundary_frame'])"
```

## 调用约定

所有公开入口接受统一契约 `fn(1)`：返回内置确定性场景的富 dict
（含 `ok` 与可断言字段，部分报告含离屏 PNG 字节与 SHA-256）；
也接受世界 dict / 配置 dict / 事件序列 / `(world, ...)` 有状态调用，
并暴露 `make_world`、`reset_worlds`、`coerce_world`、
`nonclient_hit_test`、`classify_gesture`、`layout_chrome`、
`apply_system_theme`、`preview_for`、`transition`、`run_script`、
`snapshot_world` 等工具。
