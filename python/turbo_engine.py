from difflib import SequenceMatcher
import html
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from browser_bridge import detect_site_from_text, detect_site_from_url

ROOT_DIR = Path(__file__).resolve().parent.parent

_LEADING_SPOKEN_FILLER_RE = re.compile(
    r"^(?:(?:嗯+|啊+|呃+|哦+|额+|诶+|哎+|那个啥|那个|就是说|就是|好[的吧呀]?|行[吧的]?)[，,、。\s]+)+"
)
_LOCAL_APP_INTENT_RE = re.compile(r"\bapp\b", re.IGNORECASE)


def strip_leading_spoken_filler(text: str) -> str:
    """Strip leading spoken filler prefixes (e.g. '嗯 ，') when followed by real command text."""
    stripped = text.strip()
    if not stripped:
        return ""
    m = _LEADING_SPOKEN_FILLER_RE.match(stripped)
    if m:
        rest = stripped[m.end():].strip()
        if len(rest) >= 2:
            return rest
    return stripped


def has_explicit_local_app_intent(text: str) -> bool:
    """Return True when the utterance explicitly asks for a local/desktop app rather than a web page."""
    return any(k in text for k in ("本机", "本地", "客户端", "桌面版")) or bool(_LOCAL_APP_INTENT_RE.search(text))

_SYS_COMPOUND_OR_GUIDE_MARKERS = (
    "并", "然后", "再", "接着", "之后", "并且",
    ",", "，", "、", ";", "；",
    "如果", "怎样", "怎么", "如何", "为什么", "为何",
    "在哪", "哪里", "哪个", "指给我看", "教我", "别点", "不要点",
    "吗", "？", "?",
)

_SYS_SHORTCUT_RULES: list[tuple[frozenset[str], dict[str, Any], str]] = [
    (
        frozenset({"刷新页面", "刷新网页", "刷新", "刷新一下", "刷新当前页", "刷新当前页面", "重新加载"}),
        {"action": "hotkey", "keys": ["cmd", "r"]},
        "已刷新页面",
    ),
    (
        frozenset({"返回上一页", "网页后退", "后退", "上一页", "返回上页", "退回上一页"}),
        {"action": "hotkey", "keys": ["cmd", "["]},
        "已返回上一页",
    ),
    (
        frozenset({"前进", "下一页", "网页前进", "前进一页"}),
        {"action": "hotkey", "keys": ["cmd", "]"]},
        "已前进到下一页",
    ),
    (
        frozenset({"新建标签页", "新开标签页", "新建tab", "新开tab", "打开新标签页"}),
        {"action": "hotkey", "keys": ["cmd", "t"]},
        "已新建标签页",
    ),
    (
        frozenset({"关闭标签页", "关闭当前页", "关掉标签页", "关掉当前页", "关闭当前标签页"}),
        {"action": "hotkey", "keys": ["cmd", "w"]},
        "已关闭标签页",
    ),
    (
        frozenset({"保存", "保存文件", "保存一下", "保存当前文件"}),
        {"action": "hotkey", "keys": ["cmd", "s"]},
        "已保存",
    ),
    (
        frozenset({"撤销", "撤回", "撤销一下", "撤回一下"}),
        {"action": "hotkey", "keys": ["cmd", "z"]},
        "已撤销",
    ),
    (
        frozenset({"全屏", "切换全屏", "进入全屏", "退出全屏"}),
        {"action": "hotkey", "keys": ["ctrl", "cmd", "f"]},
        "已切换全屏",
    ),
    (
        frozenset({"最小化", "最小化窗口", "窗口最小化"}),
        {"action": "hotkey", "keys": ["cmd", "m"]},
        "已最小化窗口",
    ),
    (
        frozenset({"往下滚", "向下滚动", "往下翻", "向下滚", "往下滚动", "向下翻", "往下滑", "向下滑"}),
        {"action": "scroll", "dy": -480},
        "已向下滚动",
    ),
    (
        frozenset({"往上滚", "向上滚动", "往上翻", "向上滚", "往上滚动", "向上翻", "往上滑", "向上滑"}),
        {"action": "scroll", "dy": 480},
        "已向上滚动",
    ),
    (
        frozenset({"回到顶部", "滚到顶部", "返回顶部", "滑到顶部"}),
        {"action": "hotkey", "keys": ["cmd", "up"]},
        "已回到顶部",
    ),
    (
        frozenset({"滚到底部", "到底部", "滑到底部", "拉到底部"}),
        {"action": "hotkey", "keys": ["cmd", "down"]},
        "已滚到底部",
    ),
    (
        frozenset({"暂停播放", "继续播放", "暂停", "恢复播放", "播放暂停"}),
        {"action": "hotkey", "keys": ["space"]},
        "已切换播放状态",
    ),
    (
        frozenset({"大声点", "声音大一点", "调大音量", "音量加", "音量调大", "声音大点", "大声一点", "音量大一点", "增大音量"}),
        {"action": "system_volume", "delta": 15},
        "已调大系统音量",
    ),
    (
        frozenset({"小声点", "声音小一点", "调小音量", "音量减", "音量调小", "声音小点", "小声一点", "音量小一点", "减小音量", "降低音量"}),
        {"action": "system_volume", "delta": -15},
        "已调小系统音量",
    ),
    (
        frozenset({"系统静音", "静音电脑", "电脑静音"}),
        {"action": "system_volume", "mute": True},
        "已将系统静音",
    ),
    (
        frozenset({"取消静音系统", "取消系统静音", "解除系统静音", "电脑取消静音"}),
        {"action": "system_volume", "mute": False},
        "已取消系统静音",
    ),
    (
        frozenset({"窗口放左边", "左半屏", "分屏到左边", "靠左分屏"}),
        {"action": "window_tile", "layout": "left_half"},
        "已将窗口分屏到左半屏",
    ),
    (
        frozenset({"窗口放右边", "右半屏", "分屏到右边", "靠右分屏"}),
        {"action": "window_tile", "layout": "right_half"},
        "已将窗口分屏到右半屏",
    ),
    (
        frozenset({"最大化窗口", "窗口铺满", "铺满屏幕", "窗口最大化"}),
        {"action": "window_tile", "layout": "maximize"},
        "已最大化窗口",
    ),
    (
        frozenset({"窗口居中", "居中窗口"}),
        {"action": "window_tile", "layout": "center"},
        "已将窗口居中",
    ),
    (
        frozenset({"下一个标签页", "切到下一个标签"}),
        {"action": "hotkey", "keys": ["ctrl", "tab"]},
        "已切换到下一个标签页",
    ),
    (
        frozenset({"上一个标签页", "切到上一个标签"}),
        {"action": "hotkey", "keys": ["ctrl", "shift", "tab"]},
        "已切换到上一个标签页",
    ),
    (
        frozenset({"恢复关闭的标签页", "恢复刚关的网页"}),
        {"action": "hotkey", "keys": ["cmd", "shift", "t"]},
        "已恢复关闭的标签页",
    ),
    (
        frozenset({"翻页", "往下翻页", "向下翻页", "page down"}),
        {"action": "scroll", "dy": -960},
        "已向下翻页",
    ),
    (
        frozenset({"往上翻页", "向上翻页", "上一页翻页", "page up"}),
        {"action": "scroll", "dy": 960},
        "已向上翻页",
    ),
    (
        frozenset({"重做", "恢复撤销", "反撤销", "redo"}),
        {"action": "hotkey", "keys": ["cmd", "shift", "z"]},
        "已重做",
    ),
    (
        frozenset({"页面查找", "页内查找", "网页查找"}),
        {"action": "hotkey", "keys": ["cmd", "f"]},
        "已打开页内查找",
    ),
    (
        frozenset({"放大页面", "网页放大", "放大字号"}),
        {"action": "hotkey", "keys": ["cmd", "="]},
        "已放大页面",
    ),
    (
        frozenset({"缩小页面", "网页缩小", "缩小字号"}),
        {"action": "hotkey", "keys": ["cmd", "-"]},
        "已缩小页面",
    ),
]

