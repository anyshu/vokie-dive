import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from browser_bridge import annotate_media_transition, format_dom_snapshot_line
import orchestrator
from vlm_brain import validate_remote_endpoint_security


def test_media_transition_detects_bilibili_title_before_source_swap():
    prev_dom = {
        "url": "https://www.bilibili.com/video/BV1old?p=1",
        "title": "凡人修仙传 第120集 - 哔哩哔哩",
        "videos": [
            {
                "paused": False,
                "readyState": 4,
                "currentSrc": "blob:https://www.bilibili.com/old-ep-stream",
                "currentTime": 420,
                "duration": 1200,
            }
        ],
    }
    curr_dom = {
        "url": "https://www.bilibili.com/video/BV1old?p=2",
        "title": "凡人修仙传 第121集 - 哔哩哔哩",
        "videos": [
            {
                "paused": False,
                "readyState": 4,
                "currentSrc": "blob:https://www.bilibili.com/old-ep-stream",
                "currentTime": 421,
                "duration": 1200,
            }
        ],
    }
    annotated = annotate_media_transition(curr_dom, prev_dom)
    assert annotated is not None
    assert annotated.get("media_transitioning") is True
    assert annotated["videos"][0].get("transitioning") is True
    line = format_dom_snapshot_line(annotated)
    assert "transitioning=true" in line
    assert "paused=false" not in line


def test_media_transition_marks_loading_when_ready_state_lt_2():
    curr_dom = {
        "url": "https://www.youtube.com/watch?v=abc123",
        "title": "New Video - YouTube",
        "videos": [
            {
                "paused": False,
                "readyState": 1,
                "currentSrc": "blob:https://www.youtube.com/new-stream",
                "currentTime": 0,
                "duration": 0,
            }
        ],
    }
    annotated = annotate_media_transition(curr_dom, None)
    assert annotated is not None
    assert annotated["videos"][0].get("loading") is True
    line = format_dom_snapshot_line(annotated)
    assert "loading=true" in line
    assert "readyState=1" in line


def test_media_transition_normal_playing_after_source_swap():
    prev_dom = {
        "url": "https://www.bilibili.com/video/BV1old?p=1",
        "title": "Ep 1",
        "videos": [{"paused": False, "readyState": 4, "currentSrc": "blob:ep1", "currentTime": 100, "duration": 1000}],
    }
    curr_dom = {
        "url": "https://www.bilibili.com/video/BV1old?p=2",
        "title": "Ep 2",
        "videos": [{"paused": False, "readyState": 4, "currentSrc": "blob:ep2", "currentTime": 3, "duration": 1000}],
    }
    annotated = annotate_media_transition(curr_dom, prev_dom)
    assert annotated is not None
    assert not annotated.get("media_transitioning")
    line = format_dom_snapshot_line(annotated)
    assert line == "video[0]: paused=false time=3s/1000s"


def test_system_auth_dialog_guard_recognizes_localized_dialogs():
    assert orchestrator.is_system_auth_dialog("SecurityAgent", "") is True
    assert orchestrator.is_system_auth_dialog("钥匙串访问", "") is True
    assert orchestrator.is_system_auth_dialog("System Settings", "隐私与安全性") is True
    assert orchestrator.is_system_auth_dialog("Finder", "安装器想要进行更改") is True
    assert orchestrator.is_system_auth_dialog("Notes", "Setup notes") is False
    assert orchestrator.is_system_auth_dialog("Google Chrome", "GitHub - Pull Requests") is False

    need, desc, _ = orchestrator.requires_safety_confirmation(
        {"action": "click_id", "id": 1},
        [{"id": 1, "text": "好"}],
        "点击好",
        frontmost_app="SecurityAgent",
        window_title="需要密码",
    )
    assert need is True
    assert "系统授权弹窗" in desc


