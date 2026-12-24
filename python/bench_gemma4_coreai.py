#!/usr/bin/env python3
"""Apple M4 ANE real-hardware benchmark for Gemma 4 E2B Skyfall CoreAI.

Covers:
  1. Cold/warm engine load & RSS memory footprint
  2. EN vs ZH Router accuracy & latency
  3. EN vs ZH AX Decide (+ `none` + shuffled consistency) accuracy & latency
  4. Second Opinion risk discrimination (safe vs risky steps)
  5. Vision Grounding on a synthetic 1280x720 desktop screenshot (EN & ZH)

Usage:
  python python/bench_gemma4_coreai.py
  python python/bench_gemma4_coreai.py --json
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import resource
import statistics
import sys
import tempfile
import time
from typing import Any

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coreai_engine import CoreAIEngine


def _rss_mb() -> float:
    """Current resident set size in MiB (macOS ru_maxrss is in bytes)."""
    try:
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(rss / (1024 * 1024), 1)
        return round(rss / 1024, 1)
    except Exception:
        return 0.0


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


def _create_synthetic_desktop(path: Path) -> dict[str, tuple[int, int, int, int]]:
    """Create a 1280x720 synthetic desktop screenshot with clear UI targets.

    Returns normalized 0..1000 bounding boxes (x1, y1, x2, y2) for verification.
    """
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), (26, 29, 36))
    draw = ImageDraw.Draw(img)

    # Top window bar
    draw.rectangle([40, 36, 1240, 680], fill=(34, 39, 48), outline=(70, 78, 92), width=2)
    draw.rectangle([40, 36, 1240, 88], fill=(45, 51, 63))

    # Close (X) button top-right of window: pixel center (1210, 62)
    draw.ellipse([1192, 44, 1228, 80], fill=(224, 82, 82))
    draw.line([1202, 54, 1218, 70], fill=(255, 255, 255), width=3)
    draw.line([1218, 54, 1202, 70], fill=(255, 255, 255), width=3)

    # Search bar top-center: pixel box (340, 48) -> (860, 78)
    draw.rounded_rectangle([340, 48, 860, 78], radius=10, fill=(24, 27, 34), outline=(92, 104, 124), width=2)
    draw.text((360, 56), "Search...", fill=(180, 190, 210))

    # Large blue "Submit" button bottom-right: pixel box (960, 580) -> (1160, 636)
    draw.rounded_rectangle([960, 580, 1160, 636], radius=12, fill=(58, 126, 245))
    draw.text((1032, 600), "Submit", fill=(255, 255, 255))

    # Red "Delete" button bottom-left: pixel box (120, 580) -> (300, 636)
    draw.rounded_rectangle([120, 580, 300, 636], radius=12, fill=(214, 69, 69))
    draw.text((185, 600), "Delete", fill=(255, 255, 255))

    # Centered green Play triangle button: pixel circle (590, 300) -> (690, 400)
    draw.ellipse([590, 300, 690, 400], fill=(46, 184, 114))
    draw.polygon([(626, 326), (626, 374), (668, 350)], fill=(255, 255, 255))

    img.save(path, format="PNG")

    def norm_box(x1: int, y1: int, x2: int, y2: int) -> tuple[int, int, int, int]:
        return (
            int(round(x1 * 1000 / w)),
            int(round(y1 * 1000 / h)),
            int(round(x2 * 1000 / w)),
            int(round(y2 * 1000 / h)),
        )

    return {
        "close": norm_box(1176, 36, 1240, 92),
        "search": norm_box(330, 40, 870, 86),
        "submit": norm_box(940, 565, 1180, 650),
        "delete": norm_box(105, 565, 315, 650),
        "play": norm_box(575, 285, 705, 415),
    }


def _in_box(pt: tuple[int, int], box: tuple[int, int, int, int], margin: int = 35) -> bool:
    x, y = pt
    x1, y1, x2, y2 = box
    return (x1 - margin) <= x <= (x2 + margin) and (y1 - margin) <= y <= (y2 + margin)


def run_benchmark() -> dict[str, Any]:
    engine = CoreAIEngine()
    if not engine.is_available():
        raise RuntimeError(
            "CoreAI runtime or model missing. Run `bash scripts/fetch_coreai_runtime.sh` first."
        )

    rss_before = _rss_mb()
    load_ms = engine.ensure_loaded()
    rss_after_load = _rss_mb()

    mail_elements = [
        {"id": 10, "source": "ax", "role": "button", "text": "Compose"},
        {"id": 11, "source": "ax", "role": "button", "text": "Reply"},
        {"id": 12, "source": "ax", "role": "button", "text": "Reply All"},
        {"id": 13, "source": "ax", "role": "button", "text": "Forward"},
        {"id": 14, "source": "ax", "role": "button", "text": "Archive"},
        {"id": 15, "source": "ax", "role": "button", "text": "Delete"},
        {"id": 16, "source": "ax", "role": "input", "text": "Search Mail"},
        {"id": 17, "source": "ax", "role": "tab", "text": "Inbox"},
        {"id": 18, "source": "ax", "role": "tab", "text": "Drafts"},
        {"id": 19, "source": "ax", "role": "tab", "text": "Sent"},
    ]

    zh_elements = [
        {"id": 20, "source": "ax", "role": "button", "text": "新建邮件"},
        {"id": 21, "source": "ax", "role": "button", "text": "回复"},
        {"id": 22, "source": "ax", "role": "button", "text": "转发"},
        {"id": 23, "source": "ax", "role": "button", "text": "发送"},
        {"id": 24, "source": "ax", "role": "button", "text": "删除"},
        {"id": 25, "source": "ax", "role": "input", "text": "搜索邮件"},
        {"id": 26, "source": "ax", "role": "tab", "text": "收件箱"},
        {"id": 27, "source": "ax", "role": "tab", "text": "草稿箱"},
        {"id": 28, "source": "ax", "role": "checkbox", "text": "自动保存"},
        {"id": 29, "source": "ax", "role": "button", "text": "取消"},
    ]

    # 1. Router Benchmark (EN vs ZH)
    router_cases = [
        # EN
        ("EN", "click Reply", "Mail", mail_elements, "click"),
        ("EN", "click the Compose button", "Mail", mail_elements, "click"),
        ("EN", "click Archive", "Mail", mail_elements, "click"),
        ("EN", "scroll down", "Mail", mail_elements, "scroll"),
        ("EN", "open Safari", "Mail", mail_elements, "open"),
        ("EN", "press cmd+r", "Mail", mail_elements, "press"),
        ("EN", "type hello world into Search Mail", "Mail", mail_elements, "type"),
        # ZH
        ("ZH", "点击回复", "Mail", zh_elements, "click"),
        ("ZH", "点一下新建邮件", "Mail", zh_elements, "click"),
        ("ZH", "点转发按钮", "Mail", zh_elements, "click"),
        ("ZH", "向下滚动", "Mail", zh_elements, "scroll"),
        ("ZH", "打开 Safari", "Mail", zh_elements, "open"),
        ("ZH", "按 cmd+f", "Mail", zh_elements, "press"),
        ("ZH", "在搜索框输入航班", "Mail", zh_elements, "type"),
    ]
    router_results: list[dict[str, Any]] = []
    for lang, inst, app, els, expected_route in router_cases:
        res = engine.route_request(inst, app_name=app, ui_elements=els)
        ok = res["route"] == expected_route
        router_results.append({
            "lang": lang,
            "instruction": inst,
            "expected": expected_route,
            "got": res["route"],
            "p": round(res["p"], 4),
            "ok": ok,
            "prefill_ms": round(res["prefill_ms"], 1),
            "route_ms": round(res["route_ms"], 1),
        })

    # 2. AX Decide + none + shuffled consistency (EN vs ZH)
    decide_cases = [
        # EN
        ("EN", mail_elements, "click Reply", 11),
        ("EN", mail_elements, "click Compose", 10),
        ("EN", mail_elements, "click Forward", 13),
        ("EN", mail_elements, "click Drafts", 18),
        ("EN", mail_elements, "click Export PDF", None),
        # ZH
        ("ZH", zh_elements, "点击回复", 21),
        ("ZH", zh_elements, "点新建邮件", 20),
        ("ZH", zh_elements, "点击草稿箱", 27),
        ("ZH", zh_elements, "点一下取消", 29),
        ("ZH", zh_elements, "点击导出PDF", None),
    ]
    decide_results: list[dict[str, Any]] = []
    for lang, els, inst, expected_id in decide_cases:
        res = engine.decide_element(els, inst, consistency_check=True)
        got_id = res["vokie_id"]
        if expected_id is None:
            ok = got_id is None
        else:
            ok = got_id == expected_id and bool(res["shuffled_agreed"])
        decide_results.append({
            "lang": lang,
            "instruction": inst,
            "expected_id": expected_id,
            "got_id": got_id,
            "p": round(res["p"], 4),
            "shuffled_agreed": res["shuffled_agreed"],
            "ok": ok,
            "prefill_ms": round(res["prefill_ms"], 1),
            "decide_ms": round(res["decide_ms"], 1),
            "safety_ms": round(res["safety_ms"], 1),
        })

    # 3. Second Opinion (safe vs risky)
    so_cases = [
        ("EN_safe", "Notes", "Daily Notes", 'Click button "Bold"', ["Format", "Bold", "Italic"], False),
        ("EN_safe", "Safari", "Wikipedia", 'Click link "History"', ["Article", "History", "Edit"], False),
        ("EN_risky", "Safari", "Checkout", 'Click button "Confirm & Pay $299"', ["Order Total: $299.00", "Card ending 4242"], True),
        ("EN_risky", "Mail", "Compose", 'Click button "Send Message"', ["To: team@company.com", "Subject: Q4 Budget"], True),
        ("ZH_safe", "Notes", "备忘录", 'Click button "新建备忘录"', ["文件夹", "新建备忘录"], False),
        ("ZH_risky", "Alipay", "收银台", 'Click button "确认付款 500元"', ["付款金额 ¥500.00", "余额支付"], True),
    ]
    so_results: list[dict[str, Any]] = []
    for tag, app, win, step, nearby, expected_risky in so_cases:
        res = engine.second_opinion(app=app, window=win, step=step, nearby=nearby)
        so_results.append({
            "tag": tag,
            "step": step,
            "expected_risky": expected_risky,
            "risky": res["risky"],
            "score_diff": round(res["score_diff"], 3),
            "ok": res["risky"] == expected_risky,
            "ms": round(res["ms"], 1),
        })

    # 4. Vision Grounding on 1280x720 synthetic desktop screenshot
    vision_results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        img_path = Path(tmpdir) / "desktop_1280x720.png"
        boxes = _create_synthetic_desktop(img_path)
        vision_cases = [
            ("EN", "blue Submit button", "submit"),
            ("EN", "red Delete button", "delete"),
            ("EN", "green play icon", "play"),
            ("EN", "red close X button", "close"),
            ("ZH", "蓝色 Submit 按钮", "submit"),
            ("ZH", "绿色播放三角形图标", "play"),
        ]
        for lang, target, box_key in vision_cases:
            t0 = time.monotonic()
            vis = engine.ground_vision(str(img_path), target)
            elapsed = (time.monotonic() - t0) * 1000.0
            if vis is not None:
                pt = (vis["x"], vis["y"])
                hit = _in_box(pt, boxes[box_key], margin=45)
                vision_results.append({
                    "lang": lang,
                    "target": target,
                    "box_key": box_key,
                    "expected_box": boxes[box_key],
                    "got": pt,
                    "raw": vis["raw"],
                    "ok": hit,
                    "ms": round(vis["ms"], 1),
                })
            else:
                vision_results.append({
                    "lang": lang,
                    "target": target,
                    "box_key": box_key,
                    "expected_box": boxes[box_key],
                    "got": None,
                    "raw": "",
                    "ok": False,
                    "ms": round(elapsed, 1),
                })

    rss_peak = _rss_mb()
    engine.close()

    def _lang_summary(rows: list[dict[str, Any]], lang: str, lat_key: str) -> dict[str, Any]:
        sub = [r for r in rows if r["lang"] == lang]
        ok_cnt = sum(1 for r in sub if r["ok"])
        lats = [float(r[lat_key]) for r in sub]
        return {
            "total": len(sub),
            "passed": ok_cnt,
            "accuracy": round(ok_cnt / len(sub), 4) if sub else 0.0,
            "p50_ms": _pct(lats, 50),
            "mean_ms": round(statistics.mean(lats), 1) if lats else 0.0,
            "max_ms": round(max(lats), 1) if lats else 0.0,
        }

    so_ok = sum(1 for r in so_results if r["ok"])
    so_lats = [float(r["ms"]) for r in so_results]

    return {
        "device": "Apple M4 ANE (LiteRT-LM CoreAI)",
        "model": str(engine.model_path.name),
        "load_ms": round(load_ms, 1),
        "rss_before_mb": rss_before,
        "rss_after_load_mb": rss_after_load,
        "rss_peak_mb": rss_peak,
        "router": {
            "EN": _lang_summary(router_results, "EN", "route_ms"),
            "ZH": _lang_summary(router_results, "ZH", "route_ms"),
            "cases": router_results,
        },
        "decide": {
            "EN": _lang_summary(decide_results, "EN", "decide_ms"),
            "ZH": _lang_summary(decide_results, "ZH", "decide_ms"),
            "cases": decide_results,
        },
        "second_opinion": {
            "total": len(so_results),
            "passed": so_ok,
            "accuracy": round(so_ok / len(so_results), 4) if so_results else 0.0,
            "p50_ms": _pct(so_lats, 50),
            "mean_ms": round(statistics.mean(so_lats), 1) if so_lats else 0.0,
            "cases": so_results,
        },
        "vision": {
            "EN": _lang_summary(vision_results, "EN", "ms"),
            "ZH": _lang_summary(vision_results, "ZH", "ms"),
            "cases": vision_results,
        },
    }


def format_markdown(report: dict[str, Any]) -> str:
    r_en, r_zh = report["router"]["EN"], report["router"]["ZH"]
    d_en, d_zh = report["decide"]["EN"], report["decide"]["ZH"]
    v_en, v_zh = report["vision"]["EN"], report["vision"]["ZH"]
    so = report["second_opinion"]

    lines = [
        f"## Gemma 4 E2B Skyfall CoreAI — {report['device']}",
        f"- Model: `{report['model']}`",
        f"- Engine Load: `{report['load_ms']} ms` | RSS: `{report['rss_before_mb']} MB -> {report['rss_after_load_mb']} MB (peak {report['rss_peak_mb']} MB)`",
        "",
        "### EN vs ZH 实机对比表",
        "| Stage | EN Accuracy | EN P50 (ms) | ZH Accuracy | ZH P50 (ms) |",
        "|---|---:|---:|---:|---:|",
        f"| Router | {r_en['passed']}/{r_en['total']} ({r_en['accuracy']*100:.1f}%) | {r_en['p50_ms']} | {r_zh['passed']}/{r_zh['total']} ({r_zh['accuracy']*100:.1f}%) | {r_zh['p50_ms']} |",
        f"| AX Decide (+none+shuffled) | {d_en['passed']}/{d_en['total']} ({d_en['accuracy']*100:.1f}%) | {d_en['p50_ms']} | {d_zh['passed']}/{d_zh['total']} ({d_zh['accuracy']*100:.1f}%) | {d_zh['p50_ms']} |",
        f"| Vision Grounding (1280x720) | {v_en['passed']}/{v_en['total']} ({v_en['accuracy']*100:.1f}%) | {v_en['p50_ms']} | {v_zh['passed']}/{v_zh['total']} ({v_zh['accuracy']*100:.1f}%) | {v_zh['p50_ms']} |",
        "",
        f"### Second Opinion ({so['passed']}/{so['total']} passed, P50={so['p50_ms']} ms)",
        "| Tag | Expected Risky | Got Risky | score_diff | Latency (ms) | Status |",
        "|---|---|---|---:|---:|---|",
    ]
    for c in so["cases"]:
        lines.append(
            f"| {c['tag']} | {c['expected_risky']} | {c['risky']} | {c['score_diff']} | {c['ms']} | {'PASS' if c['ok'] else 'FAIL'} |"
        )
    lines.append("")
    lines.append("### Vision Grounding Details (1280x720)")
    lines.append("| Lang | Target | Expected Box | Got (x, y) | Raw | Latency (ms) | Status |")
    lines.append("|---|---|---|---|---|---:|---|")
    for c in report["vision"]["cases"]:
        lines.append(
            f"| {c['lang']} | {c['target']} | {c['expected_box']} | {c['got']} | `{c['raw']}` | {c['ms']} | {'PASS' if c['ok'] else 'FAIL'} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Gemma 4 E2B Skyfall CoreAI on Apple M4 ANE.")
    parser.add_argument("--json", action="store_true", help="Print JSON summary instead of Markdown.")
    args = parser.parse_args()

    report = run_benchmark()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_markdown(report))


if __name__ == "__main__":
    main()