REPEAT_SCROLL_WINDOW_SEC = 15.0
REPEAT_SCROLL_PHRASES = frozenset({
    "再滑一点", "再滚一点", "再往下一点", "再往上一点", "继续滑", "继续滚", "再来一次",
})
_REPEAT_SCROLL_DOWN_PHRASES = frozenset({"再往下一点"})
_REPEAT_SCROLL_UP_PHRASES = frozenset({"再往上一点"})

_SYS_SHORTCUT_LOOKUP: dict[str, tuple[dict[str, Any], str]] = {
    phrase.lower(): (act, summary)
    for phrases, act, summary in _SYS_SHORTCUT_RULES
    for phrase in phrases
}


def fast_system_shortcut_action(
    instruction: str,
    frontmost_app: str = "",
    recent_scroll: dict[str, Any] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]] | None:
    """Match unambiguous single-intent desktop/browser/media/volume commands in <1ms."""
    _ = frontmost_app
    raw = strip_leading_spoken_filler(instruction)
    if not raw:
        return None
    cleaned = raw.rstrip("。！! ").strip()
    cleaned = re.sub(r"^(?:请|帮我|麻烦你|麻烦|给我)+\s*", "", cleaned).strip()
    if not cleaned:
        return None
    norm_key = cleaned.lower()
    is_repeat_scroll = norm_key in REPEAT_SCROLL_PHRASES
    for marker in _SYS_COMPOUND_OR_GUIDE_MARKERS:
        # Only exact repeat-scroll phrases may bypass the "再" compound-intent guard.
        if marker == "再" and is_repeat_scroll:
            continue
        if marker in raw:
            return None

    if is_repeat_scroll:
        cur_ts = time.monotonic() if now is None else float(now)
        fresh_dy: int | None = None
        if recent_scroll and recent_scroll.get("dy") is not None:
            age = cur_ts - float(recent_scroll.get("ts", 0.0))
            if 0.0 <= age <= REPEAT_SCROLL_WINDOW_SEC:
                prev_dy = int(recent_scroll.get("dy", 0))
                if prev_dy != 0:
                    fresh_dy = prev_dy

        if norm_key in _REPEAT_SCROLL_DOWN_PHRASES:
            dy = -abs(fresh_dy) if fresh_dy is not None else -480
            return [{"action": "scroll", "dy": dy}, {"action": "done", "summary": "已继续向下滚动"}]
        if norm_key in _REPEAT_SCROLL_UP_PHRASES:
            return [{"action": "scroll", "dy": 480}, {"action": "done", "summary": "已继续向上滚动"}]
        if fresh_dy is None:
            return None
        dy = -480 if fresh_dy < 0 else 480
        summary = "已继续向下滚动" if dy < 0 else "已继续向上滚动"
        return [{"action": "scroll", "dy": dy}, {"action": "done", "summary": summary}]

    hit = _SYS_SHORTCUT_LOOKUP.get(norm_key)
    if hit is None:
        return None
    action_tpl, summary = hit
    act = {k: (list(v) if isinstance(v, list) else v) for k, v in action_tpl.items()}
    return [act, {"action": "done", "summary": summary}]


_FOLLOWUP_CONTINUATION_RE = re.compile(
    r"(?:并点击|并播放|并打开|然后|接着|再点|再播放|播放最新|最新一集|第一集|第\s*\d+\s*[集话])"
)
_BILI_CONTINUATION_SPLIT_RE = re.compile(
    r"(?:并点击|并播放|并打开|然后|接着|再点|再播放|播放最新|最新一集|第一集|第\s*\d+\s*[集话]|[,，]|并(?:点|看|选|播|放))"
)
_BILI_HOME_RE = re.compile(
    r"^(?:请|帮我)?(?:打开|去|到|进入|访问)?(?:哔哩哔哩|哔哩|B站|b站)(?:网页|网站|首页|主页|官网)?[。！!\s]*$",
    re.IGNORECASE,
)
_BILI_SEARCH_RE = re.compile(
    r"^(?:请|帮我)?(?:在|去|到|打开(?:网页|浏览器)?(?:去|并)?)?(?:哔哩哔哩|哔哩|B站|b站)(?:网页|网站|上|里)?\s*(?:去|里|上)?\s*(?:搜索|搜一下|搜一搜|搜|查找|查一下|查|看|找)\s*(.+)$",
    re.IGNORECASE,
)
_EXPLICIT_WEB_SEARCH_MARKERS = ("网页", "浏览器", "百度", "必应", "bing", "google", "谷歌", "上网")
_INAPP_CONTEXT_MARKERS = (
    "网易", "netease", "music.163", "qqmusic", "qq音乐", "spotify", "apple music",
    "antigravity", "vscode", "cursor", "wechat", "微信", "finder", "访达",
    "notes", "备忘录", "slack", "discord", "notion", "obsidian",
    "youtube", "github", "知乎", "淘宝", "京东", "小红书", "抖音",
)
_BROWSER_APP_NAMES = frozenset({
    "", "unknown", "google chrome", "safari", "arc", "firefox",
    "microsoft edge", "brave browser", "chromium",
})


