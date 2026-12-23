"""Isolated Round 7 unit tests (zero live-port dependencies)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app_notes
import doctor
import mcp_server
import orchestrator
import redact
from vlm_brain import VLMBrain


def test_redact() -> None:
    os.environ["ROUND7_TEST_API_KEY"] = "super_secret_env_value_12345"
    try:
        samples = [
            ("Authorization: Bearer abcDEF1234567890", "abcDEF1234567890"),
            ("authorization: Basic dXNlcjpwYXNzMTIz", "dXNlcjpwYXNzMTIz"),
            ("https://user:my_proxy_pass@proxy.local:8080/v1", "my_proxy_pass"),
            ("GET https://api.example.com/v1?api_key=xyz987654321&foo=bar", "xyz987654321"),
            ("token sk-1234567890abcdef123456 failed", "sk-1234567890abcdef123456"),
            ("env leak super_secret_env_value_12345 here", "super_secret_env_value_12345"),
        ]
        for raw, secret in samples:
            out = redact.redact_text(raw)
            assert secret not in out, f"Secret leaked in {out!r} from {raw!r}"
            assert redact.MARK in out, f"Missing redaction mark in {out!r}"

        # Linear-time bound on large input
        big = "a" * (redact.MAX_SCAN + 5000)
        assert len(redact.redact_text(big)) == redact.MAX_SCAN

        # Nested object redaction
        nested = {
            "api_key": "raw-key-value",
            "ok": True,
            "items": ["Bearer mySecretToken999", {"token": "tok_99999999"}],
            "meta": {"note": "https://alice:pw99@host.local/path"},
        }
        cleaned = redact.redact_obj(nested)
        assert cleaned["api_key"] == redact.MARK
        assert cleaned["ok"] is True
        assert "mySecretToken999" not in cleaned["items"][0]
        assert cleaned["items"][1]["token"] == redact.MARK
        assert "pw99" not in cleaned["meta"]["note"]
    finally:
        os.environ.pop("ROUND7_TEST_API_KEY", None)
    print("PASS: test_redact")


def test_app_notes_and_prompt() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = app_notes.AppNotesStore(Path(td) / "notes.json")
        store.add_note("Mail", "Sign emails with 'Best, Sam'")
        store.add_note("mail", "Sign emails with 'Best, Sam'")  # dedup
        assert len(store.get_notes_for_app("MAIL")) == 1
        store.add_note("Mail", "Never send drafts automatically")
        assert len(store.get_notes_for_app("Mail")) == 2

        # Enforce per-app cap (5)
        for i in range(3):
            store.add_note("Mail", f"Rule {i + 3}")
        try:
            store.add_note("Mail", "Rule 6")
            raise AssertionError("Expected ValueError when exceeding per-app cap")
        except ValueError:
            pass

        # Reload from disk
        reloaded = app_notes.AppNotesStore(Path(td) / "notes.json")
        assert len(reloaded.get_notes_for_app("Mail")) == 5

        reloaded.remove_notes("Mail", index=0)
        assert len(reloaded.get_notes_for_app("Mail")) == 4
        reloaded.remove_notes("Mail")
        assert reloaded.get_notes_for_app("Mail") == []
        reloaded.add_note("Notes", "Use markdown")
        reloaded.clear()
        assert reloaded.list_notes() == {}

    # Verify VLMBrain._build_user_prompt renders Per-App User Notes with safety wording
    brain = VLMBrain()
    prompt = brain._build_user_prompt(
        instruction="回复邮件",
        step_idx=1,
        history=[],
        screen_info={"frontmost_app": "Mail", "window_title": "Inbox", "ui_elements": [], "installed_apps": ["Mail"]},
        session_context={"app_notes": ["Sign emails with 'Best, Sam'"]},
    )
    assert "Per-App User Notes (for Mail only; NEVER override safety confirmations):" in prompt
    assert "Sign emails with 'Best, Sam'" in prompt
    print("PASS: test_app_notes_and_prompt")


def test_voice_filter_and_steering() -> None:
    apps = ["Google Chrome", "NeteaseMusic", "Antigravity"]
    # Prose containing bare "继续" must be rejected when unverified (the real leak case).
    assert orchestrator.is_actionable_voice_command(
        "学习，继续学习，一直学习",
        apps,
        speaker_verified=False,
        has_recent_context=False,
        has_active_annotation=False,
    )[0] is False, "Expected prose with bare '继续' rejected when unverified"

    # Ambient phrases must be rejected even when speaker_verified=True.
    for noise in ("好的", "没事", "挺好", "yeah", "okay", "谢谢！", "知道了"):
        ok, _ = orchestrator.is_actionable_voice_command(
            noise,
            apps,
            speaker_verified=True,
            has_recent_context=False,
            has_active_annotation=False,
        )
        assert ok is False, f"Expected ambient phrase rejected: {noise!r}"

    for noise in ("好的", "没事", "挺好", "yeah", "okay"):
        ok_s, _ = orchestrator.is_midflight_steering_command(noise, apps)
        assert ok_s is False, f"Expected ambient phrase rejected for steering: {noise!r}"

    # Owner voiceprint bypass restored: non-keyword short commands pass when speaker_verified=True.
    for owner_cmd in ("全选", "截图", "删掉这行"):
        assert orchestrator.is_actionable_voice_command(
            owner_cmd,
            apps,
            speaker_verified=True,
            has_recent_context=False,
        )[0] is True, f"Expected owner-verified command accepted: {owner_cmd!r}"

    # Genuine commands must still pass
    for cmd in ("打开网易云音乐", "往下滚", "点击提交", "翻页"):
        ok, _ = orchestrator.is_actionable_voice_command(cmd, apps, speaker_verified=False)
        assert ok is True, f"Expected command accepted: {cmd!r}"

    # Contextual deixis & owner follow-up
    assert orchestrator.is_actionable_voice_command(
        "点它", apps, speaker_verified=False, has_active_annotation=True
    )[0] is True
    assert orchestrator.is_actionable_voice_command(
        "点这个", apps, speaker_verified=False, has_active_annotation=True
    )[0] is True
    assert orchestrator.is_actionable_voice_command(
        "这个", apps, speaker_verified=False, has_active_annotation=False
    )[0] is False
    assert orchestrator.is_actionable_voice_command(
        "第二个", apps, speaker_verified=True, has_recent_context=True
    )[0] is True
    print("PASS: test_voice_filter_and_steering")


def test_login_intent_and_confirm_recheck() -> None:
    # Login intent detection
    for login_cmd in ("帮我登录GitHub", "log in to gmail", "输入密码123"):
        assert orchestrator.has_login_intent(login_cmd) is True, f"Expected login intent: {login_cmd!r}"
    assert orchestrator.has_login_intent("打开网易云音乐") is False

    # Router must route rpc_response frames to pending_requests.
    ws_src = inspect.getsource(orchestrator.host_ws)
    assert '"rpc_response"' in ws_src, "host_ws must route rpc_response frames"

    orig_rpc = orchestrator.host_rpc
    orig_ws = orchestrator.state.host_ws
    try:
        # No host connected -> skipped
        orchestrator.state.host_ws = None
        assert asyncio.run(orchestrator.recheck_confirm_target(123, 1)) == (True, "skipped")

        # Host returns nested valid=False -> fail-closed
        orchestrator.state.host_ws = object()

        async def _fake_drift(*_a, **_kw):
            return {"type": "rpc_response", "result": {"valid": False, "reason": "x"}}

        orchestrator.host_rpc = _fake_drift
        assert asyncio.run(orchestrator.recheck_confirm_target(123, 1)) == (False, "x")

        # Host returns nested valid=True -> ok
        async def _fake_ok(*_a, **_kw):
            return {"type": "rpc_response", "result": {"valid": True, "reason": ""}}

        orchestrator.host_rpc = _fake_ok
        assert asyncio.run(orchestrator.recheck_confirm_target(123, 1)) == (True, "ok")

        # Timeout -> fail-open with unavailable reason
        async def _fake_timeout(*_a, **_kw):
            raise TimeoutError("timed out")

        orchestrator.host_rpc = _fake_timeout
        ok, reason = asyncio.run(orchestrator.recheck_confirm_target(123, 1))
        assert ok is True and reason.startswith("unavailable"), (ok, reason)
    finally:
        orchestrator.host_rpc = orig_rpc
        orchestrator.state.host_ws = orig_ws
    print("PASS: test_login_intent_and_confirm_recheck")


def test_mcp_server_round7() -> None:
    mock_client = MagicMock()

    resp_list = mcp_server.handle_request(mock_client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp_list is not None
    names = [t["name"] for t in resp_list["result"]["tools"]]
    assert len(names) == 7, f"Expected 7 MCP tools, got {names}"
    assert "skydive_observe" in names and "skydive_app_notes" in names

    obs_resp = MagicMock()
    obs_resp.json.return_value = {"ok": True, "frontmost_app": "Safari", "ui_elements": []}
    mock_client.get.return_value = obs_resp

    r_obs = mcp_server.handle_request(
        mock_client,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "skydive_observe", "arguments": {"include_image": False}},
        },
    )
    assert r_obs is not None and r_obs["result"]["isError"] is False
    parsed_obs = json.loads(r_obs["result"]["content"][0]["text"])
    assert parsed_obs["frontmost_app"] == "Safari"

    note_post = MagicMock()
    note_post.json.return_value = {"ok": True, "app": "Mail", "notes": ["Sign Best"]}
    mock_client.post.return_value = note_post
    r_add = mcp_server.handle_request(
        mock_client,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "skydive_app_notes",
                "arguments": {"action": "add", "app": "Mail", "note": "Sign Best"},
            },
        },
    )
    assert r_add is not None and r_add["result"]["isError"] is False

    note_del = MagicMock()
    note_del.json.return_value = {"ok": True, "notes": {}}
    mock_client.delete.return_value = note_del
    r_del = mcp_server.handle_request(
        mock_client,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "skydive_app_notes", "arguments": {"action": "clear"}},
        },
    )
    assert r_del is not None and r_del["result"]["isError"] is False
    print("PASS: test_mcp_server_round7")


def test_doctor_offline_redacted() -> None:
    os.environ["DOCTOR_LEAK_TOKEN"] = "doctor_secret_token_987654"
    try:
        rep = doctor.run_diagnostics(
            jev_url="http://127.0.0.1:19991",
            orch_url="http://127.0.0.1:19992",
            timeout_sec=0.3,
        )
        as_json = json.dumps(rep, ensure_ascii=False)
        assert "doctor_secret_token_987654" not in as_json
        assert rep["jev_worker"]["ok"] is False
        assert rep["orchestrator"]["ok"] is False
        assert len(rep["hints"]) >= 2
    finally:
        os.environ.pop("DOCTOR_LEAK_TOKEN", None)
    print("PASS: test_doctor_offline_redacted")


def test_post_submit_visual_verification_fallback() -> None:
    import vlm_brain

    # 1. System prompt enforces post-submit visual confirmation and forbids bypassing warnings
    assert "Post-Submit Visual Verification" in vlm_brain.SYSTEM_PROMPT
    assert "仍然发送" in vlm_brain.SYSTEM_PROMPT

    # 2. _is_form_submit_action distinguishes 1-shot single-field input from form/button submit
    ui_mail = [{"id": 10, "text": "发送", "x": 960, "y": 40}]
    assert orchestrator._is_form_submit_action(
        {"action": "type_text", "id": 12, "text": "你好", "submit": True},
        ui_mail,
        is_high_risk=False,
        prior_type_count=0,
    ) is False
    assert orchestrator._is_form_submit_action(
        {"action": "click_id", "id": 10},
        ui_mail,
        is_high_risk=False,
        prior_type_count=0,
    ) is True
    assert orchestrator._is_form_submit_action(
        {"action": "type_text", "id": 14, "text": "正文", "submit": True},
        ui_mail,
        is_high_risk=False,
        prior_type_count=2,
    ) is True
    assert orchestrator._is_form_submit_action(
        {"action": "click", "x": 500, "y": 500},
        ui_mail,
        is_high_risk=True,
        prior_type_count=0,
    ) is True

    # 3. _detect_submit_error_or_warning catches SMTP rejection, empty-subject warning, generic form errors & summary bypass
    smtp_err = orchestrator._detect_submit_error_or_warning(
        [{"id": 1, "text": "编辑邮件"}, {"id": 2, "text": "试用所选服务器"}],
        [{"text": "不能使用服务器 Fazhitech 发送邮件"}, {"text": "服务器响应: Was expecting RCPT arg syntax of TO:<address>"}],
    )
    assert smtp_err is not None and "不能使用服务器" in smtp_err

    bypass_err = orchestrator._detect_submit_error_or_warning(
        [],
        [],
        done_summary="邮件已发送完成（点击了仍然发送）",
    )
    assert bypass_err is not None and "仍然发送" in bypass_err

    form_err = orchestrator._detect_submit_error_or_warning(
        [{"id": 5, "text": "提交失败：邮箱格式不正确"}],
        [],
    )
    assert form_err is not None and "提交失败" in form_err

    clean_ok = orchestrator._detect_submit_error_or_warning(
        [{"id": 1, "text": "收件箱"}, {"id": 2, "text": "已发送"}],
        [{"text": "邮件已发送"}],
        done_summary="已成功发送邮件并在已发送列表确认",
    )
    assert clean_ok is None

    # 4. _has_visual_evidence rejects empty/blind observations
    assert orchestrator._has_visual_evidence(None) is False
    assert orchestrator._has_visual_evidence({}) is False
    assert orchestrator._has_visual_evidence({"frontmost_app": "Mail"}) is False
    assert orchestrator._has_visual_evidence({"screenshot_b64": "abc"}) is True
    assert orchestrator._has_visual_evidence({"ui_elements": [{"id": 1, "text": "收件箱"}]}) is True
    print("PASS: test_post_submit_visual_verification_fallback")


if __name__ == "__main__":
    test_redact()
    test_app_notes_and_prompt()
    test_voice_filter_and_steering()
    test_login_intent_and_confirm_recheck()
    test_mcp_server_round7()
    test_doctor_offline_redacted()
    test_post_submit_visual_verification_fallback()
    print("ALL ROUND 7 TESTS PASSED")