def test_consecutive_refused_turn_detector():
    assert orchestrator.is_turn_fully_refused([]) is False
    assert orchestrator.is_turn_fully_refused([{"result": {"ok": False, "blocked_repeat": True}}]) is True
    assert orchestrator.is_turn_fully_refused([{"result": {"ok": False, "stale_target": True}}]) is True
    assert orchestrator.is_turn_fully_refused([{"result": {"ok": False, "blocked": True, "secure_field": True}}]) is True
    assert orchestrator.is_turn_fully_refused([
        {"result": {"ok": False, "blocked_repeat": True}},
        {"result": {"ok": True}},
    ]) is False


def test_validate_remote_endpoint_security():
    # Allowed: https, loopback, private LAN, or empty key
    validate_remote_endpoint_security("https://api.openai.com/v1", "sk-secret-123456")
    validate_remote_endpoint_security("http://127.0.0.1:8000/v1", "sk-secret-123456")
    validate_remote_endpoint_security("http://localhost:11434/v1", "sk-secret-123456")
    validate_remote_endpoint_security("http://192.168.1.50:8000/v1", "sk-secret-123456")
    validate_remote_endpoint_security("http://10.0.0.10:8000/v1", "sk-secret-123456")
    validate_remote_endpoint_security("http://example.com/v1", "")
    validate_remote_endpoint_security("http://example.com/v1", "EMPTY")

    # Rejected: public HTTP + real API key
    with pytest.raises(ValueError, match="明文 HTTP"):
        validate_remote_endpoint_security("http://api.example.com/v1", "sk-live-secret-999")
    with pytest.raises(ValueError, match="明文 HTTP"):
        validate_remote_endpoint_security("api.example.com/v1", "sk-live-secret-999")


def test_recent_identical_actions_ignores_stale_observation_aborts():
    act = {"action": "type_text", "id": 11, "text": "anyshu@163.com", "submit": False}
    history = [
        {"step": 4, "action": act, "result": {"ok": False, "stale_observation": True}},
    ]
    total_id, ineffective_id = orchestrator._recent_identical_actions(history, act, window=6)
    assert total_id == 0
    assert ineffective_id == 0

    history_target = [
        {"step": 4, "action": act, "result": {"ok": False, "stale_target": True}},
    ]
    total_t, ineffective_t = orchestrator._recent_identical_actions(history_target, act, window=6)
    assert total_t == 0
    assert ineffective_t == 0


def test_premature_search_page_done_rejected_when_playback_requested():
    rejected, url = orchestrator.is_premature_search_page_done(
        "在 Google Chrome 打开 B站搜索《凡人修仙传》，进入正片选集并播放最新一集",
        "",
        [{"step": 1, "action": {"action": "open_url", "url": "https://www.bilibili.com/search?keyword=凡人修仙传"}}],
        "已打开 B站搜索《凡人修仙传》",
    )
    assert rejected is True
    assert "bilibili.com/search" in url

    # Already on a playback page -> allow done
    rejected_watch, _ = orchestrator.is_premature_search_page_done(
        "播放最新一集",
        "https://www.bilibili.com/bangumi/play/ep12345",
        [],
        "已开始播放",
    )
    assert rejected_watch is False


def test_extract_error_dialog_snippet_and_repair_context_prompt():
    snippet = orchestrator.extract_error_dialog_snippet(
        [{"id": 1, "text": "编辑邮件"}, {"id": 2, "text": "不能使用服务器 Fazhitech 发送邮件"}],
        [{"text": "服务器拒绝了地址“2026-12-22 全球六城天气与出行报告”"}],
        window_title="发送错误",
    )
    assert "不能使用服务器" in snippet
    assert "拒绝了地址" in snippet

    # Normal screen without errors returns empty
    empty = orchestrator.extract_error_dialog_snippet(
        [{"id": 1, "text": "收件人："}, {"id": 2, "text": "主题："}],
        [{"text": "新邮件"}],
        window_title="新邮件",
    )
    assert empty == ""

    from vlm_brain import VLMBrain
    brain = VLMBrain()
    prompt = brain._build_user_prompt(
        "提交表单",
        6,
        [],
        {"frontmost_app": "Safari", "window_title": "Form", "ui_elements": []},
        session_context={"repair_context": snippet},
    )
    assert "Active Error Recovery Context" in prompt
    assert "拒绝了地址" in prompt