SITE_HOME_URLS: dict[str, tuple[str, str]] = {
    "b站": ("https://www.bilibili.com", "哔哩哔哩"),
    "哔哩哔哩": ("https://www.bilibili.com", "哔哩哔哩"),
    "哔哩": ("https://www.bilibili.com", "哔哩哔哩"),
    "bilibili": ("https://www.bilibili.com", "哔哩哔哩"),
    "youtube": ("https://www.youtube.com", "YouTube"),
    "油管": ("https://www.youtube.com", "YouTube"),
    "知乎": ("https://www.zhihu.com", "知乎"),
    "淘宝": ("https://www.taobao.com", "淘宝"),
    "京东": ("https://www.jd.com", "京东"),
    "小红书": ("https://www.xiaohongshu.com", "小红书"),
    "抖音": ("https://www.douyin.com", "抖音"),
    "github": ("https://github.com", "GitHub"),
}

SITE_SEARCH_URLS: dict[str, tuple[str, str]] = {
    "github": ("GitHub", "https://github.com/search?q={q}"),
    "youtube": ("YouTube", "https://www.youtube.com/results?search_query={q}"),
    "油管": ("YouTube", "https://www.youtube.com/results?search_query={q}"),
    "知乎": ("知乎", "https://www.zhihu.com/search?type=content&q={q}"),
    "淘宝": ("淘宝", "https://s.taobao.com/search?q={q}"),
    "京东": ("京东", "https://search.jd.com/Search?keyword={q}"),
    "小红书": ("小红书", "https://www.xiaohongshu.com/search_result?keyword={q}"),
    "抖音": ("抖音", "https://www.douyin.com/search/{q}"),
}

_SITE_SEARCH_RE = re.compile(
    r"^(?:请|帮我)?(?:(?:打开|启动|切到|切换到)?\s*(?:google\s*chrome|chrome|safari|浏览器|网页)?\s*(?:并|然后|再)?\s*(?:新建(?:一个)?标签页|新开(?:一个)?标签页|新建tab|新开tab)?\s*)?(?:打开|访问|去|到|进入|在)?\s*(github|youtube|油管|知乎|淘宝|京东|小红书|抖音)(?:网站|网页|首页|官网|上|里)?[,，、\s]*(?:并|然后|再|去|里|上)?[,，\s]*(?:搜索|搜一下|搜一搜|搜|查找|查一下|查)\s*(.+)$",
    re.IGNORECASE,
)


def clean_search_query(raw: str) -> str:
    return raw.strip().strip(" ，,。？！?!《》\"'“”‘’「」").strip()


def site_home_url(query: str) -> tuple[str, str] | None:
    s = clean_search_query(query)
    s = re.sub(r"^(?:上|去|进|到|打开|进入)+", "", s)
    s = re.sub(r"(?:网站|网页|首页|官网)+$", "", s)
    s = s.strip().lower()
    if not s:
        return None
    return SITE_HOME_URLS.get(s)


def parse_site_search_intent(instruction: str) -> tuple[str, str, str, bool] | None:
    inst = strip_leading_spoken_filler(instruction)
    if not inst:
        return None
    m = _SITE_SEARCH_RE.match(inst)
    if not m:
        return None
    site_key = m.group(1).strip().lower()
    site_entry = SITE_SEARCH_URLS.get(site_key)
    if not site_entry:
        return None
    site_name, url_tpl = site_entry
    raw_q = m.group(2)
    guide_markers = ("在哪", "哪里", "哪个", "指给我看", "教我", "别点", "不要点", "吗", "？", "?")
    has_followup = bool(
        any(mk in inst for mk in guide_markers)
        or _FOLLOWUP_CONTINUATION_RE.search(raw_q)
        or any(mk in raw_q for mk in _SYS_COMPOUND_OR_GUIDE_MARKERS)
        or any(v in raw_q for v in ("点击", "点一下", "点开", "双击", "播放", "输入"))
    )
    q_part = _BILI_CONTINUATION_SPLIT_RE.split(raw_q, maxsplit=1)[0]
    clean_q = clean_search_query(q_part)
    if not clean_q:
        return None
    return (site_name, url_tpl.format(q=quote(clean_q)), clean_q, has_followup)


def parse_bilibili_intent(instruction: str) -> tuple[str, str, bool] | None:
    inst = strip_leading_spoken_filler(instruction)
    if not inst:
        return None
    if _BILI_HOME_RE.match(inst):
        return ("home", "", False)
    m_bili = _BILI_SEARCH_RE.match(inst)
    if not m_bili:
        return None
    raw_q = m_bili.group(1)
    has_followup = bool(
        _FOLLOWUP_CONTINUATION_RE.search(inst)
        or any(m in inst for m in _SYS_COMPOUND_OR_GUIDE_MARKERS)
        or any(v in inst for v in ("点击", "点一下", "双击", "播放", "输入"))
    )
    q_part = _BILI_CONTINUATION_SPLIT_RE.split(raw_q, maxsplit=1)[0]
    clean_q = clean_search_query(q_part)
    if not clean_q:
        return None
    return ("search", clean_q, has_followup)


_APP_MODIFIER_PREFIX_RE = re.compile(
    r"^(?:本机上的?|本机的?|本地上的?|本地的?|电脑版的?|桌面版的?|客户端的?|系统的?|自带的?)\s*",
    re.IGNORECASE,
)
_APP_MODIFIER_SUFFIX_RE = re.compile(r"\s*(?:客户端|桌面版|电脑版|应用|软件|app)$", re.IGNORECASE)


