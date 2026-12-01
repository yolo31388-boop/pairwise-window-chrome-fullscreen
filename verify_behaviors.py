"""六项修复的行为自检（不依赖 pytest，逐条断言业务行为与精确数值）。

运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式也可（脚本自行把仓库根加入 sys.path）

覆盖：
  0. 15 个入口 f(1) 均返回非 None 的 dict 且 ok
  1. 命中按系统非客户区：触控板亚阈值轻点不再被当成拖动；双击走系统语义
     最大化；真实拖动越阈起拖；按钮命中码正确
  2. 全屏按布局重算：全屏标题栏预留 0、内容=整块屏、顶部裁切 0；
     旧缓存高度在 100%/200% 屏分别裁 32/64 物理像素
  3. 图标按主题色适配：浅色主题图标 #1F1F1F、对比度 ~14.8；硬编码白色
     在浅底对比度 1.11 -> 三按钮全不可见；PNG 哈希随主题变化
  4. 按钮按缩放换算：4K@200% 关闭按钮物理矩形 [4628,160,92,64]；
     27 个视觉采样固定路径 27/27 命中、旧路径 0/27；跨屏拖动零偏离
  5. 预览按离屏缓存：PNG 合法非空白、二次调用命中；托盘/恢复预览非空白
     且恢复后像素与初始逐字节同哈希；旧抓屏路径空白
  6. 状态按窗口生命周期：8 步合法序列到 DESTROYED；4 个非法迁移全拒；
     隐藏态零帧；销毁清理缓存
  7. 九个生命周期入口（load/build/render/validate/metrics/audit/
     fallback/determinism/replay）
  8. 有状态 API、JSON 配置往返、自定义/坏脚本、隔离重置
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

# 兼容 ``python3 -I``：隔离模式下显式把脚本所在目录（仓库根）加入路径。
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop.chrome as mod  # noqa: E402

failures: list[str] = []
checks_run = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks_run
    checks_run += 1
    status = "PASS" if cond else "FAIL"
    if not cond:
        failures.append(f"{name} {detail}")
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))


def approx(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(a - b) <= tol


# ---------------------------------------------------------------------------
# 0. 统一契约：15 个入口 f(1)
# ---------------------------------------------------------------------------

ENTRIES = [
    "win_hit_test", "win_fullscreen_relayout", "win_icon_theme",
    "win_scale_convert", "win_preview_cache", "win_state_lifecycle",
    "load_chrome", "build_chrome", "render_chrome", "validate_chrome",
    "metrics_chrome", "audit_chrome", "fallback_chrome",
    "determinism_chrome", "replay_chrome",
]
reports = {}
for name in ENTRIES:
    r = getattr(mod, name)(1)
    reports[name] = r
    check(f"entry {name}(1) dict", isinstance(r, dict), f"got {type(r)!r}")
    check(f"entry {name}(1) ok", isinstance(r, dict) and r.get("ok", True),
          str(r.get("error", ""))[:200])

# ---------------------------------------------------------------------------
# 1. 命中按系统非客户区
# ---------------------------------------------------------------------------

hit = reports["win_hit_test"]
tap_f = hit["touchpad_single_tap"]["fixed"]
tap_l = hit["touchpad_single_tap"]["legacy"]
check("hit tap fixed is caption_tap", tap_f["gesture"] == "caption_tap", str(tap_f))
check("hit tap fixed does not drag", tap_f["drag_started"] is False)
check("hit tap jitter below system threshold",
      tap_f["max_displacement_dip"] < tap_f["drag_threshold_dip"] == 4.0,
      str(tap_f["max_displacement_dip"]))
check("hit tap device is touchpad", tap_f["device"] == "touchpad")
check("hit legacy 1px threshold upgrades jitter to drag",
      tap_l["drag_started"] is True and tap_l["window_followed"] is True, str(tap_l))
check("hit summary flags both contrasts",
      hit["summary"]["touchpad_tap_correct_by_system_nc"] is True
      and hit["summary"]["touchpad_tap_misclassified_by_legacy"] is True)

dbl = hit["touchpad_double_tap"]
check("hit double-tap fixed recognized as double_click_maximize",
      dbl["fixed"]["double_click"] is True
      and dbl["fixed"]["gesture"] == "double_click_maximize")
check("hit double-tap fixed does not drag", dbl["fixed"]["drag_started"] is False)
check("hit double-tap applies MAXIMIZED", dbl["fixed_maximize_toggled"] is True
      and dbl["state_after"] == mod.STATE_MAXIMIZED)
check("hit legacy treats touchpad double-tap as drag",
      dbl["legacy"]["gesture"] == "drag" and dbl["legacy"]["double_click"] is False)

drag = hit["mouse_real_drag"]["fixed"]
check("hit real drag starts", drag["drag_started"] is True
      and drag["gesture"] == "drag")
check("hit real drag distance large", drag["drag_distance_dip"] > 300,
      str(drag["drag_distance_dip"]))
check("hit real drag delta follows pointer",
      drag["drag_delta_dip"][0] > 300 and abs(drag["drag_delta_dip"][1] - 6) <= 1)

btns = {b["button"]: b for b in hit["button_clicks"]}
check("hit maximize button click -> MAXIMIZED",
      btns["maximize"]["gesture"] == "button_click"
      and btns["maximize"]["result_state"] == mod.STATE_MAXIMIZED
      and btns["maximize"]["applied"] is True)
check("hit close button click -> DESTROYED",
      btns["close"]["gesture"] == "button_click"
      and btns["close"]["result_state"] == mod.STATE_DESTROYED)

codes = {tuple(e["point_dip"]): e["code"] for e in hit["hit_examples"]}
check("hit caption point -> HTCAPTION", codes[(760, 106)] == mod.HT_CAPTION)
check("hit close center -> HTCLOSE", codes[(1377, 106)] == mod.HT_CLOSE)
check("hit content point -> HTCLIENT", codes[(700, 500)] == mod.HT_CLIENT)
check("hit outside point -> HTNOWHERE", codes[(5, 5)] == mod.HT_NOWHERE)

# 有状态：直接用世界做物理坐标命中
w4 = mod.make_world({"window_monitor": mod.MON_4K,
                      "window_rect": [2040, 80, 1280, 760]})
lay4 = w4["windows"]["win_main"]["layout"]
close4 = next(b for b in lay4["buttons"] if b["id"] == "close")
hc = mod.hit_test_point(w4, close4["visual_px"][0] + 46,
                        close4["visual_px"][1] + 32)
check("hit physical center of 4k close maps to HTCLOSE", hc["code"] == mod.HT_CLOSE,
      str(hc.get("code")))
check("hit physical hit carries per-monitor scale", hc["scale"] == 2.0
      and hc["monitor_id"] == mod.MON_4K)

# 系统阈值随 scale 换算
check("drag threshold scales with DPI",
      int(round(mod.DRAG_THRESHOLD_DIP * 1.0)) == 4
      and int(round(mod.DRAG_THRESHOLD_DIP * 2.0)) == 8)

# ---------------------------------------------------------------------------
# 2. 全屏按布局重算
# ---------------------------------------------------------------------------

fs = reports["win_fullscreen_relayout"]
fl = fs["fixed_lap"]
check("fs lap titlebar collapsed to 0", fl["titlebar_height_dip"] == 0)
check("fs lap content equals full monitor", fl["content_dip"] == [0, 0, 1920, 1080],
      str(fl["content_dip"]))
check("fs lap top clip zero", fl["top_clipped_dip"] == 0)
check("fs lap all invariants true", fl["all_invariants_true"] is True,
      json.dumps(fl["invariants"], ensure_ascii=False))
f4 = fs["fixed_4k"]
check("fs 4k content DIP is monitor bounds", f4["content_dip"] == [1920, 0, 1920, 1080])
check("fs 4k content physical is 3840x2160 at origin",
      f4["content_px"] == [1920, 0, 3840, 2160], str(f4["content_px"]))
check("fs 4k top clip physical zero", f4["top_clipped_px"] == 0)
check("fs restored brings back 32 DIP titlebar and rect",
      fs["restored"]["state"] == mod.STATE_NORMAL
      and fs["restored"]["titlebar_height_dip"] == 32
      and fs["restored"]["window_rect_dip"] == [120, 90, 1280, 760])
check("fs legacy lap stale clip 32px",
      fs["legacy_lap"]["top_clipped_dip"] == 32
      and fs["legacy_lap"]["top_clipped_px"] == 32
      and fs["legacy_lap"]["content_top_strip_clipped"] is True)
check("fs legacy 4k stale clip 64 physical px",
      fs["legacy_4k"]["top_clipped_px"] == 64)
check("fs clipping eliminated in fixed path",
      fs["contrast"]["clipping_elimulated"] is True
      and fs["contrast"]["4k_clipped_px_fixed_vs_legacy"] == [0, 64])
check("fs emits LAYOUT_RECOMPUTE events", fs["events"]["layout_recompute_count"] >= 2
      and fs["events"]["fullscreen_lifecycle_present"] is True)

# 有状态全屏往返 + 从最大化进入回到最大化
wfs = mod.make_world()
mod.enter_fullscreen(wfs, "win_main")
lfs = wfs["windows"]["win_main"]["layout"]
check("fs stateful enter layout valid",
      lfs["window_state"] == mod.STATE_FULLSCREEN and all(lfs["invariants"].values()))
mod.exit_fullscreen(wfs, "win_main")
check("fs stateful exit restores NORMAL chrome",
      wfs["windows"]["win_main"]["state"] == mod.STATE_NORMAL
      and wfs["windows"]["win_main"]["layout"]["titlebar_height_dip"] == 32)
wm = mod.make_world()
mod.transition(wm, "win_main", "MAXIMIZE")
mod.enter_fullscreen(wm, "win_main")
mod.exit_fullscreen(wm, "win_main")
check("fs from maximized returns to maximized",
      wm["windows"]["win_main"]["state"] == mod.STATE_MAXIMIZED)

# ---------------------------------------------------------------------------
# 3. 图标按主题色适配
# ---------------------------------------------------------------------------

th = reports["win_icon_theme"]
check("theme dark icons contrast ok", th["dark"]["all_contrast_ok"] is True)
lf = th["light_fixed"]
check("theme light all icons meet 4.5:1", lf["all_contrast_ok"] is True
      and lf["min_contrast"] >= mod.MIN_ICON_CONTRAST, str(lf["min_contrast"]))
check("theme light icon color is near-black #1F1F1F",
      all(s["color"].upper() == "#1F1F1F" for s in lf["icon_styles"].values()))
check("theme light contrast numerically ~14.8",
      approx(lf["min_contrast"], 14.855, 0.05), str(lf["min_contrast"]))
leg = th["legacy_hardcoded_white_on_light"]
check("theme legacy white-on-light contrast ~1.11",
      all(approx(r, 1.11, 0.02) for r in leg["contrast_ratios"].values()),
      str(leg["contrast_ratios"]))
check("theme legacy all three buttons invisible",
      leg["invisible_count"] == 3 and leg["all_buttons_invisible"] is True)
check("theme icon PNG hash changes between dark and light",
      lf["png_hash_changed_vs_dark"] is True)
check("theme high contrast palette usable", th["high_contrast"]["all_contrast_ok"] is True)
check("theme icon raster cache rendered 6 glyphs",
      th["icon_cache"]["entries"] == 6 and th["icon_cache"]["renders"] == 6)
check("theme switch event recorded",
      th["theme_switch_event"]["type"] == "THEME_CHANGED"
      and th["theme_switch_event"]["theme_changes"] >= 1)

# 直接切换世界主题后布局按钮颜色更新
wth = mod.make_world({"theme": mod.THEME_DARK})
sw = mod.apply_system_theme(wth, mod.THEME_LIGHT)
check("theme apply returns contrast ok and invalidates preview cache",
      sw["all_icons_contrast_ok"] is True and sw["new_theme"] == "light")
check("theme apply rewrites layout glyph colors",
      all(b["glyph_color"].upper() == "#1F1F1F"
          for b in wth["windows"]["win_main"]["layout"]["buttons"]))
try:
    mod.apply_system_theme(mod.make_world(), "no-such-theme")
    check("theme unknown rejected", False)
except mod.ChromeConfigError:
    check("theme unknown rejected", True)

# ---------------------------------------------------------------------------
# 4. 按钮按缩放换算
# ---------------------------------------------------------------------------

sc = reports["win_scale_convert"]
ce = sc["conversion_examples"]
check("scale dip100@2x -> 200px", ce["dip_100_at_scale2_to_px"] == 200)
check("scale px200@2x -> 100dip", ce["px_200_at_scale2_to_dip"] == 100.0)
check("scale close rect maps to [4628,160,92,64]",
      ce["rect_dip_close_to_px"] == [4628, 160, 92, 64], str(ce["rect_dip_close_to_px"]))
check("scale rect round-trip identity", sc["roundtrip_ok"] is True)
check("scale every button hit_px == visual_px",
      sc["all_hit_rects_equal_visual"] is True)
for b in sc["buttons_on_4k"]:
    check(f"scale button {b['id']} physical rect",
          b["hit_px"] == b["visual_px"] and b["hit_px"][2] == 92 and b["hit_px"][3] == 64,
          str(b["hit_px"]))
al = sc["alignment"]
check("scale alignment samples 27", al["samples"] == 27)
check("scale fixed path 27/27 aligned",
      al["fixed_matches"] == 27 and al["fixed_alignment_rate"] == 1.0
      and al["all_fixed_aligned"] is True, f"{al['fixed_matches']}/27")
check("scale legacy path 0/27 aligned",
      al["legacy_matches"] == 0 and al["legacy_alignment_rate"] == 0.0)
check("scale legacy center deviation large (>1300px)",
      al["max_center_deviation_px"] > 1300, str(al["max_center_deviation_px"]))
cd = sc["cross_screen_drag"]
check("scale cross-drag sees scales 1.0 then 2.0", cd["scales_seen"] == [1.0, 2.0])
check("scale cross-drag boundary frame around 37/60",
      cd["boundary_frame"] is not None and 30 <= cd["boundary_frame"] <= 44,
      str(cd["boundary_frame"]))
check("scale cross-drag fixed zero deviation",
      cd["fixed_always_aligned"] is True
      and cd["fixed_max_hit_visual_deviation_px"] == 0.0)
check("scale cross-drag legacy misaligns on hidpi frames",
      cd["legacy_misaligned_frames_on_hidpi"] >= 12,
      str(cd["legacy_misaligned_frames_on_hidpi"]))
check("scale cross-drag ends on 4k@200%",
      cd["end_monitor"] == mod.MON_4K and cd["end_scale"] == 2.0)
for bad in (0, -1.0, "big"):
    try:
        mod.normalize_scale(bad)
        check(f"scale invalid {bad!r} rejected", False)
    except mod.ChromeConfigError:
        check(f"scale invalid {bad!r} rejected", True)
check("scale snap 2.5 -> 2.5 and 1.3 -> 1.25",
      mod.snap_supported_scale(2.5) == 2.5 and mod.snap_supported_scale(1.3) == 1.25)

# ---------------------------------------------------------------------------
# 5. 预览按离屏缓存
# ---------------------------------------------------------------------------

pv = reports["win_preview_cache"]
ini = pv["initial"]
check("preview initial PNG valid signature", ini["png_valid"] is True)
check("preview initial sha256 hex", len(ini["png_sha256"]) == 64)
check("preview initial size 320x190",
      ini["width_px"] == 320 and ini["height_px"] == 190)
check("preview initial non-blank with ink", ini["blank"] is False and ini["ink_ratio"] > 0.02,
      str(ini["ink_ratio"]))
check("preview second call is cache hit same sha",
      pv["second_call"]["cache_hit"] is True
      and pv["second_call"]["same_sha"] is True and pv["second_call"]["hits"] == 1)
tp = pv["hide_to_tray"]
check("preview tray transition to HIDDEN_TO_TRAY", tp["transition"] == mod.STATE_TRAY)
check("preview tray render loop produced zero frames",
      tp["render_tick"]["frames_produced"] == 0 and tp["render_tick"]["skipped"] == 10)
check("preview tray thumbnail non-blank offscreen", tp["tray_preview_nonblank"] is True
      and tp["preview"]["png_valid"] is True and tp["preview"]["blank"] is False)
rs = pv["restore_from_tray"]
check("preview restore returns NORMAL", rs["transition"] == mod.STATE_NORMAL)
check("preview restored thumbnail non-blank", rs["restored_preview_nonblank"] is True)
check("preview restored pixels bit-identical to initial (deterministic cache render)",
      rs["deterministic_same_pixels_as_initial"] is True)
tl = pv["theme_light"]
check("preview theme switch changes hash and stays non-blank",
      tl["hash_changed"] is True and tl["nonblank"] is True)
cs = pv["cache_stats"]
check("preview cache counters hits=1 renders=4 invalidations=1",
      cs["hits"] == 1 and cs["renders"] == 4 and cs["invalidations"] == 1,
      json.dumps({k: cs[k] for k in ("hits", "renders", "invalidations")}))
check("preview cache holds only latest light entry after invalidation",
      len(cs["entries"]) == 1)
lg = pv["legacy_screen_capture"]
check("preview legacy screen capture is blank",
      lg["blank"] is True and lg["ink_pixels"] == 0 and lg["png_valid"] is True)
fr = pv["failure_recovery"]
check("preview render failure recovers with placeholder",
      fr is not None and fr["recovered"] is True
      and fr["placeholder"]["png_valid"] is True
      and fr["placeholder"]["blank"] is False and fr["placeholder"]["ink_pixels"] > 1000)
check("preview provider callable exposed", pv["provider_callable"] is True)

# 有状态缓存键行为
wp = mod.make_world()
a = mod.preview_for(wp, "win_main")
b = mod.preview_for(wp, "win_main")
check("preview stateful first miss then hit",
      a["cache_hit"] is False and b["cache_hit"] is True)
mod.hide_to_tray(wp, "win_main")
ct = mod.preview_for(wp, "win_main")
check("preview stateful tray re-renders offscreen",
      ct["cache_hit"] is False and ct["blank"] is False)
mod.restore_from_tray(wp, "win_main")
cr = mod.preview_for(wp, "win_main")
check("preview stateful restore deterministic same hash",
      cr["png_sha256"] == a["png_sha256"])

# ---------------------------------------------------------------------------
# 6. 状态按窗口生命周期
# ---------------------------------------------------------------------------

lc = reports["win_state_lifecycle"]
seq_events = [s["event"] for s in lc["happy_sequence"]]
check("lifecycle happy event sequence",
      seq_events == ["MAXIMIZE", "RESTORE", "ENTER_FULLSCREEN", "EXIT_FULLSCREEN",
                     "MINIMIZE", "HIDE_TO_TRAY", "RESTORE_FROM_TRAY", "CLOSE"],
      str(seq_events))
check("lifecycle final state DESTROYED", lc["final_state"] == mod.STATE_DESTROYED)
check("lifecycle audit seq monotonic", lc["audit"]["seq_monotonic"] is True)
check("lifecycle second window SHOW -> NORMAL",
      lc["second_window_state"] == mod.STATE_NORMAL)
fe = lc["frame_evidence"]
check("lifecycle visible maximized produced 5 frames",
      fe["visible_maximized_frames"] == 5)
check("lifecycle minimized tick zero frames",
      fe["minimized_tick"]["frames_produced"] == 0)
check("lifecycle tray tick zero frames", fe["tray_tick"]["frames_produced"] == 0)
check("lifecycle total rendered 5 / skipped >= 9",
      fe["total_frames_rendered"] == 5 and fe["total_frames_skipped_hidden"] >= 9,
      str(fe))
check("lifecycle tray preview available non-blank",
      lc["tray_preview_nonblank"] is True and len(lc["tray_preview_sha"]) == 64)
dc = lc["destroy_cleanup"]
check("lifecycle destroy removes preview cache entries and marks dead",
      dc["win_main_cache_entries_remaining"] == 0 and dc["window_alive"] is False)
check("lifecycle all 4 illegal attempts rejected",
      lc["illegal_rejected_count"] == 4
      and all(i["rejected"] for i in lc["illegal_transitions"]),
      json.dumps(lc["illegal_transitions"], ensure_ascii=False))
check("lifecycle legacy flag bag desync reproduced",
      lc["legacy_flag_bag"]["desync"] is True
      and lc["legacy_flag_bag"]["derived_mode"] == "CONTRADICTION")
check("lifecycle summary invariants",
      lc["summary"]["single_authoritative_fsm"] is True
      and lc["summary"]["hidden_states_produce_zero_frames"] is True
      and lc["summary"]["illegal_all_rejected"] is True)

# 状态机直接 enforcement
wfsm = mod.make_world()
mod.transition(wfsm, "win_main", "MAXIMIZE")
check("fsm maximize", wfsm["windows"]["win_main"]["state"] == mod.STATE_MAXIMIZED)
wtray = mod.make_world()
mod.hide_to_tray(wtray, "win_main")
try:
    mod.enter_fullscreen(wtray, "win_main")
    check("fsm tray->fullscreen illegal", False)
except mod.ChromeStateError:
    check("fsm tray->fullscreen illegal rejected", True)
mod.close_window(wfsm, "win_main")
try:
    mod.toggle_maximize(wfsm, "win_main")
    check("fsm destroyed maximize illegal", False)
except mod.ChromeStateError:
    check("fsm destroyed maximize illegal rejected", True)

# ---------------------------------------------------------------------------
# 7. 九个生命周期入口
# ---------------------------------------------------------------------------

load1 = reports["load_chrome"]
load2 = mod.load_chrome(1)
check("load(1) bootstrap report",
      load1["ok"] and load1["loaded"] and load1["monitor_count"] == 2
      and load1["window_count"] == 1 and load1["schema"] == mod.CHROME_SCHEMA)
check("load(1) idempotent on global registry",
      load2["ok"] and load2["already_loaded"] is True)

b = reports["build_chrome"]
check("build(1) capabilities all true and scales [1,2]",
      b["ok"] and b["built"] and all(b["capabilities"].values())
      and b["scales"] == [1.0, 2.0], json.dumps(b["capabilities"], ensure_ascii=False))

rd = reports["render_chrome"]
check("render(1) descriptors aligned and previews non-blank",
      rd["ok"] and rd["descriptor_count"] == 3
      and rd["all_hit_rects_aligned"] is True
      and rd["all_previews_nonblank"] is True)

vd = reports["validate_chrome"]
check("validate(1) canonical world valid",
      vd["ok"] and vd["valid"] is True and vd["valid_config"] is True and not vd["errors"])
check("validate(1) six checks all true", all(vd["checks"].values()),
      json.dumps(vd["checks"], ensure_ascii=False))
check("validate(1) rejects all 11 bad configs",
      vd["bad_config_rejected"] is True
      and vd["bad_config_detail"]["bad_configs_total"] == 11
      and len(vd["bad_config_detail"]["rejected"]) == 11)

mt = reports["metrics_chrome"]
check("metrics(1) all six requirements met",
      mt["all_requirements_met"] is True and all(mt["checks"].values()),
      json.dumps(mt["checks"], ensure_ascii=False))
check("metrics(1) quantitative counters",
      mt["metrics"]["lifecycle_transitions"] >= 8
      and mt["metrics"]["layout_recomputes"] >= 6
      and mt["metrics"]["theme_changes"] == 1
      and mt["metrics"]["preview_renders"] == 3
      and mt["metrics"]["canonical_script_ok"] is True)

au = reports["audit_chrome"]
check("audit(1) all six stages ran",
      au["ok"] and au["all_stages_ran"] is True
      and all(au["stage_coverage"].values()),
      json.dumps(au["stage_coverage"], ensure_ascii=False))
check("audit(1) seq monotonic and event list length matches",
      au["seq_monotonic"] is True and au["event_count"] == len(au["events"]))
for required in ("HIT_TEST_SYSTEM_NC", "GESTURE_DOUBLE_CLICK", "LAYOUT_RECOMPUTE",
                 "THEME_CHANGED", "CROSS_SCREEN_DRAG", "PREVIEW_OFFSCREEN_CACHE",
                 "LIFECYCLE"):
    check(f"audit contains {required}", au["by_type"].get(required, 0) >= 1)

fb = reports["fallback_chrome"]
check("fallback(1) all safe + structured errors + 4 scenarios",
      fb["all_safe"] is True and fb["all_errors_structured"] is True
      and fb["scenario_count"] == 4)
for s in fb["scenarios"]:
    check(f"fallback scenario {s['scenario']} recovered with structured error",
          s["recovered"] is True and isinstance(s["error"], dict)
          and bool(s["error"].get("code")))
one = mod.fallback_chrome("SCALE_UNSUPPORTED")
check("fallback named scenario works", one["ok"] and one["recovered"] is True)
try:
    mod.fallback_chrome("NO_SUCH_SCENARIO")
    check("fallback unknown scenario raises", False)
except mod.ChromeConfigError:
    check("fallback unknown scenario raises", True)

dt = reports["determinism_chrome"]
check("determinism(1) two pipelines identical",
      dt["deterministic"] is True and dt["diff"] == []
      and dt["event_count_a"] == dt["event_count_b"], str(dt["diff"][:3]))

rp = reports["replay_chrome"]
check("replay(1) canonical 18 steps all ok",
      rp["ok"] is True and rp["replayed"] == len(mod.CANONICAL_SCRIPT) == 18
      and all(s["ok"] for s in rp["steps"]),
      json.dumps([s for s in rp["steps"] if not s["ok"]], ensure_ascii=False))
_pipe_world, _pipe_run = mod.run_canonical_pipeline()
check("replay(1) final snapshot equals direct canonical pipeline",
      mod.diff_snapshots(rp["final_snapshot"], mod.snapshot_world(_pipe_world)) == [])
custom = [
    {"op": "build", "topology": "dual"},
    {"op": "tap_touchpad"},
    {"op": "double_tap_caption"},
    {"op": "enter_fullscreen"},
    {"op": "exit_fullscreen"},
    {"op": "theme", "theme": "light"},
    {"op": "cross_screen_drag", "frames": 20},
    {"op": "preview"},
    {"op": "validate"},
]
cr = mod.replay_chrome(custom)
check("replay custom script all steps ok and valid",
      cr["ok"] is True and all(s["ok"] for s in cr["steps"])
      and cr["validation"]["valid"] is True,
      json.dumps([s for s in cr["steps"] if not s["ok"]], ensure_ascii=False))
br = mod.replay_chrome([{"op": "nope"}])
check("replay unknown op structured failure (no raise)",
      br["ok"] is False and br["steps"][0]["ok"] is False
      and "error" in br["steps"][0] and br["steps"][0]["error"]["code"] == "UNKNOWN_OP")

# ---------------------------------------------------------------------------
# 8. 有状态 API / 配置往返 / 隔离
# ---------------------------------------------------------------------------

mod.reset_worlds()
fresh = mod.coerce_world(None)
check("reset_worlds + coerce None builds dual world",
      isinstance(fresh, dict) and len(fresh["monitors"]) == 2)

with tempfile.TemporaryDirectory() as td:
    cfg = Path(td) / "chrome-config.json"
    cfg.write_text(json.dumps({"topology": "single", "theme": "light"}),
                   encoding="utf-8")
    loaded = mod.load_chrome(str(cfg))
    check("load_chrome(json path) builds single-monitor light world",
          loaded["ok"] is True and loaded["monitor_count"] == 1)

pay_scale = mod.win_scale_convert({"value": 100, "scale": 2.0})
check("payload dict scale path", pay_scale["converted"] == 200)
pay_theme = mod.win_icon_theme({"theme": "light"})
check("payload dict theme path all contrast", pay_theme["all_contrast_ok"] is True)
pay_preview = mod.win_preview_cache({"window_id": "win_main"})
check("payload dict preview path PNG", pay_preview["png_valid"] is True
      and pay_preview["blank"] is False)
pay_hit = mod.win_hit_test([
    {"type": "down", "x": 760, "y": 106, "t_ms": 0, "device": "touchpad"},
    {"type": "move", "x": 762, "y": 106, "t_ms": 16, "device": "touchpad"},
    {"type": "up", "x": 761, "y": 106, "t_ms": 40, "device": "touchpad"},
])
check("direct event-sequence hit path no drag",
      pay_hit["gesture"] == "caption_tap" and pay_hit["drag_started"] is False)

# PNG 编码器基础签名
png = mod.encode_png(1, 1, bytes([255, 0, 0, 255]))
check("png encoder emits signature and valid chunk structure",
      png[:8] == b"\x89PNG\r\n\x1a\n" and mod.png_is_valid(png))

print()
print(f"checks run: {checks_run}, failures: {len(failures)}")
if failures:
    print("SOME FAILED:")
    for f in failures:
        print("  -", f)
    print("SOME FAILED")
    sys.exit(1)
print("ALL PASS")
sys.exit(0)
