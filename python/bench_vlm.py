import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from PIL import Image, ImageDraw

ROOT_DIR = Path(__file__).resolve().parent.parent
PY_DIR = ROOT_DIR / "python"
HOST_BIN = ROOT_DIR / "macos-host" / ".build" / "release" / "SkydiveHost"

if str(PY_DIR) not in sys.path:
    sys.path.insert(0, str(PY_DIR))

from orchestrator import classify_utterance_regime  # noqa: E402
from turbo_engine import try_zero_observe_preflight  # noqa: E402
from vlm_brain import IncrementalActionExtractor, VLMBrain, load_dotenv_file  # noqa: E402


def _eval_offline_routing() -> list[dict[str, Any]]:
    apps = ["Google Chrome", "Safari", "Antigravity"]
    now_ts = time.monotonic()
    bili_memory = [
        {
            "instruction": "打开哔哩哔哩网页",
            "frontmost_app": "",
            "summary": "已打开哔哩哔哩首页",
            "ts": now_ts - 5.0,
        }
    ]
    netease_memory = [
        {
            "instruction": "打开网易云音乐",
            "frontmost_app": "NeteaseMusic",
            "summary": "已打开网易云音乐",
            "ts": now_ts - 5.0,
        }
    ]
    brain = VLMBrain()
    fanren_url = f"https://search.bilibili.com/all?keyword={quote('凡人修仙传')}"
    quantum_bing = f"https://www.bing.com/search?q={quote('量子计算')}"

    cases: list[tuple[str, bool, dict[str, Any]]] = []

    # 1-3: Pure Bilibili homepage routes
    for idx, phrase in enumerate(("打开哔哩哔哩", "打开哔哩哔哩网页", "去B站"), start=1):
        res = try_zero_observe_preflight(phrase, apps)
        ok = (
            res is not None
            and res[1] == "zero_obs_launch"
            and res[0][0] == {"action": "open_url", "url": "https://www.bilibili.com"}
        )
        cases.append((f"case_{idx}_bili_home", ok, {"instruction": phrase, "result": res}))

    # 4: Context-aware Bilibili search after opening Bilibili
    res4 = try_zero_observe_preflight("搜索《凡人修仙传》", apps, recent_memory=bili_memory)
    ok4 = (
        res4 is not None
        and res4[1] == "context_site_search"
        and res4[0][0].get("url") == fanren_url
    )
    cases.append(("case_4_context_bili_search", ok4, {"instruction": "搜索《凡人修仙传》", "result": res4}))

    # 5: Direct Bilibili search stripping "在" and "《》"
    res5 = try_zero_observe_preflight("在哔哩哔哩搜索《凡人修仙传》", apps)
    ok5 = (
        res5 is not None
        and res5[1] == "zero_obs_launch"
        and res5[0][0].get("url") == fanren_url
    )
    cases.append(("case_5_direct_bili_search", ok5, {"instruction": "在哔哩哔哩搜索《凡人修仙传》", "result": res5}))

    # 6: Compound Bilibili search + play latest episode
    inst6 = "在哔哩哔哩搜索凡人修仙传并点击播放最新一集"
    pf6 = try_zero_observe_preflight(inst6, apps)
    fr6_step1 = brain._try_fast_route(
        inst6,
        1,
        [],
        {"installed_apps": apps, "frontmost_app": "Google Chrome", "window_title": ""},
    )
    fr6_step2 = brain._try_fast_route(
        inst6,
        2,
        [{"step": 1, "action": fr6_step1 or {}, "result": {"ok": True}}],
        {"installed_apps": apps, "frontmost_app": "Google Chrome", "window_title": "Bilibili"},
    )
    ok6 = (
        pf6 is None
        and fr6_step1 == {"action": "open_url", "url": fanren_url}
        and fr6_step2 is None
    )
    cases.append(
        (
            "case_6_compound_bili_followup",
            ok6,
            {"instruction": inst6, "preflight": pf6, "step1": fr6_step1, "step2": fr6_step2},
        )
    )

    # 7: Cold-start web search -> Bing
    res7 = try_zero_observe_preflight("搜索量子计算", apps, recent_memory=[])
    ok7 = (
        res7 is not None
        and res7[1] == "zero_obs_launch"
        and res7[0][0].get("url") == quantum_bing
    )
    cases.append(("case_7_cold_web_search", ok7, {"instruction": "搜索量子计算", "result": res7}))

    # 8: Explicit web search overrides site context
    res8 = try_zero_observe_preflight("打开网页搜索量子计算", apps, recent_memory=bili_memory)
    ok8 = (
        res8 is not None
        and res8[1] == "zero_obs_launch"
        and res8[0][0].get("url") == quantum_bing
    )
    cases.append(("case_8_explicit_web_override", ok8, {"instruction": "打开网页搜索量子计算", "result": res8}))

    # 9: In-app context (NeteaseMusic) suppresses generic Bing preflight
    res9 = try_zero_observe_preflight("搜索周杰伦", apps, recent_memory=netease_memory)
    ok9 = res9 is None
    cases.append(("case_9_inapp_context_suppress", ok9, {"instruction": "搜索周杰伦", "result": res9}))

    # 10: Window tiling fast shortcut
    res10 = try_zero_observe_preflight("窗口放左边", apps)
    ok10 = (
        res10 is not None
        and res10[1] == "sys_fast_route"
        and res10[0][0] == {"action": "window_tile", "layout": "left_half"}
    )
    cases.append(("case_10_window_tile", ok10, {"instruction": "窗口放左边", "result": res10}))

    # 11: Round 6 15s repeat-scroll memory & compound guard
    res11_hit = try_zero_observe_preflight("再滑一点", apps, recent_scroll={"dy": -480, "ts": now_ts - 4.0})
    res11_exp = try_zero_observe_preflight("再滑一点", apps, recent_scroll={"dy": -480, "ts": now_ts - 20.0})
    res11_cmp = try_zero_observe_preflight("再滑一点然后点击登录", apps, recent_scroll={"dy": -480, "ts": now_ts - 1.0})
    ok11 = (
        res11_hit is not None
        and res11_hit[1] == "sys_fast_route"
        and res11_hit[0][0] == {"action": "scroll", "dy": -480}
        and res11_exp is None
        and res11_cmp is None
    )
    cases.append(
        (
            "case_11_repeat_scroll_memory",
            ok11,
            {"hit": res11_hit, "expired": res11_exp, "compound": res11_cmp},
        )
    )

    # 12: Round 6 page/redo/find/zoom shortcuts
    r12_page = try_zero_observe_preflight("翻页", apps)
    r12_redo = try_zero_observe_preflight("重做", apps)
    r12_find = try_zero_observe_preflight("页内查找", apps)
    r12_zoom = try_zero_observe_preflight("放大页面", apps)
    ok12 = (
        r12_page is not None and r12_page[0][0] == {"action": "scroll", "dy": -960}
        and r12_redo is not None and r12_redo[0][0] == {"action": "hotkey", "keys": ["cmd", "shift", "z"]}
        and r12_find is not None and r12_find[0][0] == {"action": "hotkey", "keys": ["cmd", "f"]}
        and r12_zoom is not None and r12_zoom[0][0] == {"action": "hotkey", "keys": ["cmd", "="]}
    )
    cases.append(
        (
            "case_12_round6_shortcuts",
            ok12,
            {"page": r12_page, "redo": r12_redo, "find": r12_find, "zoom": r12_zoom},
        )
    )

    # 13: Round 6 tri-regime semantic endpointing
    regime_checks = {
        "打开 Chrome": classify_utterance_regime("打开 Chrome"),
        "打开 Chrome 然后": classify_utterance_regime("打开 Chrome 然后"),
        "打开": classify_utterance_regime("打开"),
        "播放第": classify_utterance_regime("播放第"),
        "播放": classify_utterance_regime("播放"),
        "播放第205集": classify_utterance_regime("播放第205集"),
        "打开网页": classify_utterance_regime("打开网页"),
        "打开浏览器": classify_utterance_regime("打开浏览器"),
        "打开 github.": classify_utterance_regime("打开 github."),
        "打开「设置": classify_utterance_regime("打开「设置"),
        "今天天气不错": classify_utterance_regime("今天天气不错"),
    }
    ok13 = (
        regime_checks["打开 Chrome"] == "complete"
        and regime_checks["打开 Chrome 然后"] == "incomplete"
        and regime_checks["打开"] == "incomplete"
        and regime_checks["播放第"] == "incomplete"
        and regime_checks["播放"] == "incomplete"
        and regime_checks["播放第205集"] == "complete"
        and regime_checks["打开网页"] == "complete"
        and regime_checks["打开浏览器"] == "complete"
        and regime_checks["打开 github."] == "incomplete"
        and regime_checks["打开「设置"] == "incomplete"
        and regime_checks["今天天气不错"] == "neutral"
    )
    cases.append(("case_13_tri_regime_endpointing", ok13, regime_checks))

    # 14: Spoken filler stripping & browser/webpage launch
    r14_bili = try_zero_observe_preflight("嗯 ，打开哔哩哔哩", apps)
    r14_ref = try_zero_observe_preflight("嗯，刷新页面", apps)
    r14_scr = try_zero_observe_preflight("那个，往下滑", apps)
    r14_chrome = try_zero_observe_preflight("打开谷歌浏览器", apps)
    r14_browser = try_zero_observe_preflight("打开浏览器", apps)
    r14_web = try_zero_observe_preflight("打开网页", apps)
    ok14 = (
        r14_bili is not None and r14_bili[0][0] == {"action": "open_url", "url": "https://www.bilibili.com"}
        and r14_ref is not None and r14_ref[0][0] == {"action": "hotkey", "keys": ["cmd", "r"]}
        and r14_scr is not None and r14_scr[0][0] == {"action": "scroll", "dy": -480}
        and r14_chrome is not None and r14_chrome[0][0] == {"action": "open_app", "name": "Google Chrome"}
        and r14_browser is not None and r14_browser[0][0] == {"action": "open_app", "name": "Google Chrome"}
        and r14_web is not None and r14_web[0][0] == {"action": "open_app", "name": "Google Chrome"}
    )
    cases.append(
        (
            "case_14_spoken_filler_and_browser",
            ok14,
            {"bili": r14_bili, "refresh": r14_ref, "scroll": r14_scr, "chrome": r14_chrome, "web": r14_web},
        )
    )

    # 15: 1-char fuzzy app matching ("Dmagent" -> "DimAgent")
    fuzzy_apps = ["Google Chrome", "DimAgent", "Xcode"]
    r15_dm = try_zero_observe_preflight("打开 Dmagent", fuzzy_apps)
    ok15 = (
        r15_dm is not None
        and r15_dm[1] == "zero_obs_launch"
        and r15_dm[0][0] == {"action": "open_app", "name": "DimAgent"}
    )
    cases.append(("case_15_fuzzy_app_match", ok15, {"result": r15_dm}))

    # 16: Local NetEase Cloud Music protection
    r16_pf_no_app = try_zero_observe_preflight("打开本机上的网易云音乐", apps)
    r16_fr_no_app = brain._try_fast_route(
        "我说的是本地的网易云音乐 App",
        1,
        [],
        {"installed_apps": apps, "frontmost_app": "Google Chrome", "window_title": ""},
    )
    r16_pf_with_app = try_zero_observe_preflight("打开本机上的网易云音乐", ["Google Chrome", "NeteaseMusic"])
    ok16 = (
        r16_pf_no_app is None
        and r16_fr_no_app is None
        and r16_pf_with_app is not None
        and r16_pf_with_app[0][0] == {"action": "open_app", "name": "NeteaseMusic"}
    )
    cases.append(
        (
            "case_16_local_netease_guard",
            ok16,
            {"pf_no_app": r16_pf_no_app, "fr_no_app": r16_fr_no_app, "pf_with_app": r16_pf_with_app},
        )
    )

    return [{"name": name, "passed": ok, "detail": detail} for name, ok, detail in cases]