def strip_app_modifiers(text: str) -> str:
    cur = text.strip().strip("。！! ")
    while True:
        prev = cur
        cur = _APP_MODIFIER_PREFIX_RE.sub("", cur).strip("。！! ")
        cur = _APP_MODIFIER_SUFFIX_RE.sub("", cur).strip("。！! ")
        if cur == prev:
            break
    return cur


def canonical_app_key(name: str) -> str:
    cleaned = strip_app_modifiers(name).strip().lower()
    if not cleaned:
        return ""
    if "netease" in cleaned or "网易" in cleaned:
        return "neteasemusic"
    if cleaned in ("google chrome", "chrome", "谷歌浏览器", "google浏览器", "google 浏览器", "浏览器"):
        return "google chrome"
    if cleaned in ("wechat", "微信"):
        return "wechat"
    return cleaned


def find_netease_app(installed_apps: list[str]) -> str | None:
    for app_name in installed_apps:
        s = str(app_name)
        if "netease" in s.lower():
            return s
    for app_name in installed_apps:
        s = str(app_name)
        if "网易" in s:
            return s
    return None


def try_zero_observe_preflight(
    instruction: str,
    installed_apps: list[str],
    recent_memory: list[dict[str, Any]] | None = None,
    recent_scroll: dict[str, Any] | None = None,
    active_url: str = "",
) -> tuple[list[dict[str, Any]], str] | None:
    """Zero-observe preflight for screen-independent shortcuts, web/Bilibili searches, and single app launches."""
    inst = strip_leading_spoken_filler(instruction)
    if not inst:
        return None
    sys_fast = fast_system_shortcut_action(inst, recent_scroll=recent_scroll)
    if sys_fast is not None:
        return sys_fast, "sys_fast_route"

    if any(k in inst for k in ("刚才", "上面", "查到的", "复制的", "记下的")):
        return None
    is_netease_mention = ("网易" in inst) or ("netease" in inst.lower())
    if is_netease_mention:
        explicit_web = any(w in inst.lower() for w in ("网页", "网站", "浏览器", "web"))
        has_subtask = (
            any(v in inst for v in ("播放", "放一首", "听", "搜索", "搜", "查找", "查", "输入", "点击", "点一下", "双击", "并", "然后", "接着", "再", "写"))
            or bool(_FOLLOWUP_CONTINUATION_RE.search(inst))
            or any(m in inst for m in _SYS_COMPOUND_OR_GUIDE_MARKERS)
        )
        if not explicit_web and not has_subtask:
            netease_app = find_netease_app(installed_apps)
            if netease_app and re.match(
                r"^(?:请|帮我)?(?:打开|启动|切到|切换到)\s*(?:本机上的?|本机的?|本地上的?|本地的?|电脑版的?|桌面版的?|客户端的?)?\s*(?:网易云音乐|网易云|网易|netease\s*music)\s*(?:客户端|桌面版|电脑版|应用|软件|app)?[。！!\s]*$",
                inst,
                re.IGNORECASE,
            ):
                return (
                    [
                        {"action": "open_app", "name": netease_app},
                        {"action": "done", "summary": f"已打开 {netease_app}"},
                    ],
                    "zero_obs_launch",
                )
        return None
    if "播放" in inst and ("歌" in inst or "音乐" in inst):
        return None

    # Single-intent site search (GitHub, YouTube, Zhihu, Taobao, JD, Xiaohongshu, Douyin)
    site_search = parse_site_search_intent(inst)
    if site_search is not None:
        site_name, url, clean_q, has_followup = site_search
        if not has_followup:
            return (
                [
                    {"action": "open_url", "url": url},
                    {"action": "done", "summary": f"已在 {site_name} 打开搜索: {clean_q}"},
                ],
                "zero_obs_launch",
            )
        return None

    if any(m in inst for m in _SYS_COMPOUND_OR_GUIDE_MARKERS):
        return None
    if any(v in inst for v in ("输入", "写进", "写入", "发到", "粘贴", "点击", "点一下", "双击", "打字", "发送", "播放")):
        return None
    if _FOLLOWUP_CONTINUATION_RE.search(inst):
        return None

    # Single-intent Bilibili homepage or search
    bili = parse_bilibili_intent(inst)
    if bili is not None:
        kind, clean_q, has_followup = bili
        if kind == "home":
            return (
                [
                    {"action": "open_url", "url": "https://www.bilibili.com"},
                    {"action": "done", "summary": "已打开哔哩哔哩首页"},
                ],
                "zero_obs_launch",
            )
        if kind == "search" and not has_followup:
            return (
                [
                    {"action": "open_url", "url": f"https://search.bilibili.com/all?keyword={quote(clean_q)}"},
                    {"action": "done", "summary": f"已在 B 站打开搜索: {clean_q}"},
                ],
                "zero_obs_launch",
            )

    # Single-intent Web / context-aware site search
    m_web = re.match(
        r"^(?:请|帮我)?(?:打开(?:网页|浏览器)[并去]?|上网)?(?:搜索|搜一下|搜一搜|查找|查一下|查询|百度一下)\s*(.+)$",
        inst,
    )
    if m_web:
        clean_q = clean_search_query(m_web.group(1))
        if clean_q:
            site_hit = site_home_url(clean_q)
            if site_hit is not None:
                site_url, site_name = site_hit
                return (
                    [
                        {"action": "open_url", "url": site_url},
                        {"action": "done", "summary": f"已打开{site_name}"},
                    ],
                    "zero_obs_launch",
                )
            explicit_web = any(w in inst.lower() for w in _EXPLICIT_WEB_SEARCH_MARKERS)
            if not explicit_web and active_url:
                site_from_url = detect_site_from_url(active_url)
                if site_from_url is not None:
                    _, site_name, url_tpl = site_from_url
                    return (
                        [
                            {"action": "open_url", "url": url_tpl.format(q=quote(clean_q))},
                            {"action": "done", "summary": f"已在 {site_name} 打开搜索: {clean_q}"},
                        ],
                        "context_site_search",
                    )
            if not explicit_web and recent_memory:
                last = recent_memory[-1]
                ts = last.get("ts")
                is_fresh = (ts is None) or ((time.monotonic() - float(ts)) <= 180.0)
                if is_fresh:
                    ctx_blob = (
                        f"{last.get('instruction', '')} "
                        f"{last.get('summary', '')} "
                        f"{last.get('frontmost_app', '')}"
                    ).lower()
                    site_from_ctx = detect_site_from_text(ctx_blob)
                    if site_from_ctx is not None:
                        _, site_name, url_tpl = site_from_ctx
                        return (
                            [
                                {"action": "open_url", "url": url_tpl.format(q=quote(clean_q))},
                                {"action": "done", "summary": f"已在 {site_name} 打开搜索: {clean_q}"},
                            ],
                            "context_site_search",
                        )
                    last_front = str(last.get("frontmost_app", "")).strip().lower()
                    if (
                        ctx_blob.strip()
                        and "已打开网页搜索" not in ctx_blob
                        and (
                            any(m in ctx_blob for m in _INAPP_CONTEXT_MARKERS)
                            or last_front not in _BROWSER_APP_NAMES
                        )
                    ):
                        return None
            return (
                [
                    {"action": "open_url", "url": f"https://www.bing.com/search?q={quote(clean_q)}"},
                    {"action": "done", "summary": f"已打开网页搜索: {clean_q}"},
                ],
                "zero_obs_launch",
            )

    # Single-step standalone site-home or app launch (no trailing sub-task)
    if "写" in inst:
        return None
    cleaned_app_inst = inst.rstrip("。！! ")
    m_app = re.match(r"^(?:请|帮我)?(?:打开|启动|切到|切换到)\s*(.+)$", cleaned_app_inst)
    if m_app:
        raw_target = m_app.group(1).strip()
        target_raw = strip_app_modifiers(raw_target)
        if not target_raw:
            return None
        explicit_local = has_explicit_local_app_intent(inst)
        explicit_web = any(w in raw_target.lower() for w in ("网页", "网站", "首页", "官网", "web"))
        site_hit = site_home_url(target_raw) or site_home_url(raw_target)
        if not installed_apps:
            if site_hit is not None and not explicit_local:
                site_url, site_name = site_hit
                return (
                    [
                        {"action": "open_url", "url": site_url},
                        {"action": "done", "summary": f"已打开{site_name}"},
                    ],
                    "zero_obs_launch",
                )
            return None
        if explicit_web and site_hit is not None:
            site_url, site_name = site_hit
            return (
                [
                    {"action": "open_url", "url": site_url},
                    {"action": "done", "summary": f"已打开{site_name}"},
                ],
                "zero_obs_launch",
            )
        matched_app = _resolve_app_name(
            target_raw,
            [str(a) for a in installed_apps],
            allow_prefix_in_query=False,
        )
        if matched_app:
            return (
                [
                    {"action": "open_app", "name": matched_app},
                    {"action": "done", "summary": f"已打开 {matched_app}"},
                ],
                "zero_obs_launch",
            )
        if site_hit is not None and not explicit_local:
            site_url, site_name = site_hit
            return (
                [
                    {"action": "open_url", "url": site_url},
                    {"action": "done", "summary": f"已打开{site_name}"},
                ],
                "zero_obs_launch",
            )

    return None


