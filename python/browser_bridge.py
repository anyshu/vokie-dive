import asyncio
import json
import os
import re
import subprocess
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

SUPPORTED_CHROMIUM_BROWSERS: dict[str, str] = {
    "google chrome": "Google Chrome",
    "arc": "Arc",
    "microsoft edge": "Microsoft Edge",
    "brave browser": "Brave Browser",
    "chromium": "Chromium",
}

SUPPORTED_SAFARI_BROWSERS: dict[str, str] = {
    "safari": "Safari",
}

SITE_SEARCH_BY_DOMAIN: tuple[tuple[tuple[str, ...], tuple[str, str, str]], ...] = (
    (
        ("youtube.com", "youtu.be"),
        ("youtube", "YouTube", "https://www.youtube.com/results?search_query={q}"),
    ),
    (
        ("bilibili.com",),
        ("bilibili", "B 站", "https://search.bilibili.com/all?keyword={q}"),
    ),
    (
        ("github.com",),
        ("github", "GitHub", "https://github.com/search?q={q}"),
    ),
    (
        ("zhihu.com",),
        ("zhihu", "知乎", "https://www.zhihu.com/search?type=content&q={q}"),
    ),
    (
        ("taobao.com", "tmall.com"),
        ("taobao", "淘宝", "https://s.taobao.com/search?q={q}"),
    ),
    (
        ("jd.com",),
        ("jd", "京东", "https://search.jd.com/Search?keyword={q}"),
    ),
    (
        ("xiaohongshu.com",),
        ("xiaohongshu", "小红书", "https://www.xiaohongshu.com/search_result?keyword={q}"),
    ),
    (
        ("douyin.com",),
        ("douyin", "抖音", "https://www.douyin.com/search/{q}"),
    ),
)

SITE_SEARCH_BY_TEXT: tuple[tuple[tuple[str, ...], tuple[str, str, str]], ...] = (
    (
        ("bilibili", "b站", "b 站", "哔哩"),
        ("bilibili", "B 站", "https://search.bilibili.com/all?keyword={q}"),
    ),
    (
        ("youtube", "油管"),
        ("youtube", "YouTube", "https://www.youtube.com/results?search_query={q}"),
    ),
    (
        ("github",),
        ("github", "GitHub", "https://github.com/search?q={q}"),
    ),
    (
        ("zhihu", "知乎"),
        ("zhihu", "知乎", "https://www.zhihu.com/search?type=content&q={q}"),
    ),
    (
        ("taobao", "淘宝", "tmall", "天猫"),
        ("taobao", "淘宝", "https://s.taobao.com/search?q={q}"),
    ),
    (
        ("jd.com", "京东", "jd"),
        ("jd", "京东", "https://search.jd.com/Search?keyword={q}"),
    ),
    (
        ("xiaohongshu", "小红书"),
        ("xiaohongshu", "小红书", "https://www.xiaohongshu.com/search_result?keyword={q}"),
    ),
    (
        ("douyin", "抖音"),
        ("douyin", "抖音", "https://www.douyin.com/search/{q}"),
    ),
)

_JS_DISABLED_TTL_SEC = 60.0
_js_disabled_until: dict[str, float] = {}

_COMPOUND_MEDIA_MARKERS = (
    "然后", "接着", "并且", "打开", "搜索", "搜一下",
    "暂停", "继续播放", "播放第一", ",", "，", "；", ";",
)