def _run_host_self_test() -> tuple[bool, bool, str]:
    if not HOST_BIN.exists():
        return False, False, f"SkydiveHost binary missing at {HOST_BIN}"
    proc = subprocess.run([str(HOST_BIN), "--self-test"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return False, False, f"SkydiveHost exited {proc.returncode}: {proc.stderr.strip()}"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return False, False, f"Invalid JSON from SkydiveHost: {exc}"
    vq = bool(data.get("viewportQuotaPassed") is True)
    ok = (
        bool(data.get("speechTranscriberAvailable") is True)
        and bool(data.get("syntheticSoMPassed") is True)
        and bool(data.get("windowCoordMappingPassed") is True)
        and vq
    )
    return ok, vq, ""


def _bench_sse_extractor() -> tuple[bool, float, list[dict[str, Any]]]:
    payload = '{"actions": [{"action": "hover", "id": 66}, {"action": "click_id", "id": 67, "count": 1}, {"action": "done", "summary": "ok"}]}'
    chunks = [payload[i : i + 7] for i in range(0, len(payload), 7)]
    extractor = IncrementalActionExtractor()
    t0 = time.perf_counter()
    extracted: list[dict[str, Any]] = []
    for ch in chunks:
        extracted.extend(extractor.feed(ch))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    ok = [a.get("action") for a in extracted] == ["hover", "click_id", "done"]
    return ok, elapsed_ms, extracted


def _build_synthetic_80_som_case(out_path: Path) -> tuple[list[dict[str, Any]], set[int], set[int]]:
    width, height = 1280, 720
    img = Image.new("RGB", (width, height), color=(248, 249, 252))
    draw = ImageDraw.Draw(img)

    # Top browser tab strip + toolbar chrome background
    draw.rectangle([0, 0, width, 96], fill=(232, 235, 240))
    draw.rectangle([0, 96, width, 120], fill=(220, 224, 232))

    elements: list[dict[str, Any]] = []
    tab_ids: set[int] = set()
    # [1..12] Top-bar tabs (y < 125)
    for idx in range(12):
        el_id = idx + 1
        tab_ids.add(el_id)
        x_norm = 55 + idx * 78
        y_norm = 55
        elements.append(
            {
                "id": el_id,
                "source": "ax",
                "role": "tab",
                "text": f"标签页{el_id}",
                "x": x_norm,
                "y": y_norm,
                "w": 68,
                "h": 34,
            }
        )

    # [13..80] Webpage content elements (y >= 160), including "...", "204", "205 预告"
    page_labels: dict[int, tuple[str, str]] = {
        13: ("input", "搜索哔哩哔哩"),
        14: ("text", "凡人修仙传 更新至第204话"),
        15: ("tab", "1-50"),
        16: ("tab", "51-100"),
        17: ("tab", "101-150"),
        18: ("tab", "151-200"),
        19: ("tab", "201-204"),
        66: ("button", "..."),
        67: ("button", "204"),
        68: ("button", "205 预告"),
    }
    valid_target_ids = {66, 67}
    for el_id in range(13, 81):
        slot = el_id - 13
        row = slot // 10
        col = slot % 10
        x_norm = 80 + col * 92
        y_norm = 175 + row * 72
        role, label = page_labels.get(el_id, ("button", f"选集{el_id}"))
        elements.append(
            {
                "id": el_id,
                "source": "ax",
                "role": role,
                "text": label,
                "x": x_norm,
                "y": y_norm,
                "w": 76 if role != "input" else 220,
                "h": 38,
            }
        )

    for el in elements:
        bw = max(24, int(el["w"] / 1000.0 * width))
        bh = max(20, int(el["h"] / 1000.0 * height))
        cx = int(el["x"] / 1000.0 * width)
        cy = int(el["y"] / 1000.0 * height)
        x0 = max(0, cx - bw // 2)
        y0 = max(0, cy - bh // 2)
        x1 = min(width - 1, x0 + bw)
        y1 = min(height - 1, y0 + bh)
        draw.rectangle([x0, y0, x1, y1], outline=(255, 58, 48), width=2)
        draw.rectangle([x0, y0, min(width - 1, x0 + 26), min(height - 1, y0 + 16)], fill=(217, 46, 33))
        draw.text((x0 + 3, y0 + 2), str(el["id"]), fill=(255, 255, 255))
        draw.text((x0 + 4, min(height - 14, y0 + 18)), el["text"][:12], fill=(20, 20, 24))

    img.save(out_path, format="JPEG", quality=76)
    return elements, valid_target_ids, tab_ids


async def _run_online_bench() -> dict[str, Any]:
    load_dotenv_file()
    old_fast = os.environ.get("SKYDIVE_FAST_GROUND")
    os.environ["SKYDIVE_FAST_GROUND"] = "0"
    try:
        brain = VLMBrain()
        await brain.aensure_loaded()
        with tempfile.TemporaryDirectory() as tmpdir:
            som_path = Path(tmpdir) / "bench_som_80.jpg"
            elements, valid_target_ids, tab_ids = _build_synthetic_80_som_case(som_path)
            screen_info = {
                "frontmost_app": "Google Chrome",
                "window_title": "凡人修仙传 - 哔哩哔哩",
                "capture_mode": "window",
                "installed_apps": ["Google Chrome", "Safari"],
                "ui_elements": elements,
            }
            vlm_turns: list[dict[str, Any]] = []
            session_ctx = {"recent_tasks": [], "scratchpad": "", "vlm_turns": vlm_turns}
            instruction = "点击播放凡人修仙传最新一集"

            # Cold request
            t0 = time.perf_counter()
            cold_ttfa_ms = -1
            cold_actions: list[dict[str, Any]] = []
            async for act, _tag in brain.decide_next_actions_stream(
                instruction,
                1,
                [],
                str(som_path),
                screen_info,
                session_context=session_ctx,
            ):
                if cold_ttfa_ms < 0:
                    cold_ttfa_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                cold_actions.append(act)

            first_act = cold_actions[0] if cold_actions else {}
            chosen_id = first_act.get("id")
            grounding_passed = (
                first_act.get("action") == "click_id"
                and isinstance(chosen_id, int)
                and chosen_id in valid_target_ids
                and chosen_id not in tab_ids
                and chosen_id != 68
            )

            # Warm prefix KV request
            t1 = time.perf_counter()
            warm_ttfa_ms = -1
            warm_actions: list[dict[str, Any]] = []
            hist = [{"step": 1, "action": first_act, "result": {"ok": True, "settled": True}}]
            async for act, _tag in brain.decide_next_actions_stream(
                instruction,
                2,
                hist,
                str(som_path),
                screen_info,
                session_context=session_ctx,
            ):
                if warm_ttfa_ms < 0:
                    warm_ttfa_ms = round((time.perf_counter() - t1) * 1000.0, 1)
                warm_actions.append(act)

            return {
                "mode": "online",
                "backend": brain.backend,
                "is_remote": brain.is_remote,
                "cold_ttfa_ms": cold_ttfa_ms,
                "warm_ttfa_ms": warm_ttfa_ms,
                "first_action": first_act,
                "warm_first_action": warm_actions[0] if warm_actions else {},
                "valid_target_ids": sorted(valid_target_ids),
                "grounding_passed": grounding_passed,
                "all_passed": grounding_passed,
            }
    finally:
        if old_fast is None:
            os.environ.pop("SKYDIVE_FAST_GROUND", None)
        else:
            os.environ["SKYDIVE_FAST_GROUND"] = old_fast


def run_offline_bench() -> dict[str, Any]:
    t0 = time.perf_counter()
    routing_cases = _eval_offline_routing()
    routing_passed = sum(1 for c in routing_cases if c["passed"])
    routing_total = len(routing_cases)

    self_test_ok, viewport_quota_ok, self_test_err = _run_host_self_test()
    sse_ok, sse_parse_ms, _ = _bench_sse_extractor()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    all_passed = (
        routing_passed == routing_total
        and self_test_ok
        and viewport_quota_ok
        and sse_ok
    )
    return {
        "mode": "offline",
        "routing_total": routing_total,
        "routing_passed": routing_passed,
        "routing_accuracy": round(routing_passed / max(1, routing_total), 4),
        "routing_cases": [{"name": c["name"], "passed": c["passed"]} for c in routing_cases],
        "failed_cases": [c for c in routing_cases if not c["passed"]],
        "self_test_passed": self_test_ok,
        "viewport_quota_passed": viewport_quota_ok,
        "self_test_error": self_test_err,
        "sse_passed": sse_ok,
        "sse_parse_ms": sse_parse_ms,
        "elapsed_ms": elapsed_ms,
        "all_passed": all_passed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Skydive-MVP VLM & Routing Benchmark CLI")
    parser.add_argument("--offline", action="store_true", help="Run zero-network offline routing, SoM quota & SSE benchmark")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()

    load_dotenv_file()
    if args.offline:
        report = run_offline_bench()
    else:
        report = asyncio.run(_run_online_bench())

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        if report["mode"] == "offline":
            print(
                f"[bench_vlm] offline: routing={report['routing_passed']}/{report['routing_total']} "
                f"self_test={report['self_test_passed']} viewport_quota={report['viewport_quota_passed']} "
                f"sse={report['sse_passed']} ({report['sse_parse_ms']}ms) total={report['elapsed_ms']}ms"
            )
            if report.get("failed_cases"):
                print("Failed routing cases:", json.dumps(report["failed_cases"], ensure_ascii=False))
        else:
            print(
                f"[bench_vlm] online ({report['backend']}): grounding_passed={report['grounding_passed']} "
                f"cold_ttfa_ms={report['cold_ttfa_ms']} warm_ttfa_ms={report['warm_ttfa_ms']} "
                f"first_action={report['first_action']}"
            )
    return 0 if report.get("all_passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