def _normalize_app_token(name: str) -> str:
    return re.sub(r"[\s\-_\.]+", "", name.strip().lower())


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _resolve_app_name(
    raw_app: str,
    installed_apps: list[str],
    *,
    allow_prefix_in_query: bool = True,
) -> str | None:
    cleaned = strip_app_modifiers(raw_app)
    if not cleaned:
        return None
    lower = cleaned.lower()
    if "网易" in lower or "netease" in lower:
        if (netease_app := find_netease_app(installed_apps)):
            return netease_app
    installed_lower = {a.lower(): a for a in installed_apps}
    aliases = {
        "浏览器": installed_lower.get("google chrome", "Safari"),
        "谷歌浏览器": installed_lower.get("google chrome", "Google Chrome"),
        "google浏览器": installed_lower.get("google chrome", "Google Chrome"),
        "google 浏览器": installed_lower.get("google chrome", "Google Chrome"),
        "网页": installed_lower.get("google chrome", "Safari"),
        "默认浏览器": installed_lower.get("google chrome", "Safari"),
        "chrome": installed_lower.get("google chrome", "Google Chrome"),
        "safari": "Safari",
        "终端": "Terminal",
    }
    if lower in aliases:
        return aliases[lower]
    if lower in installed_lower:
        return installed_lower[lower]
    for app_name in sorted(installed_apps, key=len, reverse=True):
        if len(app_name) >= 2 and lower == app_name.lower():
            return app_name

    norm_q = _normalize_app_token(cleaned)
    if norm_q:
        for app_name in sorted(installed_apps, key=len, reverse=True):
            if _normalize_app_token(app_name) == norm_q:
                return app_name

    for app_name in sorted(installed_apps, key=len, reverse=True):
        if len(app_name) >= 3 and (
            lower in app_name.lower()
            or (allow_prefix_in_query and app_name.lower() in lower)
        ):
            return app_name

    if len(norm_q) >= 4:
        scored: list[tuple[float, int, str, str]] = []
        for app_name in installed_apps:
            norm_app = _normalize_app_token(app_name)
            if len(norm_app) < 3:
                continue
            dist = _edit_distance(norm_q, norm_app)
            ratio = SequenceMatcher(None, norm_q, norm_app).ratio()
            scored.append((ratio, dist, app_name, norm_app))
        if scored:
            scored.sort(key=lambda item: (-item[0], item[1], -len(item[2])))
            best_ratio, best_dist, best_app, best_norm = scored[0]
            second_ratio = scored[1][0] if len(scored) > 1 else 0.0
            second_dist = scored[1][1] if len(scored) > 1 else 999
            if norm_q[0] == best_norm[0] or best_dist <= 1:
                if (best_dist <= 1 and second_dist > 1) or (
                    best_ratio >= 0.86 and (best_ratio - second_ratio) >= 0.06
                ):
                    return best_app
    return None


