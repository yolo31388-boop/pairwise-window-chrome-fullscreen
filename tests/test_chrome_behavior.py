"""desktop.chrome 六项修复的行为回归测试。

与仓库自带的 tests/test_chrome.py（15 个 ``f(1) is not None`` 契约）
互补：这里逐条断言六个修复原则的可观察行为与精确数值。
全部为纯 Python、无第三方依赖。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import desktop.chrome as mod


ENTRIES = [
    "win_hit_test", "win_fullscreen_relayout", "win_icon_theme",
    "win_scale_convert", "win_preview_cache", "win_state_lifecycle",
    "load_chrome", "build_chrome", "render_chrome", "validate_chrome",
    "metrics_chrome", "audit_chrome", "fallback_chrome",
    "determinism_chrome", "replay_chrome",
]


@pytest.fixture(autouse=True)
def _reset_registry():
    mod.reset_worlds()
    yield
    mod.reset_worlds()


# ---------------------------------------------------------------------------
# 0. 统一契约
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_every_entry_f1_returns_ok_dict(name):
    r = getattr(mod, name)(1)
    assert isinstance(r, dict)
    assert r.get("ok", True) is not False


def test_contract_file_still_passes_independently():
    # 原始契约用例的最小要求：15 个入口均可被 getattr 并以 (1) 调用
    for name in ENTRIES:
        assert callable(getattr(mod, name))
        assert getattr(mod, name)(1) is not None


# ---------------------------------------------------------------------------
# 1. 命中按系统非客户区
# ---------------------------------------------------------------------------

def test_touchpad_tap_below_system_threshold_is_not_drag():
    h = mod.win_hit_test(1)
    tap = h["touchpad_single_tap"]["fixed"]
    assert tap["gesture"] == "caption_tap"
    assert tap["drag_started"] is False
    assert tap["threshold_crossed"] is False
    assert tap["max_displacement_dip"] < mod.DRAG_THRESHOLD_DIP
    assert tap["device"] == "touchpad"
    # 旧 1px 阈值路径把同样的抖动升级成拖动
    legacy = h["touchpad_single_tap"]["legacy"]
    assert legacy["drag_started"] is True
    assert legacy["window_followed"] is True
    assert h["summary"]["touchpad_tap_correct_by_system_nc"] is True
    assert h["summary"]["touchpad_tap_misclassified_by_legacy"] is True


def test_touchpad_double_tap_toggles_maximize_via_system_semantics():
    h = mod.win_hit_test(1)
    dbl = h["touchpad_double_tap"]
    assert dbl["fixed"]["double_click"] is True
    assert dbl["fixed"]["gesture"] == "double_click_maximize"
    assert dbl["fixed"]["drag_started"] is False
    assert dbl["fixed_maximize_toggled"] is True
    assert dbl["state_after"] == mod.STATE_MAXIMIZED
    assert dbl["legacy"]["gesture"] == "drag"
    assert dbl["legacy_never_double_clicks"] is True


def test_real_mouse_drag_crosses_threshold_and_moves():
    h = mod.win_hit_test(1)
    drag = h["mouse_real_drag"]["fixed"]
    assert drag["gesture"] == "drag"
    assert drag["drag_started"] is True
    assert drag["drag_distance_dip"] > mod.DRAG_THRESHOLD_DIP
    assert drag["drag_delta_dip"][0] > 300


def test_nc_hit_codes_are_system_codes():
    w = mod.make_world()
    layout = w["windows"]["win_main"]["layout"]
    assert mod.nonclient_hit_test(layout, 760, 106)["code"] == mod.HT_CAPTION
    close = next(b for b in layout["buttons"] if b["id"] == "close")
    cx = close["hit_dip"][0] + 23
    cy = close["hit_dip"][1] + 16
    assert mod.nonclient_hit_test(layout, cx, cy)["code"] == mod.HT_CLOSE
    assert mod.nonclient_hit_test(layout, 700, 500)["code"] == mod.HT_CLIENT
    assert mod.nonclient_hit_test(layout, 5, 5)["code"] == mod.HT_NOWHERE
    # 三个按钮码都能命中
    for btn in layout["buttons"]:
        bx = btn["hit_dip"][0] + btn["hit_dip"][2] / 2
        by = btn["hit_dip"][1] + btn["hit_dip"][3] / 2
        assert mod.nonclient_hit_test(layout, bx, by)["code"] == btn["code"]


def test_button_click_close_destroys_window():
    w = mod.make_world()
    layout = w["windows"]["win_main"]["layout"]
    close = next(b for b in layout["buttons"] if b["id"] == "close")
    events = mod.button_click_events(close["hit_dip"])
    rep = mod.classify_gesture(events, layout)
    assert rep["gesture"] == "button_click"
    assert rep["action"] == mod.ACTION_CLOSE
    applied = mod.apply_gesture(w, "win_main", rep)
    assert applied["applied"] is True
    assert w["windows"]["win_main"]["state"] == mod.STATE_DESTROYED
    assert w["windows"]["win_main"]["alive"] is False


def test_hit_test_point_converts_physical_coords_on_4k():
    w = mod.make_world({"window_monitor": mod.MON_4K,
                        "window_rect": [2040, 80, 1280, 760]})
    layout = w["windows"]["win_main"]["layout"]
    close = next(b for b in layout["buttons"] if b["id"] == "close")
    cx = close["visual_px"][0] + close["visual_px"][2] / 2
    cy = close["visual_px"][1] + close["visual_px"][3] / 2
    hit = mod.hit_test_point(w, cx, cy)
    assert hit["code"] == mod.HT_CLOSE
    assert hit["monitor_id"] == mod.MON_4K
    assert hit["scale"] == 2.0


# ---------------------------------------------------------------------------
# 2. 全屏按布局重算
# ---------------------------------------------------------------------------

def test_fullscreen_relayout_demo_numbers():
    f = mod.win_fullscreen_relayout(1)
    assert f["fixed_lap"]["titlebar_height_dip"] == 0
    assert f["fixed_lap"]["content_dip"] == [0, 0, 1920, 1080]
    assert f["fixed_lap"]["top_clipped_dip"] == 0
    assert f["fixed_lap"]["all_invariants_true"] is True
    assert f["fixed_4k"]["content_px"] == [1920, 0, 3840, 2160]
    assert f["fixed_4k"]["top_clipped_px"] == 0
    # 旧缺陷：32 DIP 陈旧标题栏 -> 100% 屏裁 32px、200% 屏裁 64px
    assert f["legacy_lap"]["top_clipped_px"] == 32
    assert f["legacy_4k"]["top_clipped_px"] == 64
    assert f["contrast"]["clipping_elimulated"] is True
    assert f["events"]["layout_recompute_count"] >= 2


def test_stateful_fullscreen_enter_exit_restores_layout():
    w = mod.make_world()
    mod.enter_fullscreen(w, "win_main")
    layout = w["windows"]["win_main"]["layout"]
    assert layout["window_state"] == mod.STATE_FULLSCREEN
    assert layout["titlebar_height_dip"] == 0
    assert layout["window_rect_dip"] == [0, 0, 1920, 1080]
    assert all(layout["invariants"].values())
    mod.exit_fullscreen(w, "win_main")
    layout2 = w["windows"]["win_main"]["layout"]
    assert layout2["window_state"] == mod.STATE_NORMAL
    assert layout2["titlebar_height_dip"] == mod.TITLEBAR_H_DIP
    assert layout2["window_rect_dip"] == [120, 90, 1280, 760]
    assert any(e["type"] == "LAYOUT_RECOMPUTE" for e in w["events"])


def test_fullscreen_from_maximized_returns_to_maximized():
    w = mod.make_world()
    mod.transition(w, "win_main", "MAXIMIZE")
    mod.enter_fullscreen(w, "win_main")
    assert w["windows"]["win_main"]["state"] == mod.STATE_FULLSCREEN
    mod.exit_fullscreen(w, "win_main")
    assert w["windows"]["win_main"]["state"] == mod.STATE_MAXIMIZED


# ---------------------------------------------------------------------------
# 3. 图标按主题色适配
# ---------------------------------------------------------------------------

def test_theme_contrast_and_adaptive_colors():
    t = mod.win_icon_theme(1)
    assert t["dark"]["all_contrast_ok"] is True
    assert t["light_fixed"]["all_contrast_ok"] is True
    assert t["light_fixed"]["min_contrast"] >= mod.MIN_ICON_CONTRAST
    for style in t["light_fixed"]["icon_styles"].values():
        assert style["color"].upper() == "#1F1F1F"
        assert style["meets_text_contrast"] is True
    # 旧硬编码白色在浅色底上对比度约 1.1 -> 三个按钮全不可见
    legacy = t["legacy_hardcoded_white_on_light"]
    assert legacy["invisible_count"] == 3
    assert legacy["all_buttons_invisible"] is True
    assert all(r < mod.MIN_UI_CONTRAST for r in legacy["contrast_ratios"].values())
    assert t["light_fixed"]["png_hash_changed_vs_dark"] is True
    assert t["high_contrast"]["all_contrast_ok"] is True


def test_apply_system_theme_switches_tokens_and_icons():
    w = mod.make_world({"theme": mod.THEME_DARK})
    rep = mod.apply_system_theme(w, mod.THEME_LIGHT)
    assert rep["new_theme"] == "light"
    assert rep["all_icons_contrast_ok"] is True
    layout = w["windows"]["win_main"]["layout"]
    for btn in layout["buttons"]:
        assert btn["glyph_color"].upper() == "#1F1F1F"
        assert btn["contrast_ratio"] >= mod.MIN_ICON_CONTRAST
    assert any(e["type"] == "THEME_CHANGED" for e in w["events"])


def test_unknown_theme_rejected():
    with pytest.raises(mod.ChromeConfigError):
        mod.resolve_icon_style("neon", "caption")
    w = mod.make_world()
    with pytest.raises(mod.ChromeConfigError):
        mod.apply_system_theme(w, "neon")


def test_icon_png_is_valid_and_color_visible():
    cache = mod.IconRasterCache()
    dark = mod.render_icon_png("close", "#FFFFFF", theme="dark", cache=cache)
    light = mod.render_icon_png("close", "#1F1F1F", theme="light", cache=cache)
    assert mod.png_is_valid(dark["png"])
    assert dark["ink_pixels"] > 0
    assert dark["png_sha256"] != light["png_sha256"]
    again = mod.render_icon_png("close", "#FFFFFF", theme="dark", cache=cache)
    assert again["cache_hit"] is True
    assert cache.renders == 2 and cache.hits == 1


# ---------------------------------------------------------------------------
# 4. 按钮按缩放换算
# ---------------------------------------------------------------------------

def test_scale_conversion_math():
    assert mod.convert_coordinates(100, 2.0, "dip_to_physical") == 200
    assert mod.convert_coordinates(200, 2.0, "physical_to_dip") == 100.0
    mon = mod.canonical_monitors()["mon_4k"]
    assert mod.dip_rect_to_physical([3274, 80, 46, 32], mon) == [4628, 160, 92, 64]
    rt = mod.physical_rect_to_dip([4628, 160, 92, 64], mon)
    assert rt[:2] == [3274.0, 80.0]
    assert mod.snap_supported_scale(2.5) == 2.5
    assert mod.snap_supported_scale(1.3) == 1.25
    for bad in (0, -1, "x"):
        with pytest.raises(mod.ChromeConfigError):
            mod.normalize_scale(bad)


def test_button_alignment_fixed_vs_legacy():
    s = mod.win_scale_convert(1)
    a = s["alignment"]
    assert a["samples"] == 27
    assert a["fixed_matches"] == 27
    assert a["fixed_alignment_rate"] == 1.0
    assert a["all_fixed_aligned"] is True
    assert a["legacy_matches"] == 0
    assert a["legacy_alignment_rate"] == 0.0
    assert a["max_center_deviation_px"] > 1000
    assert s["all_hit_rects_equal_visual"] is True


def test_cross_screen_drag_keeps_hit_aligned():
    w = mod.make_world({"window_monitor": mod.MON_LAP})
    drag = mod.simulate_cross_screen_drag(w, "win_main", frames=60)
    assert drag["scales_seen"] == [1.0, 2.0]
    assert drag["boundary_frame"] is not None
    assert drag["fixed_always_aligned"] is True
    assert drag["fixed_max_hit_visual_deviation_px"] == 0.0
    assert drag["legacy_misaligned_frames_on_hidpi"] > 0
    assert drag["end_monitor"] == mod.MON_4K


# ---------------------------------------------------------------------------
# 5. 预览按离屏缓存
# ---------------------------------------------------------------------------

def test_preview_png_nonblank_and_cache_hit():
    p = mod.win_preview_cache(1)
    init = p["initial"]
    assert mod.png_is_valid(init["png"])
    assert init["png_sha256"] and len(init["png_sha256"]) == 64
    assert init["blank"] is False
    assert init["ink_ratio"] > 0.01
    assert p["second_call"]["cache_hit"] is True
    assert p["second_call"]["same_sha"] is True


def test_tray_and_restore_previews_never_blank():
    p = mod.win_preview_cache(1)
    assert p["hide_to_tray"]["tray_preview_nonblank"] is True
    assert p["hide_to_tray"]["render_tick"]["frames_produced"] == 0
    assert p["restore_from_tray"]["restored_preview_nonblank"] is True
    assert p["restore_from_tray"]["deterministic_same_pixels_as_initial"] is True
    assert p["theme_light"]["hash_changed"] is True
    # 旧抓屏路径在托盘下就是空白
    assert p["legacy_screen_capture"]["blank"] is True
    assert p["legacy_screen_capture"]["ink_pixels"] == 0
    assert p["failure_recovery"]["recovered"] is True


def test_preview_cache_stateful_lifecycle_keys():
    w = mod.make_world()
    r1 = mod.preview_for(w, "win_main")
    r2 = mod.preview_for(w, "win_main")
    assert r1["cache_hit"] is False and r2["cache_hit"] is True
    mod.hide_to_tray(w, "win_main")
    rt = mod.preview_for(w, "win_main")
    assert rt["cache_hit"] is False and rt["blank"] is False
    mod.restore_from_tray(w, "win_main")
    rr = mod.preview_for(w, "win_main")
    assert rr["png_sha256"] == r1["png_sha256"]
    assert w["preview_cache"].hits == 1
    assert w["preview_cache"].renders >= 3


def test_thumbnail_provider_placeholder_on_failure():
    w = mod.make_world()
    provider = mod.TaskbarThumbnailProvider(w)
    good = provider.thumbnail("win_main")
    assert good["png_valid"] and not good["blank"]
    ph = mod.placeholder_preview(w)
    assert ph["png_valid"] and not ph["blank"]
    legacy = mod.legacy_blank_preview()
    assert legacy["blank"] and mod.png_is_valid(legacy["png"])


# ---------------------------------------------------------------------------
# 6. 状态按窗口生命周期
# ---------------------------------------------------------------------------

def test_lifecycle_happy_path_and_illegal_rejections():
    l = mod.win_state_lifecycle(1)
    events = [s["event"] for s in l["happy_sequence"]]
    assert events == ["MAXIMIZE", "RESTORE", "ENTER_FULLSCREEN",
                      "EXIT_FULLSCREEN", "MINIMIZE", "HIDE_TO_TRAY",
                      "RESTORE_FROM_TRAY", "CLOSE"]
    assert l["final_state"] == mod.STATE_DESTROYED
    assert l["audit"]["seq_monotonic"] is True
    assert l["illegal_rejected_count"] == 4
    assert all(i["rejected"] for i in l["illegal_transitions"])
    assert l["destroy_cleanup"]["win_main_cache_entries_remaining"] == 0
    assert l["destroy_cleanup"]["window_alive"] is False
    assert l["legacy_flag_bag"]["desync"] is True


def test_state_machine_transition_table_enforced():
    w = mod.make_world()
    mod.transition(w, "win_main", "MAXIMIZE")
    assert w["windows"]["win_main"]["state"] == mod.STATE_MAXIMIZED
    # 托盘态不能直接全屏
    w2 = mod.make_world()
    mod.hide_to_tray(w2, "win_main")
    with pytest.raises(mod.ChromeStateError):
        mod.enter_fullscreen(w2, "win_main")
    # 已销毁窗口不能再迁移
    mod.close_window(w, "win_main")
    with pytest.raises(mod.ChromeStateError):
        mod.toggle_maximize(w, "win_main")
    with pytest.raises(mod.ChromeStateError):
        mod.transition(w, "ghost", "CLOSE")


def test_render_loop_pauses_when_hidden():
    w = mod.make_world()
    assert mod.tick_render(w, "win_main", 6)["frames_produced"] == 6
    mod.minimize_window(w, "win_main")
    assert mod.tick_render(w, "win_main", 5)["frames_produced"] == 0
    mod.transition(w, "win_main", "RESTORE")
    mod.hide_to_tray(w, "win_main")
    assert mod.tick_render(w, "win_main", 7)["frames_produced"] == 0
    assert w["counters"]["frames_rendered"] == 6
    assert w["counters"]["frames_skipped_hidden"] == 12


# ---------------------------------------------------------------------------
# 7. 生命周期入口与管线
# ---------------------------------------------------------------------------

def test_validate_entry_reports_all_checks_and_bad_battery():
    v = mod.validate_chrome(1)
    assert v["ok"] is True
    assert v["valid"] is True
    assert all(v["checks"].values())
    assert v["bad_config_rejected"] is True
    assert v["bad_config_detail"]["bad_configs_total"] == 11
    assert len(v["bad_config_detail"]["rejected"]) == 11


def test_metrics_all_six_requirements_met():
    m = mod.metrics_chrome(1)
    assert m["all_requirements_met"] is True
    assert set(m["checks"]) == {
        "hit_system_nonclient", "fullscreen_relayout", "icon_theme_adaptive",
        "scale_conversion", "preview_offscreen_cache", "state_lifecycle"}
    assert all(m["checks"].values())
    assert m["metrics"]["canonical_script_ok"] is True
    assert m["metrics"]["lifecycle_transitions"] >= 8


def test_audit_covers_six_stages_with_monotonic_seq():
    a = mod.audit_chrome(1)
    assert a["all_stages_ran"] is True
    assert all(a["stage_coverage"].values())
    assert a["seq_monotonic"] is True
    assert a["event_count"] == len(a["events"])
    for required in ("HIT_TEST_SYSTEM_NC", "GESTURE_DOUBLE_CLICK",
                     "LAYOUT_RECOMPUTE", "THEME_CHANGED", "CROSS_SCREEN_DRAG",
                     "PREVIEW_OFFSCREEN_CACHE", "LIFECYCLE"):
        assert a["by_type"].get(required, 0) >= 1


def test_fallback_matrix_and_named_scenario():
    fb = mod.fallback_chrome(1)
    assert fb["all_safe"] is True
    assert fb["all_errors_structured"] is True
    assert fb["scenario_count"] == 4
    names = {s["scenario"] for s in fb["scenarios"]}
    assert names == {"UNKNOWN_THEME", "SCALE_UNSUPPORTED",
                     "MONITOR_DISCONNECTED", "PREVIEW_RENDER_FAILED"}
    one = mod.fallback_chrome("MONITOR_DISCONNECTED")
    assert one["recovered"] is True
    assert one["error"]["code"] == "MONITOR_LOST"
    with pytest.raises(mod.ChromeConfigError):
        mod.fallback_chrome("NO_SUCH_SCENARIO")


def test_determinism_two_pipelines_identical():
    d = mod.determinism_chrome(1)
    assert d["deterministic"] is True
    assert d["diff"] == []
    assert d["event_count_a"] == d["event_count_b"]


def test_replay_canonical_and_custom_scripts():
    r = mod.replay_chrome(1)
    assert r["ok"] is True
    assert r["replayed"] == len(mod.CANONICAL_SCRIPT) == 18
    assert all(s["ok"] for s in r["steps"])
    assert r["validation"]["valid"] is True

    custom = [
        {"op": "build", "topology": "dual"},
        {"op": "tap_touchpad"},
        {"op": "enter_fullscreen"},
        {"op": "exit_fullscreen"},
        {"op": "theme", "theme": "light"},
        {"op": "preview"},
        {"op": "validate"},
    ]
    cr = mod.replay_chrome(custom)
    assert cr["ok"] is True
    assert all(s["ok"] for s in cr["steps"])
    assert cr["validation"]["valid"] is True

    bad = mod.replay_chrome([{"op": "totally_unknown"}])
    assert bad["ok"] is False
    assert bad["steps"][0]["ok"] is False
    assert bad["steps"][0]["error"]["code"] == "UNKNOWN_OP"

    # dict 载荷形式
    dr = mod.replay_chrome({"script": [{"op": "tap_touchpad"}]})
    assert dr["ok"] is True


def test_load_idempotent_and_json_config_roundtrip(tmp_path: Path):
    mod.reset_worlds()
    first = mod.load_chrome(1)
    assert first["already_loaded"] is False and first["loaded"] is True
    second = mod.load_chrome(1)
    assert second["already_loaded"] is True
    cfg = tmp_path / "chrome-config.json"
    cfg.write_text(json.dumps({"topology": "single", "theme": "light"}),
                   encoding="utf-8")
    loaded = mod.load_chrome(str(cfg))
    assert loaded["ok"] is True
    assert loaded["monitor_count"] == 1


def test_build_and_render_reports():
    b = mod.build_chrome(1)
    assert b["built"] is True
    assert all(b["capabilities"].values())
    assert b["scales"] == [1.0, 2.0]
    r = mod.render_chrome(1)
    assert r["ok"] is True
    assert r["all_hit_rects_aligned"] is True
    assert r["all_previews_nonblank"] is True
    assert r["descriptor_count"] == 3


def test_snapshot_diff_detects_change():
    w1 = mod.make_world()
    w2 = mod.make_world()
    assert mod.diff_snapshots(mod.snapshot_world(w1),
                              mod.snapshot_world(w2)) == []
    mod.apply_system_theme(w2, mod.THEME_LIGHT)
    diff = mod.diff_snapshots(mod.snapshot_world(w1), mod.snapshot_world(w2))
    assert any("system_theme" in d for d in diff)


def test_png_encoder_signature():
    png = mod.encode_png(2, 1, bytes([255, 0, 0, 255, 0, 255, 0, 255]))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert mod.png_is_valid(png)