_ZH_DIGITS: dict[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_PAUSE_PHRASES = frozenset({"暂停", "暂停播放", "暂停视频", "停一下"})
_PLAY_PHRASES = frozenset({"继续播放", "恢复播放", "继续播", "开始播放"})
_TOGGLE_PHRASES = frozenset({"播放暂停"})


def _is_bridge_enabled() -> bool:
    return os.environ.get("SKYDIVE_BROWSER_BRIDGE", "1").strip() != "0"


def reset_js_disabled_cache() -> None:
    """Clear the per-app Apple-Events JS disabled TTL cache (intended for tests)."""
    _js_disabled_until.clear()


def canonical_browser_app(app_name: str) -> str | None:
    """Return canonical macOS browser application name if supported, else None."""
    key = str(app_name or "").strip().lower()
    if not key:
        return None
    if key in SUPPORTED_CHROMIUM_BROWSERS:
        return SUPPORTED_CHROMIUM_BROWSERS[key]
    return SUPPORTED_SAFARI_BROWSERS.get(key)


def is_supported_browser(app_name: str) -> bool:
    """Return True if app_name is a supported Chromium or Safari browser."""
    return canonical_browser_app(app_name) is not None


def _is_safari(canonical_app: str) -> bool:
    return canonical_app == "Safari"


def _is_js_disabled_error(stderr: str) -> bool:
    low = stderr.lower()
    if "(12)" in stderr or "javascript" in low or "apple events" in low or "apple 事件" in low:
        return True
    return bool(re.search(r"(?:error|错误|\bcode\b)\s*[:=]?\s*12\b", low))


def get_active_browser_url(app_name: str, timeout: float = 0.35) -> str:
    """Fetch the active tab URL from a supported macOS browser via AppleScript."""
    if not _is_bridge_enabled():
        return ""
    canonical = canonical_browser_app(app_name)
    if canonical is None:
        return ""
    if _is_safari(canonical):
        script = 'tell application "Safari" to get URL of current tab of front window'
    else:
        script = f'tell application "{canonical}" to get URL of active tab of front window'
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode != 0:
            return ""
        return (res.stdout or "").strip()
    except Exception:
        return ""


def set_active_browser_url(app_name: str, url: str, timeout: float = 0.6) -> dict[str, Any]:
    """Navigate the active browser tab to url in-place via osascript argv."""
    if not _is_bridge_enabled():
        return {"ok": False, "error": "bridge_disabled"}
    canonical = canonical_browser_app(app_name)
    if canonical is None:
        return {"ok": False, "error": f"unsupported_browser: {app_name}"}
    if _is_safari(canonical):
        script = (
            "on run argv\n"
            ' tell application "Safari" to set URL of current tab of front window to (item 1 of argv)\n'
            " end run"
        )
    else:
        script = (
            "on run argv\n"
            f' tell application "{canonical}" to set URL of active tab of front window to (item 1 of argv)\n'
            " end run"
        )
    try:
        res = subprocess.run(
            ["osascript", "-e", script, url],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return {"ok": True, "url": url, "method": "browser_url"}
        err = (res.stderr or "").strip() or f"osascript exited {res.returncode}"
        return {"ok": False, "error": err}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def execute_browser_js(app_name: str, js: str, timeout: float = 0.6) -> dict[str, Any]:
    """Execute JavaScript in the active browser tab via Apple Events with 60s disabled caching."""
    if not _is_bridge_enabled():
        return {"ok": False, "js_disabled": True, "error": "bridge_disabled"}
    canonical = canonical_browser_app(app_name)
    if canonical is None:
        return {"ok": False, "error": f"unsupported_browser: {app_name}"}

    cache_key = canonical.lower()
    if time.monotonic() < _js_disabled_until.get(cache_key, 0.0):
        return {"ok": False, "js_disabled": True, "error": "js_disabled_cached"}

    if _is_safari(canonical):
        script = (
            "on run argv\n"
            ' tell application "Safari" to do JavaScript (item 1 of argv) in current tab of front window\n'
            " end run"
        )
    else:
        script = (
            "on run argv\n"
            f' tell application "{canonical}" to execute active tab of front window javascript (item 1 of argv)\n'
            " end run"
        )
    try:
        res = subprocess.run(
            ["osascript", "-e", script, js],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return {"ok": True, "result": (res.stdout or "").strip()}
        stderr = (res.stderr or "").strip()
        if _is_js_disabled_error(stderr):
            _js_disabled_until[cache_key] = time.monotonic() + _JS_DISABLED_TTL_SEC
            return {"ok": False, "js_disabled": True, "error": stderr}
        return {"ok": False, "error": stderr or f"osascript exited {res.returncode}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


_DOM_SNAPSHOT_JS = (
    "(() => { try {"
    " const vs = Array.from(document.querySelectorAll('video')).slice(0, 2).map(v => ({"
    " paused: Boolean(v.paused),"
    " currentTime: Number.isFinite(v.currentTime) ? Math.round(v.currentTime) : 0,"
    " duration: Number.isFinite(v.duration) ? Math.round(v.duration) : 0"
    " }));"
    " return JSON.stringify({"
    " url: String(location.href || ''),"
    " title: String(document.title || '').slice(0, 120),"
    " videos: vs"
    " });"
    " } catch (e) { return ''; } })()"
)


def get_browser_dom_snapshot(app_name: str) -> dict[str, Any] | None:
    """Return a compact DOM snapshot {url, title, videos} from the active browser tab, or None."""
    if not _is_bridge_enabled():
        return None
    canonical = canonical_browser_app(app_name)
    if canonical is None:
        return None
    if time.monotonic() < _js_disabled_until.get(canonical.lower(), 0.0):
        return None
    res = execute_browser_js(canonical, _DOM_SNAPSHOT_JS)
    if not res.get("ok"):
        return None
    raw = str(res.get("result") or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def format_dom_snapshot_line(dom_snap: dict[str, Any] | None) -> str:
    """Format a compact one-line video DOM summary for VLM prompts, or empty string."""
    if not isinstance(dom_snap, dict):
        return ""
    videos = dom_snap.get("videos")
    if not isinstance(videos, list) or not videos:
        return ""
    parts: list[str] = []
    for idx, v in enumerate(videos[:2]):
        if not isinstance(v, dict):
            continue
        paused_str = "true" if v.get("paused") else "false"
        cur_t = int(v.get("currentTime", 0) or 0)
        dur_t = int(v.get("duration", 0) or 0)
        parts.append(f"video[{idx}]: paused={paused_str} time={cur_t}s/{dur_t}s")
    return ", ".join(parts)


def _extract_host(url: str) -> str:
    if not url:
        return ""
    try:
        netloc = urlparse(url.strip()).netloc.lower()
    except Exception:
        return ""
    return netloc.split("@")[-1].split(":")[0]


def _host_matches(host: str, domain: str) -> bool:
    return bool(host) and (host == domain or host.endswith("." + domain))


def detect_site_from_url(url: str) -> tuple[str, str, str] | None:
    """Map an active browser URL to (site_key, site_name, search_url_template) if supported."""
    host = _extract_host(url)
    if not host:
        return None
    for domains, entry in SITE_SEARCH_BY_DOMAIN:
        if any(_host_matches(host, d) for d in domains):
            return entry
    return None


def detect_site_from_text(text: str) -> tuple[str, str, str] | None:
    """Map window title or recent context text to (site_key, site_name, search_url_template)."""
    low = str(text or "").lower()
    if not low.strip():
        return None
    for markers, entry in SITE_SEARCH_BY_TEXT:
        for mk in markers:
            if mk == "jd":
                if re.search(r"\bjd\b", low):
                    return entry
            elif mk in low:
                return entry
    return None


def is_youtube_watch_url(url: str) -> bool:
    """Return True when url points to an actual YouTube video watch page."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    host = _extract_host(url)
    if _host_matches(host, "youtube.com"):
        if parsed.path.rstrip("/") != "/watch":
            return False
        qs = parse_qs(parsed.query)
        return bool(qs.get("v", [""])[0].strip())
    if _host_matches(host, "youtu.be"):
        return bool(parsed.path.strip("/"))
    return False


def build_seek_url(active_url: str, target_seconds: int) -> str | None:
    """Build a URL-native seek target for YouTube or Bilibili watch pages, else None."""
    if not active_url:
        return None
    sec = max(0, int(target_seconds))
    try:
        parsed = urlparse(active_url.strip())
    except Exception:
        return None
    host = _extract_host(active_url)
    if is_youtube_watch_url(active_url):
        pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "t"]
        pairs.append(("t", f"{sec}s"))
        return urlunparse(parsed._replace(query=urlencode(pairs)))
    if _host_matches(host, "bilibili.com") and parsed.path.startswith("/video/") and len(parsed.path.strip("/")) > len("video"):
        pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "t"]
        pairs.append(("t", str(sec)))
        return urlunparse(parsed._replace(query=urlencode(pairs)))
    return None


def _parse_zh_or_int(token: str) -> int | None:
    s = str(token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if "十" not in s:
        if len(s) == 1 and s in _ZH_DIGITS:
            return _ZH_DIGITS[s]
        if all(ch in _ZH_DIGITS for ch in s):
            total = 0
            for ch in s:
                total = total * 10 + _ZH_DIGITS[ch]
            return total
        return None
    parts = s.split("十")
    if len(parts) != 2:
        return None
    tens_str, ones_str = parts
    if tens_str == "":
        tens = 1
    elif tens_str in _ZH_DIGITS:
        tens = _ZH_DIGITS[tens_str]
    else:
        return None
    if ones_str == "":
        ones = 0
    elif ones_str in _ZH_DIGITS:
        ones = _ZH_DIGITS[ones_str]
    else:
        return None
    val = tens * 10 + ones
    return val if 0 <= val <= 99 else None


def _has_compound_media_marker(instruction: str) -> bool:
    return any(mk in instruction for mk in _COMPOUND_MEDIA_MARKERS)


_REL_SEEK_RE = re.compile(
    r"^(?:请|帮我)?(?:把视频|把进度条)?(快进|前进|往后跳|向后跳|快退|后退|倒退|往前跳|向前跳)\s*"
    r"([零一二两三四五六七八九十\d]+)\s*(小时|时|分钟|分|秒钟|秒)(?:\s*([零一二两三四五六七八九十\d]+)\s*秒钟?)?$"
)

_ABS_COLON_SEEK_RE = re.compile(
    r"^(?:请|帮我)?(?:把)?(?:视频|进度条)?\s*"
    r"(?:跳转(?:至|到)?|跳(?:至|到)|定位到|拖到|拉到|快进到|快退到|放到|播到)\s*(?:第\s*)?"
    r"(\d{1,2})[:：](\d{1,2})(?:[:：](\d{1,2}))?$"
)

_ABS_UNIT_SEEK_RE = re.compile(
    r"^(?:请|帮我)?(?:把)?(?:视频|进度条)?\s*"
    r"(?:跳转(?:至|到)?|跳(?:至|到)|定位到|拖到|拉到|快进到|快退到|放到|播到)\s*(?:第\s*)?"
    r"(?:([零一二两三四五六七八九十\d]+)\s*(?:小时|时))?\s*"
    r"(?:([零一二两三四五六七八九十\d]+)\s*(?:分钟|分))?\s*"
    r"(?:([零一二两三四五六七八九十\d]+)\s*(?:秒钟|秒))?$"
)


def parse_video_seek_intent(instruction: str) -> dict[str, Any] | None:
    """Parse single-intent absolute or relative video seek commands."""
    raw = str(instruction or "").strip()
    if not raw or _has_compound_media_marker(raw):
        return None
    cleaned = raw.rstrip("。？！?!. \t")
    cleaned = re.sub(r"^(?:请|帮我)+\s*", "", cleaned).strip()
    if not cleaned:
        return None

    m_rel = _REL_SEEK_RE.match(cleaned)
    if m_rel:
        verb, num_tok, unit, extra_sec_tok = m_rel.groups()
        val = _parse_zh_or_int(num_tok)
        if val is None:
            return None
        mult = 3600 if unit in ("小时", "时") else (60 if unit in ("分钟", "分") else 1)
        sec = val * mult
        if extra_sec_tok:
            extra_s = _parse_zh_or_int(extra_sec_tok)
            if extra_s is None:
                return None
            sec += extra_s
        sign = -1 if verb in ("快退", "后退", "倒退", "往前跳", "向前跳") else 1
        return {"mode": "rel", "delta": sign * sec}

    m_colon = _ABS_COLON_SEEK_RE.match(cleaned)
    if m_colon:
        g1, g2, g3 = m_colon.groups()
        if g3 is not None:
            sec = int(g1) * 3600 + int(g2) * 60 + int(g3)
        else:
            sec = int(g1) * 60 + int(g2)
        return {"mode": "abs", "seconds": sec}

    m_unit = _ABS_UNIT_SEEK_RE.match(cleaned)
    if m_unit:
        h_tok, m_tok, s_tok = m_unit.groups()
        if not any((h_tok, m_tok, s_tok)):
            return None
        total = 0
        if h_tok:
            hv = _parse_zh_or_int(h_tok)
            if hv is None:
                return None
            total += hv * 3600
        if m_tok:
            mv = _parse_zh_or_int(m_tok)
            if mv is None:
                return None
            total += mv * 60
        if s_tok:
            sv = _parse_zh_or_int(s_tok)
            if sv is None:
                return None
            total += sv
        return {"mode": "abs", "seconds": total}

    return None


_COMPOUND_PLAYBACK_MARKERS = (
    "然后", "接着", "并且", "打开", "搜索", "搜一下",
    "播放第一", ",", "，", "；", ";", "再", "跳", "快进", "快退",
)

def parse_playback_intent(instruction: str) -> str | None:
    """Parse single-intent pause/play/toggle commands."""
    raw = str(instruction or "").strip()
    if not raw or any(mk in raw for mk in _COMPOUND_PLAYBACK_MARKERS):
        return None
    cleaned = raw.rstrip("。？！?!. \t").strip()
    cleaned = re.sub(r"^(?:请|帮我)+\s*", "", cleaned).strip()
    if not cleaned:
        return None
    if cleaned in _PAUSE_PHRASES:
        return "pause"
    if cleaned in _PLAY_PHRASES:
        return "play"
    if cleaned in _TOGGLE_PHRASES:
        return "toggle"
    return None


_COMPOUND_FIRST_VIDEO_MARKERS = (
    "然后", "接着", "再", "并", ",", "，", "；", ";",
    "跳转", "跳到", "跳至", "暂停", "搜索", "打开youtube", "打开b站",
)

_PLAY_FIRST_VIDEO_RE = re.compile(
    r"^(?:请|帮我)?\s*(?:播放|打开|点开|点击|点|看)\s*(?:第[一1][条个]|首[条个])\s*视频$"
)


def parse_play_first_video_intent(instruction: str) -> bool:
    """Return True when instruction is a single-intent request to open/play the first video."""
    raw = str(instruction or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if any(mk in low for mk in _COMPOUND_FIRST_VIDEO_MARKERS):
        return False
    cleaned = raw.rstrip("。？！?!. \t").strip()
    cleaned = re.sub(r"^(?:请|帮我)+\s*", "", cleaned).strip()
    return bool(cleaned and _PLAY_FIRST_VIDEO_RE.match(cleaned))


def format_seconds_label(sec: int) -> str:
    """Format seconds as M:SS or H:MM:SS."""
    s_total = max(0, int(sec))
    if s_total >= 3600:
        h, rem = divmod(s_total, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}"
    m, s = divmod(s_total, 60)
    return f"{m}:{s:02d}"


def _select_video_js_prefix() -> str:
    return (
        "const vs = Array.from(document.querySelectorAll('video'));"
        "const v = vs.find(x => x.readyState > 0 || x.duration > 0) || vs[0];"
        "if (!v) return 'NO_VIDEO';"
    )


def _build_seek_js(seconds: int | None, delta: int | None) -> tuple[str, int | None]:
    if delta is not None:
        d_val = int(delta)
        js = (
            "(() => {"
            + _select_video_js_prefix()
            + "const dur = (Number.isFinite(v.duration) && v.duration > 0) ? v.duration : 1e9;"
            + f"const tgt = Math.max(0, Math.min(dur, (v.currentTime || 0) + ({d_val})));"
            + "v.currentTime = tgt;"
            + "return 'OK:' + Math.round(tgt);"
            + "})()"
        )
        return js, None
    sec = max(0, int(seconds or 0))
    js = (
        "(() => {"
        + _select_video_js_prefix()
        + "const dur = (Number.isFinite(v.duration) && v.duration > 0) ? v.duration : 1e9;"
        + f"const tgt = Math.max(0, Math.min(dur, {sec}));"
        + "v.currentTime = tgt;"
        + "return 'OK:' + Math.round(tgt);"
        + "})()"
    )
    return js, sec


def _map_seek_js_result(js_res: dict[str, Any], fallback_sec: int | None) -> dict[str, Any] | None:
    raw_res = str(js_res.get("result") or "").strip()
    if js_res.get("ok") and raw_res.startswith("OK:"):
        try:
            target_s = int(float(raw_res[3:].strip()))
        except ValueError:
            target_s = fallback_sec if fallback_sec is not None else 0
        return {
            "ok": True,
            "method": "browser_dom_js",
            "summary": f"已跳转至 {format_seconds_label(target_s)}",
        }
    return None


def _map_seek_url_result(seek_url: str, nav_res: dict[str, Any], seconds: int) -> dict[str, Any] | None:
    if nav_res.get("ok"):
        return {
            "ok": True,
            "method": "browser_url_seek",
            "url": seek_url,
            "needs_reload_settle": True,
            "summary": f"已跳转至 {format_seconds_label(seconds)}",
        }
    return None


def _seek_vlm_fallback() -> dict[str, Any]:
    return {
        "ok": False,
        "fallback_vlm": True,
        "note": "Browser DOM/URL seek unavailable on current page; use visual progress bar or keyboard seek instead.",
    }


def _build_playback_js(op: str) -> str:
    if op == "pause":
        body = "v.pause(); return v.paused ? 'PAUSED' : 'PLAYING';"
    elif op == "play":
        body = "try { const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {} return 'PLAYING';"
    else:
        body = (
            "if (v.paused) {"
            " try { const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}"
            " return 'PLAYING';"
            "} else { v.pause(); return 'PAUSED'; }"
        )
    return "(() => {" + _select_video_js_prefix() + body + "})()"


def _map_playback_result(op: str, active_url: str, js_res: dict[str, Any]) -> dict[str, Any]:
    raw_res = str(js_res.get("result") or "").strip()
    if js_res.get("ok") and raw_res in ("PAUSED", "PLAYING"):
        return {
            "ok": True,
            "method": "browser_dom_js",
            "state": raw_res.lower(),
            "summary": ("已暂停播放" if raw_res == "PAUSED" else "已继续播放"),
        }
    if is_youtube_watch_url(active_url):
        return {
            "ok": True,
            "method": "browser_hotkey_fallback",
            "hotkey": ["k"],
            "summary": (
                "已暂停播放"
                if op == "pause"
                else ("已继续播放" if op == "play" else "已切换播放状态")
            ),
        }
    return {
        "ok": False,
        "fallback_vlm": True,
        "hotkey": ["space"],
        "note": "DOM playback control unavailable; use hotkey space or visual player controls.",
    }


def _build_play_first_video_js() -> str:
    return (
        "(() => {"
        " const host = (location.hostname || '').toLowerCase();"
        " let el = null;"
        " if (host.includes('youtube.com')) {"
        "  const cand = Array.from(document.querySelectorAll('ytd-video-renderer a#video-title, ytd-rich-item-renderer a#video-title-link'));"
        "  el = cand.find(a => a && a.href && a.href.includes('/watch') && !a.closest('ytd-ad-slot-renderer, ytd-promoted-sparkles-web-renderer'));"
        " } else if (host.includes('bilibili.com')) {"
        "  const cand = Array.from(document.querySelectorAll(\".bili-video-card a[href*='/video/']\"));"
        "  el = cand.find(a => a && a.href && !a.closest('.bili-video-card__is-ad'));"
        " }"
        " if (!el) return 'NO_ITEM';"
        " el.click();"
        " return 'CLICKED:' + (el.href || '');"
        "})()"
    )


def _play_first_video_dom_hit(js_res: dict[str, Any]) -> dict[str, Any] | None:
    raw_res = str(js_res.get("result") or "").strip()
    if js_res.get("ok") and raw_res.startswith("CLICKED:"):
        out: dict[str, Any] = {
            "ok": True,
            "method": "browser_dom_js",
            "summary": "已通过浏览器 DOM 打开第一条视频",
        }
        clicked_url = raw_res[len("CLICKED:"):].strip()
        if clicked_url:
            out["url"] = clicked_url
        return out
    return None


def _play_first_video_ax_hit(video_url: str, nav_res: dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(nav_res, dict) and nav_res.get("ok"):
        return {
            "ok": True,
            "method": "browser_ax_dom",
            "url": video_url,
            "needs_reload_settle": True,
            "summary": "已通过浏览器 AX-DOM 打开第一条视频",
        }
    return None


def _play_first_video_vlm_fallback() -> dict[str, Any]:
    return {
        "ok": False,
        "fallback_vlm": True,
        "note": "Browser DOM/AX-DOM unavailable or no video item found; visually click the first actual video thumbnail/title (not a channel card).",
    }


def _unsupported_media_op_result(op: str) -> dict[str, Any]:
    return {
        "ok": False,
        "fallback_vlm": True,
        "note": f"Unsupported browser_media op: {op}",
    }


def execute_browser_media_action(
    app_name: str,
    active_url: str,
    op: str,
    seconds: int | None = None,
    delta: int | None = None,
    js_executor: Callable[[str, str], dict[str, Any]] | None = None,
    url_setter: Callable[[str, str], dict[str, Any]] | None = None,
    first_video_finder: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute browser-native media control via DOM JS -> URL/AX-DOM/hotkey fallback -> VLM fallback."""
    js_fn = js_executor or execute_browser_js
    url_fn = url_setter or set_active_browser_url

    if op == "seek":
        js, fallback_sec = _build_seek_js(seconds, delta)
        mapped = _map_seek_js_result(js_fn(app_name, js), fallback_sec)
        if mapped is not None:
            return mapped
        if seconds is not None:
            seek_url = build_seek_url(active_url, seconds)
            if seek_url:
                nav_mapped = _map_seek_url_result(seek_url, url_fn(app_name, seek_url), seconds)
                if nav_mapped is not None:
                    return nav_mapped
        return _seek_vlm_fallback()

    if op in ("pause", "play", "toggle"):
        return _map_playback_result(op, active_url, js_fn(app_name, _build_playback_js(op)))

    if op == "play_first_video":
        dom_hit = _play_first_video_dom_hit(js_fn(app_name, _build_play_first_video_js()))
        if dom_hit is not None:
            return dom_hit
        if first_video_finder is not None:
            ax_res = first_video_finder(app_name)
            video_url = str(ax_res.get("url") or "").strip() if isinstance(ax_res, dict) and ax_res.get("ok") else ""
            if video_url:
                ax_hit = _play_first_video_ax_hit(video_url, url_fn(app_name, video_url))
                if ax_hit is not None:
                    return ax_hit
        return _play_first_video_vlm_fallback()

    return _unsupported_media_op_result(op)


async def execute_browser_media_action_async(
    app_name: str,
    active_url: str,
    op: str,
    *,
    seconds: int | None = None,
    delta: int | None = None,
    js_executor_async: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
    url_setter_async: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
    first_video_finder_async: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Async variant of execute_browser_media_action sharing Tier 1 -> Tier 2 -> Tier 3 logic."""
    async def _default_js_async(app: str, script: str) -> dict[str, Any]:
        return await asyncio.to_thread(execute_browser_js, app, script)

    async def _default_url_async(app: str, target_url: str) -> dict[str, Any]:
        return await asyncio.to_thread(set_active_browser_url, app, target_url)

    js_fn = js_executor_async or _default_js_async
    url_fn = url_setter_async or _default_url_async

    if op == "seek":
        js, fallback_sec = _build_seek_js(seconds, delta)
        mapped = _map_seek_js_result(await js_fn(app_name, js), fallback_sec)
        if mapped is not None:
            return mapped
        if seconds is not None:
            seek_url = build_seek_url(active_url, seconds)
            if seek_url:
                nav_mapped = _map_seek_url_result(seek_url, await url_fn(app_name, seek_url), seconds)
                if nav_mapped is not None:
                    return nav_mapped
        return _seek_vlm_fallback()

    if op in ("pause", "play", "toggle"):
        return _map_playback_result(op, active_url, await js_fn(app_name, _build_playback_js(op)))

    if op == "play_first_video":
        dom_hit = _play_first_video_dom_hit(await js_fn(app_name, _build_play_first_video_js()))
        if dom_hit is not None:
            return dom_hit
        if first_video_finder_async is not None:
            ax_res = await first_video_finder_async(app_name)
            video_url = str(ax_res.get("url") or "").strip() if isinstance(ax_res, dict) and ax_res.get("ok") else ""
            if video_url:
                ax_hit = _play_first_video_ax_hit(video_url, await url_fn(app_name, video_url))
                if ax_hit is not None:
                    return ax_hit
        return _play_first_video_vlm_fallback()

    return _unsupported_media_op_result(op)