def extract_command_template(
    instruction: str,
    installed_apps: list[str],
    frontmost_app: str = "",
) -> tuple[str, dict[str, str]] | None:
    inst = instruction.strip().rstrip("。！!，,？? ")

    # Pattern 1: Media playback / double-click play macro (must precede generic click_target for "双击播放...")
    m_media = re.match(
        r"^(?:请|帮我)?(?:点播|播放列表中的|双击播放)\s*[「“\"']?(.+?)[」”\"']?$",
        inst,
    )
    if m_media:
        media_query = m_media.group(1).strip()
        if media_query:
            return "play_media", {
                "query": media_query,
                "text": media_query,
                "count": "2" if "双击" in inst else "1",
            }

    # Pattern 2: Click target
    m_click = re.match(r"^(?:请|帮我)?(?:点击|点一下|点选|双击|按一下)\s*[「“\"']?(.+?)[」”\"']?$", inst)
    if m_click:
        target = m_click.group(1).strip()
        if target:
            return "click_target", {
                "target": target,
                "count": "2" if "双击" in inst else "1",
            }

    # Pattern 3: Open/Focus <App> and type <Text>
    m_app_type = re.match(
        r"^(?:请|帮我)?(?:打开|启动|切到|切换到|在)\s*(.+?)\s*(?:里|中)?(?:\s*(?:并|然后|并且)\s*|\s+)(输入|打字|写|发送)\s*[:：]?\s*(.+)$",
        inst,
    )
    if m_app_type:
        raw_app = m_app_type.group(1).strip()
        verb = m_app_type.group(2).strip()
        payload = m_app_type.group(3).strip()
        _intermediate_clause_markers = (
            "，", ",", "、", "；", ";", "。",
            "新建", "创建", "点击", "点一下", "找到", "找", "进入",
            "搜索", "搜", "切换", "选择", "打开", "群", "会话", "联系", "好友", "频道",
            "session", "conversation",
        )
        raw_app_low = raw_app.lower()
        if not any(m in raw_app or m in raw_app_low for m in _intermediate_clause_markers):
            matched_app = _resolve_app_name(raw_app, installed_apps)
            if matched_app is None and frontmost_app and raw_app.lower() == frontmost_app.lower():
                matched_app = frontmost_app
            if matched_app and payload:
                return f"app_type:{matched_app.lower()}", {
                    "app": matched_app,
                    "text": payload,
                    "submit": "true" if verb in ("发送", "输入", "打字") else "false",
                }

    # Pattern 4: Type directly in current frontmost app
    m_here = re.match(r"^(?:请|帮我)?(?:在这里|当前窗口)?(输入|打字|写|发送)\s*[:：]?\s*(.+)$", inst)
    if m_here and frontmost_app:
        verb = m_here.group(1).strip()
        payload = m_here.group(2).strip()
        if payload:
            return f"app_type:{frontmost_app.lower()}", {
                "app": frontmost_app,
                "text": payload,
                "submit": "true" if verb in ("发送", "输入", "打字") else "false",
            }

    return None


_INTERACTIVE_AX_ROLES = frozenset({
    "button", "link", "tab", "menu", "checkbox", "radio",
    "select", "combo", "row", "cell", "input", "search",
})
_DESCRIPTIVE_CLICK_MARKERS = ("的", "一条", "一个", "这个", "那个", "里面", "上面", "下面", "新闻", "视频", "歌曲")


def fast_ground_ui_action(
    instruction: str,
    step_idx: int,
    screen_info: dict[str, Any],
) -> list[dict[str, Any]] | None:
    ui_elements = screen_info.get("ui_elements") or []
    if not ui_elements:
        return None
    installed = [str(a) for a in screen_info.get("installed_apps", [])]
    frontmost = str(screen_info.get("frontmost_app", "")).strip()

    parsed = extract_command_template(instruction, installed, frontmost_app=frontmost)
    if not parsed:
        return None
    tpl_key, slots = parsed

    # Rule A: Direct Click by Label (strictly AX-verified interactive controls; never blind-click OCR text)
    if tpl_key == "click_target":
        target = slots["target"].lower()
        count = int(slots.get("count", "1"))
        has_descriptive_phrase = any(m in target for m in _DESCRIPTIVE_CLICK_MARKERS)
        scored: list[tuple[int, dict[str, Any]]] = []
        for el in ui_elements:
            if el.get("source") != "ax" or el.get("role") not in _INTERACTIVE_AX_ROLES:
                continue
            el_text = str(el.get("text", "")).strip()
            if not el_text:
                continue
            low = el_text.lower()
            score = 0
            if low == target:
                score = 100
            elif not has_descriptive_phrase and (
                target in low or (len(low) >= 2 and low in target and len(low) >= len(target) * 0.6)
            ):
                score = 70
            if score == 0:
                continue
            if el.get("role") in ("button", "link", "tab", "menu", "checkbox", "radio"):
                score += 20
            scored.append((score, el))

        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        top_score, best = scored[0]
        if top_score < 70:
            return None
        # Reject ambiguous ties separated spatially
        for sc, other in scored[1:]:
            if sc == top_score:
                if abs(int(other.get("x", 0)) - int(best.get("x", 0))) > 60 or abs(int(other.get("y", 0)) - int(best.get("y", 0))) > 60:
                    return None
        return [
            {"action": "click_id", "id": best["id"], "count": count},
            {"action": "done", "summary": f"已点击「{best.get('text', '')}」"},
        ]

    # Rule B: Direct Input when target app is already frontmost
    if tpl_key.startswith("app_type:") and frontmost.lower() == slots["app"].lower():
        input_els = [
            el for el in ui_elements
            if el.get("role") in ("input", "search") and el.get("source") == "ax"
        ]
        if not input_els:
            input_els = [el for el in ui_elements if el.get("role") in ("input", "search")]
        if not input_els:
            return None

        best_in: dict[str, Any] | None = None
        if "搜索" in instruction or "search" in instruction.lower():
            search_els = [
                el for el in input_els
                if el.get("role") == "search" or "搜" in str(el.get("text", "")) or "search" in str(el.get("text", "")).lower()
            ]
            if len(search_els) == 1:
                best_in = search_els[0]
        if best_in is None:
            if len(input_els) == 1:
                best_in = input_els[0]
            else:
                sorted_by_area = sorted(
                    input_els,
                    key=lambda e: int(e.get("w", 1)) * int(e.get("h", 1)),
                    reverse=True,
                )
                area0 = int(sorted_by_area[0].get("w", 1)) * int(sorted_by_area[0].get("h", 1))
                area1 = int(sorted_by_area[1].get("w", 1)) * int(sorted_by_area[1].get("h", 1))
                if area0 >= area1 * 1.5:
                    best_in = sorted_by_area[0]

        if best_in is not None:
            submit = slots.get("submit", "true") == "true"
            return [
                {"action": "type_text", "id": best_in["id"], "text": slots["text"], "submit": submit},
                {"action": "done", "summary": f"已在 {frontmost} 输入内容"},
            ]

    return None


class SkillCache:
    def __init__(self, cache_path: Path | None = None) -> None:
        env_path = os.environ.get("SKYDIVE_SKILL_CACHE_PATH", "").strip()
        self.path = cache_path or (Path(env_path) if env_path else (ROOT_DIR / ".skill_cache.json"))
        self.skills: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self.skills = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.skills = data
        except Exception:
            self.skills = {}

    def _save(self) -> None:
        if len(self.skills) > 100:
            items = sorted(self.skills.items(), key=lambda kv: kv[1].get("updated_at", 0.0), reverse=True)[:100]
            self.skills = dict(items)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.skills, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def clear(self) -> None:
        self.skills = {}
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass

    def invalidate(
        self,
        instruction: str,
        installed_apps: list[str],
        frontmost_app: str = "",
    ) -> bool:
        parsed = extract_command_template(instruction, installed_apps, frontmost_app=frontmost_app)
        if not parsed:
            return False
        tpl_key, slots = parsed
        scoped_key = self._scoped_cache_key(tpl_key, slots, frontmost_app)
        removed = False
        for k in (scoped_key, tpl_key):
            if k in self.skills:
                del self.skills[k]
                removed = True
        if removed:
            self._save()
        return removed

    @staticmethod
    def _scoped_cache_key(tpl_key: str, slots: dict[str, str], frontmost_app: str) -> str:
        app_norm = (slots.get("app") or frontmost_app).strip().lower()
        if tpl_key == "click_target":
            target_norm = slots.get("target", "").strip().lower()
            return f"click_target:{app_norm}:{target_norm}"
        if tpl_key == "play_media":
            query_norm = slots.get("query", "").strip().lower()
            return f"play_media:{app_norm}:{query_norm}"
        return tpl_key

    @staticmethod
    def _is_semantically_mismatched_click(tpl_key: str, slots: dict[str, str], el: dict[str, Any]) -> bool:
        if tpl_key != "click_target":
            return False
        target = slots.get("target", "").strip().lower()
        if not target:
            return False
        hint = str(el.get("text", "")).strip().lower()
        role = str(el.get("role", "")).strip().lower()
        source = str(el.get("source", "")).strip().lower()
        if source == "ocr" or role == "text":
            if not hint:
                return True
            if target not in hint and hint not in target and not any(ch in hint for ch in target if "\u4e00" <= ch <= "\u9fff"):
                return True
        return False

    @staticmethod
    def _match_step_element(
        ui_elements: list[dict[str, Any]],
        target_role: str,
        hint: str,
        ax: int,
        ay: int,
    ) -> dict[str, Any] | None:
        compat_roles = {"input", "search"} if target_role in ("input", "search") else {target_role}
        hint_low = hint.strip().lower()
        for el in ui_elements:
            if str(el.get("role", "")) not in compat_roles:
                continue
            el_text = str(el.get("text", "")).strip().lower()
            if hint_low and hint_low in el_text:
                return el
        for el in ui_elements:
            if str(el.get("role", "")) not in compat_roles:
                continue
            if abs(int(el.get("x", 0)) - ax) <= 90 and abs(int(el.get("y", 0)) - ay) <= 90:
                return el
        return None

    def try_replay(self, instruction: str, screen_info: dict[str, Any]) -> list[dict[str, Any]] | None:
        installed = [str(a) for a in screen_info.get("installed_apps", [])]
        frontmost = str(screen_info.get("frontmost_app", "")).strip()
        ui_elements = screen_info.get("ui_elements") or screen_info.get("ocr_elements") or []
        if not ui_elements or not frontmost:
            return None

        parsed = extract_command_template(instruction, installed, frontmost_app=frontmost)
        if not parsed:
            return None
        tpl_key, slots = parsed
        scoped_key = self._scoped_cache_key(tpl_key, slots, frontmost)
        entry = self.skills.get(scoped_key)
        if entry is None and tpl_key not in ("click_target", "play_media"):
            entry = self.skills.get(tpl_key)
        if not entry:
            return None
        if frontmost.lower() != str(entry.get("app", "")).lower():
            return None

        raw_steps = entry.get("steps")
        if isinstance(raw_steps, list) and 1 <= len(raw_steps) <= 3:
            replayed_actions: list[dict[str, Any]] = []
            for step in raw_steps:
                if not isinstance(step, dict):
                    return None
                atype = step.get("action")
                matched_el = self._match_step_element(
                    ui_elements,
                    str(step.get("role", "")),
                    str(step.get("text_hint", "")),
                    int(step.get("approx_x", 500)),
                    int(step.get("approx_y", 500)),
                )
                if matched_el is None:
                    return None
                if atype == "type_text":
                    if "text" not in slots:
                        return None
                    replayed_actions.append(
                        {
                            "action": "type_text",
                            "id": matched_el["id"],
                            "text": slots["text"],
                            "submit": bool(step.get("submit", True)),
                        }
                    )
                elif atype == "click_id":
                    count_val = int(slots.get("count", step.get("count", 1)))
                    replayed_actions.append(
                        {
                            "action": "click_id",
                            "id": matched_el["id"],
                            "count": count_val,
                        }
                    )
                elif atype == "hover":
                    hover_act: dict[str, Any] = {"action": "hover", "id": matched_el["id"]}
                    if step.get("duration_ms") is not None:
                        hover_act["duration_ms"] = int(step["duration_ms"])
                    replayed_actions.append(hover_act)
                else:
                    return None

            entry["hits"] = int(entry.get("hits", 0)) + 1
            entry["updated_at"] = time.time()
            self._save()
            replayed_actions.append(
                {"action": "done", "summary": f"已完成 ({len(replayed_actions)}步技能缓存)"}
            )
            return replayed_actions

        # Legacy single-step compatibility path
        matched_el = self._match_step_element(
            ui_elements,
            str(entry.get("role", "")),
            str(entry.get("text_hint", "")),
            int(entry.get("approx_x", 500)),
            int(entry.get("approx_y", 500)),
        )
        if matched_el is None:
            return None

        entry["hits"] = int(entry.get("hits", 0)) + 1
        entry["updated_at"] = time.time()
        self._save()

        act_type = entry.get("action_type")
        if act_type == "type_text" and "text" in slots:
            return [
                {
                    "action": "type_text",
                    "id": matched_el["id"],
                    "text": slots["text"],
                    "submit": bool(entry.get("submit", True)),
                },
                {"action": "done", "summary": f"已完成 (技能缓存 #{matched_el['id']})"},
            ]
        if act_type == "click_id":
            return [
                {"action": "click_id", "id": matched_el["id"], "count": int(slots.get("count", "1"))},
                {"action": "done", "summary": f"已完成点击 (技能缓存 #{matched_el['id']})"},
            ]
        return None

    def record_success(
        self,
        instruction: str,
        installed_apps: list[str],
        frontmost_app: str,
        history: list[dict[str, Any]],
        fallback_ui_elements: list[dict[str, Any]] | None = None,
    ) -> bool:
        parsed = extract_command_template(instruction, installed_apps, frontmost_app=frontmost_app)
        if not parsed:
            return False
        tpl_key, slots = parsed
        target_app = slots.get("app") or frontmost_app
        if not target_app:
            return False

        collected_steps: list[dict[str, Any]] = []
        primary_el: dict[str, Any] | None = None
        primary_act: dict[str, Any] | None = None

        for h in reversed(history):
            act = h.get("action") or {}
            res = h.get("result") or {}
            if res.get("ok") is False:
                continue
            atype = act.get("action")
            tid = act.get("id")
            if atype in ("hover", "click_id", "type_text") and tid is not None:
                elems = h.get("ui_elements") or fallback_ui_elements or []
                el = next((e for e in elems if e.get("id") == tid), None)
                if not el:
                    continue
                if atype == "click_id" and self._is_semantically_mismatched_click(tpl_key, slots, el):
                    return False
                step_rec: dict[str, Any] = {
                    "action": atype,
                    "role": str(el.get("role", "input" if atype == "type_text" else "button")),
                    "text_hint": str(el.get("text", "")).strip()[:32],
                    "approx_x": int(el.get("x", 500)),
                    "approx_y": int(el.get("y", 500)),
                }
                if atype == "click_id":
                    step_rec["count"] = int(act.get("count", 1))
                elif atype == "type_text":
                    step_rec["submit"] = bool(act.get("submit", True))
                elif atype == "hover" and act.get("duration_ms") is not None:
                    step_rec["duration_ms"] = int(act.get("duration_ms", 220))

                collected_steps.append(step_rec)
                if primary_el is None and atype in ("type_text", "click_id"):
                    primary_el = el
                    primary_act = act
                if len(collected_steps) >= 3:
                    break
            elif collected_steps:
                break

        if not collected_steps:
            return False

        cache_key = self._scoped_cache_key(tpl_key, slots, target_app)
        collected_steps.reverse()
        if primary_el is None or primary_act is None:
            last_step = collected_steps[-1]
            self.skills[cache_key] = {
                "app": target_app,
                "role": last_step["role"],
                "text_hint": last_step["text_hint"],
                "approx_x": last_step["approx_x"],
                "approx_y": last_step["approx_y"],
                "action_type": last_step["action"],
                "submit": bool(last_step.get("submit", True)),
                "steps": collected_steps,
                "hits": 1,
                "updated_at": time.time(),
            }
        else:
            self.skills[cache_key] = {
                "app": target_app,
                "role": str(primary_el.get("role", "input")),
                "text_hint": str(primary_el.get("text", "")).strip()[:32],
                "approx_x": int(primary_el.get("x", 500)),
                "approx_y": int(primary_el.get("y", 500)),
                "action_type": primary_act.get("action"),
                "submit": bool(primary_act.get("submit", True)),
                "steps": collected_steps,
                "hits": 1,
                "updated_at": time.time(),
            }
        self._save()
        return True


def parse_compound_lookup_and_write(
    instruction: str,
    installed_apps: list[str],
) -> tuple[str, str] | None:
    inst = instruction.strip().rstrip("。！!，,？? ")
    m = re.match(
        r"^(?:请|帮我)?(?:先)?(?:去网页|上网|打开网页)?(?:查一下|搜索|搜一下|查询|查)\s*(.+?)\s*(?:然后|再|并|并且)\s*(?:把结果|把内容|把它|结果)?(?:输入|写进|写入|发到|粘贴到)\s*(.+)$",
        inst,
    )
    if not m:
        return None
    query = m.group(1).strip(" ，,")
    target_raw = m.group(2).strip(" ，,")
    matched_app = _resolve_app_name(target_raw, installed_apps)
    if query and matched_app:
        return query, matched_app
    return None


async def headless_web_lookup(query: str) -> str | None:
    q = query.strip()
    if not q:
        return None

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }

    if "天气" in q:
        city = re.sub(r"(?:今天|明天|后天|现在|的|天气|怎么样|如何)", "", q).strip()
        if not city:
            city = "Shanghai"
        try:
            async with httpx.AsyncClient(timeout=3.5, follow_redirects=True) as client:
                r = await client.get(f"https://wttr.in/{quote(city)}?format=3&lang=zh", headers=headers)
                if r.status_code == 200:
                    line = r.text.strip()
                    if line and "<html" not in line.lower():
                        return line[:160]
        except Exception:
            pass

    try:
        async with httpx.AsyncClient(timeout=4.0, follow_redirects=True) as client:
            r = await client.get(f"https://cn.bing.com/search?q={quote(q)}", headers=headers)
            if r.status_code == 200:
                m_algo = re.search(r'<li class="b_algo"[^>]*>(.*?)</li>', r.text, flags=re.DOTALL)
                if m_algo:
                    block = m_algo.group(1)
                    m_p = re.search(r"<p[^>]*>(.*?)</p>", block, flags=re.DOTALL)
                    raw_txt = m_p.group(1) if m_p else block
                    clean = re.sub(r"<[^>]+>", " ", raw_txt)
                    clean = re.sub(r"\s+", " ", html.unescape(clean)).strip()
                    if clean:
                        return clean[:180]
    except Exception:
        pass

    return None
