"""End-to-end OneBot v11 automated test suite for OnlyYou (group + private).

Runs against either:
- ``--mode ci``: Containerized AstrBot + local Mock OpenAI server (0 Token,
  100% deterministic, includes white-box LLM prompt assertions).
- ``--mode live``: Remote/local AstrBot running real LLMs over an isolated
  ``aiocqhttp`` Reverse WS test instance bound to ``default_soul``.

Usage example::

    python3 -m tools.onebot_mock.e2e_suite \
        --mode live \
        --ws-url ws://127.0.0.1:16198/ws \
        --ws-token "$ONEBOT_TEST_TOKEN" \
        --dashboard-url http://127.0.0.1:16185 \
        --dashboard-user "$ASTRBOT_DASHBOARD_USERNAME" \
        --dashboard-pass "$ASTRBOT_DASHBOARD_PASSWORD" \
        --platform-id mock_onebot \
        --soul-id default_soul \
        --admin-uid "$ONEBOT_TEST_ADMIN_UID"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .client import MockOneBotClient, OutboundMessage, VirtualUser
from .dashboard_client import DashboardClient


@dataclass
class CaseResult:
    name: str
    passed: bool
    duration: float
    detail: str = ""
    skipped: bool = False


class MockLLMInspector:
    """Queries the local MockOpenAIServer's ``/_mock/*`` inspection endpoints."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def reset(self) -> None:
        req = urllib.request.Request(
            f"{self.base_url}/_mock/reset", data=b"{}", method="POST"
        )
        with self._opener.open(req, timeout=5.0) as resp:
            resp.read()

    def requests(self) -> List[Dict[str, Any]]:
        req = urllib.request.Request(f"{self.base_url}/_mock/requests", method="GET")
        with self._opener.open(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return list(data.get("requests") or [])


def _join_texts(msgs: List[OutboundMessage]) -> str:
    return "\n".join(m.text for m in msgs if m.text).strip()


class OnlyYouOneBotE2ERunner:
    """Orchestrates end-to-end group & private test scenarios over OneBot v11."""

    def __init__(
        self,
        *,
        mode: str,
        ws_url: str,
        ws_token: str,
        bot_uid: int,
        platform_id: str,
        soul_id: str,
        admin_uid: int,
        group_id: int,
        dashboard: Optional[DashboardClient],
        mock_llm: Optional[MockLLMInspector],
        reply_timeout: float,
        settle_sec: float = 1.5,
    ) -> None:
        self.mode = mode
        self.ws_url = ws_url
        self.ws_token = ws_token
        self.bot_uid = int(bot_uid)
        self.platform_id = platform_id
        self.soul_id = soul_id
        self.admin_uid = int(admin_uid)
        self.group_id = int(group_id)
        self.dashboard = dashboard
        self.mock_llm = mock_llm
        self.reply_timeout = float(reply_timeout)
        self.settle_sec = float(settle_sec)

        # Deterministic test cast (distinct from real users)
        self.l1_uid = 990001
        self.l2_uid = 990002
        self.l3_uid = self.admin_uid

        self.client = MockOneBotClient(
            ws_url=self.ws_url,
            self_id=self.bot_uid,
            bot_nickname="灵魂酱",
            access_token=self.ws_token,
            heartbeat_interval_ms=25000,
        )
        self._saved_settings: Optional[Dict[str, Any]] = None
        self._saved_overview_action: Optional[str] = None
        self._saved_overview_title: Optional[str] = None

    def _setup_virtual_world(self) -> None:
        u1 = self.client.register_user(self.l1_uid, "测试路人甲", card="路人甲")
        u2 = self.client.register_user(self.l2_uid, "测试熟人乙", card="熟人乙")
        u3 = self.client.register_user(self.l3_uid, "测试管理员", card="管理员", role="owner")
        self.client.register_group(
            self.group_id, "OnlyYou自动化测试群", members=[u1, u2, u3]
        )

    def _prepare_plugin_state(self) -> None:
        if self.dashboard is None:
            return
        self.dashboard.login()
        # Ensure platform is bound to our test soul (idempotent)
        try:
            self.dashboard.bind_platform(self.soul_id, self.platform_id)
        except Exception as exc:
            print(f"[warn] bind_platform({self.soul_id}, {self.platform_id}): {exc}")

        # Snapshot current slot & settings so we restore cleanly on exit
        try:
            ov = self.dashboard.get_overview(self.soul_id)
            cur = ov.get("current_slot") or {}
            self._saved_overview_action = str(cur.get("action_type") or "IDLE_ROAM")
            self._saved_overview_title = str(cur.get("title") or "")
        except Exception:
            pass

        try:
            settings_data = self.dashboard.get_settings()
            vals = settings_data.get("values") or {}
            atmo = vals.get("atmosphere_config") or {}
            sched = vals.get("schedule_config") or {}
            self._saved_settings = {
                "takeover_group_chat": atmo.get("takeover_group_chat", True),
                "debounce_seconds": atmo.get("debounce_seconds", 4.0),
                "private_debounce_seconds": atmo.get("private_debounce_seconds", 2.0),
                "reply_gate_enabled": atmo.get("reply_gate_enabled", True),
                "reply_gate_probability": atmo.get("reply_gate_probability", 80),
                "reply_gate_hourly_limit": atmo.get("reply_gate_hourly_limit", 0),
                "unread_private_reply_enabled": sched.get(
                    "unread_private_reply_enabled", True
                ),
            }
            # Speed up debounce & eliminate random drop flakiness during test run
            self.dashboard.save_settings(
                {
                    "takeover_group_chat": True,
                    "debounce_seconds": 1.0,
                    "private_debounce_seconds": 0.5,
                    "reply_gate_enabled": True,
                    "reply_gate_probability": 100,
                    "reply_gate_hourly_limit": 0,
                    "unread_private_reply_enabled": True,
                }
            )
        except Exception as exc:
            print(f"[warn] snapshot/tune settings failed: {exc}")

        # Clear any stale memory/unread for our mock platform
        try:
            self.dashboard.clear_memory(platform_id=self.platform_id)
        except Exception:
            pass

    def _restore_plugin_state(self) -> None:
        if self.dashboard is None:
            return
        try:
            if self._saved_settings:
                self.dashboard.save_settings(self._saved_settings)
        except Exception:
            pass
        try:
            if self._saved_overview_action:
                self.dashboard.force_state(
                    self.soul_id,
                    action_type=self._saved_overview_action,
                    title=self._saved_overview_title or "",
                )
        except Exception:
            pass
        # Reset test users' proactive flag back to True
        for uid in (self.l1_uid, self.l2_uid, self.l3_uid):
            try:
                self.dashboard.update_user(
                    self.soul_id, str(uid), proactive_enabled=True
                )
            except Exception:
                pass
        try:
            group_umo = f"{self.platform_id}:GroupMessage:{self.group_id}"
            self.dashboard.update_group(
                self.soul_id, group_umo, proactive_enabled=True
            )
        except Exception:
            pass

    async def _set_state(self, state: str, title: str = "") -> None:
        action_map = {
            "RESTING": "SLEEP",
            "SLEEP": "SLEEP",
            "BUSY": "BUSY_TASK",
            "BUSY_TASK": "BUSY_TASK",
            "IDLE": "IDLE_ROAM",
            "IDLE_ROAM": "IDLE_ROAM",
            "SURF": "SURF",
        }
        action_type = action_map[state.upper()]
        if self.dashboard is not None:
            self.dashboard.force_state(
                self.soul_id, action_type=action_type, title=title
            )
            return
        cur = self.client.clear_outbound()
        cmd = f"/onlyyou state {state.upper()}" + (f" {title}" if title else "")
        await self.client.send_private(self.l3_uid, cmd)
        replies = await self.client.wait_replies(
            cursor=cur,
            message_type="private",
            target_id=self.l3_uid,
            timeout=10.0,
            settle_sec=0.5,
        )
        assert replies, f"No response to command {cmd!r}"

    async def _ensure_user_tiers(self) -> None:
        """Seed L1 / L2 / L3 tiers via command or Web API."""
        # Send /onlyyou tier commands as admin so users are definitely created & tiered
        for uid, tier in ((self.l1_uid, 1), (self.l2_uid, 2)):
            cur = self.client.clear_outbound()
            await self.client.send_private(self.l3_uid, f"/onlyyou tier {uid} {tier}")
            await self.client.wait_replies(
                cursor=cur,
                message_type="private",
                target_id=self.l3_uid,
                timeout=10.0,
                settle_sec=0.3,
            )
        if self.dashboard is not None:
            try:
                self.dashboard.update_user(
                    self.soul_id,
                    str(self.l2_uid),
                    tier=2,
                    nickname="小乙",
                    attitude="很熟的老朋友，语气随意带点调侃",
                    proactive_enabled=True,
                )
            except Exception as exc:
                print(f"[warn] update_user L2 attitude failed: {exc}")

    # ------------------------------------------------------------------
    # Test Cases
    # ------------------------------------------------------------------
    async def case_01_handshake_and_commands(self) -> str:
        """Admin /onlyyou status succeeds in both private and group chats."""
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l3_uid, "/onlyyou status")
        priv = await self.client.wait_replies(
            cursor=cur,
            message_type="private",
            target_id=self.l3_uid,
            timeout=12.0,
            settle_sec=0.6,
        )
        priv_text = _join_texts(priv)
        assert priv and ("状态" in priv_text or "时间" in priv_text or "角色" in priv_text), (
            f"Private /onlyyou status failed: {priv_text!r}"
        )

        cur = self.client.clear_outbound()
        await self.client.send_group(
            self.group_id, self.l3_uid, "/onlyyou status", at=[self.bot_uid]
        )
        grp = await self.client.wait_replies(
            cursor=cur,
            message_type="group",
            target_id=self.group_id,
            timeout=12.0,
            settle_sec=0.6,
        )
        grp_text = _join_texts(grp)
        assert grp and ("状态" in grp_text or "时间" in grp_text or "角色" in grp_text), (
            f"Group /onlyyou status failed: {grp_text!r}"
        )
        return f"private={len(priv)} msg(s), group={len(grp)} msg(s)"

    async def case_02_non_admin_command_blocked(self) -> str:
        """Non-admin L1 user invoking /onlyyou status in group gets no status data."""
        await self._set_state("IDLE", "自由摸鱼")
        cur = self.client.clear_outbound()
        await self.client.send_group(
            self.group_id, self.l1_uid, "/onlyyou status", at=[self.bot_uid]
        )
        replies = await self.client.wait_replies(
            cursor=cur,
            message_type="group",
            target_id=self.group_id,
            timeout=4.0,
            settle_sec=0.3,
        )
        text = _join_texts(replies)
        assert "护甲" not in text and "微调配额" not in text, (
            f"Non-admin received admin status output: {text!r}"
        )
        return f"blocked cleanly (reply_count={len(replies)})"

    async def case_03_notice_poke_ignored(self) -> str:
        """Group & private poke notice events produce 0 replies and 0 LLM calls."""
        await self._set_state("IDLE", "闲逛中")
        if self.mock_llm:
            self.mock_llm.reset()
        cur = self.client.clear_outbound()
        await self.client.send_poke(self.l2_uid, group_id=self.group_id)
        await self.client.send_poke(self.l2_uid)
        silent, msgs = await self.client.expect_no_reply(cursor=cur, wait_sec=4.0)
        assert silent, f"Poke notice triggered unexpected replies: {[m.text for m in msgs]}"
        if self.mock_llm:
            reqs = self.mock_llm.requests()
            assert len(reqs) == 0, f"Poke notice triggered {len(reqs)} LLM call(s)"
        return "group+private pokes ignored with 0 replies"

    async def case_04_resting_gate_blocks_l1_l2(self) -> str:
        """RESTING blocks L1/L2 in both private and group with 0 replies & 0 LLM calls."""
        await self._set_state("RESTING", "呼呼大睡")
        if self.mock_llm:
            self.mock_llm.reset()
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l1_uid, "在吗？睡着了吗？")
        await self.client.send_group(
            self.group_id, self.l2_uid, "出来玩呀！", at=[self.bot_uid]
        )
        silent, msgs = await self.client.expect_no_reply(cursor=cur, wait_sec=4.5)
        assert silent, f"RESTING leaked replies: {[m.text for m in msgs]}"
        if self.mock_llm:
            reqs = self.mock_llm.requests()
            assert len(reqs) == 0, f"RESTING invoked LLM {len(reqs)} time(s)"
        return "L1 private + L2 group @ both blocked in RESTING"

    async def case_05_busy_tier_filter(self) -> str:
        """BUSY blocks L1 in private while permitting L2 private reply."""
        await self._set_state("BUSY", "埋头赶稿")
        if self.mock_llm:
            self.mock_llm.reset()

        # L1 should be blocked
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l1_uid, "随便聊聊呀")
        silent, msgs = await self.client.expect_no_reply(
            cursor=cur, message_type="private", target_id=self.l1_uid, wait_sec=4.0
        )
        assert silent, f"BUSY leaked L1 private reply: {[m.text for m in msgs]}"

        # L2 should get a reply
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l2_uid, "忙啥呢？帮我看一眼")
        replies = await self.client.wait_replies(
            cursor=cur,
            message_type="private",
            target_id=self.l2_uid,
            timeout=self.reply_timeout,
            settle_sec=self.settle_sec,
        )
        assert replies, "BUSY blocked L2 private message unexpectedly"
        return f"L1 blocked, L2 replied ({len(replies)} segs: {_join_texts(replies)[:50]})"

    async def case_06_group_at_and_reply_chain(self) -> str:
        """Group @Bot + Reply quote exercises get_group_member_info & get_msg."""
        await self._set_state("IDLE", "群里闲聊")
        if self.mock_llm:
            self.mock_llm.reset()

        # First, L1 posts a topic in group (will be quoted by L2)
        topic_msg_id = await self.client.send_group(
            self.group_id, self.l1_uid, "今晚吃海底捞还是烤肉啊大家？"
        )
        await asyncio.sleep(0.3)

        # L2 replies to L1's message while @-ing the bot
        cur = self.client.clear_outbound()
        await self.client.send_group(
            self.group_id,
            self.l2_uid,
            "你来拍板吧，选一个！",
            at=[self.bot_uid],
            reply_to=topic_msg_id,
        )
        replies = await self.client.wait_replies(
            cursor=cur,
            message_type="group",
            target_id=self.group_id,
            timeout=self.reply_timeout,
            settle_sec=self.settle_sec,
        )
        assert replies, "Bot did not reply to @ + reply quote in group"

        # Verify AstrBot actually called OneBot get_msg and get_group_member_info!
        called_actions = {c["action"] for c in self.client.api_calls}
        assert "get_msg" in called_actions, f"Expected get_msg call, got {called_actions}"
        assert "get_group_member_info" in called_actions, (
            f"Expected get_group_member_info call, got {called_actions}"
        )

        # In CI mode, also inspect Mock OpenAI captured prompt for relation + peer context
        extra = ""
        if self.mock_llm:
            chat_reqs = [r for r in self.mock_llm.requests() if r.get("kind") == "chat"]
            assert chat_reqs, "Expected at least 1 chat LLM request"
            full_prompt = json.dumps(chat_reqs[-1]["messages"], ensure_ascii=False)
            assert "小乙" in full_prompt or "熟人乙" in full_prompt, (
                "Expected L2 speaker info in LLM prompt"
            )
            extra = ", prompt verified"

        return f"replied ({len(replies)} segs), get_msg+get_group_member_info ok{extra}"

    async def case_07_group_non_at_atmosphere_debounce(self) -> str:
        """Multiple rapid non-@ group messages merge via debounce and trigger AtmosphereReader."""
        await self._set_state("IDLE", "刷群聊")
        if self.mock_llm:
            self.mock_llm.reset()

        cur = self.client.clear_outbound()
        # Burst 2 messages within the 1.0s debounce window without @-ing the bot
        await self.client.send_group(
            self.group_id, self.l1_uid, "刚刚那把游戏太离谱了哈哈哈"
        )
        await asyncio.sleep(0.25)
        await self.client.send_group(
            self.group_id, self.l2_uid, "真的笑死，灵魂酱你平时打游戏不？"
        )
        replies = await self.client.wait_replies(
            cursor=cur,
            message_type="group",
            target_id=self.group_id,
            timeout=self.reply_timeout,
            settle_sec=self.settle_sec,
        )
        assert replies, "Expected bot to wake on unmentioned group chat via AtmosphereReader"

        if self.mock_llm:
            reqs = self.mock_llm.requests()
            atmo_reqs = [r for r in reqs if str(r.get("kind", "")).startswith("atmosphere")]
            chat_reqs = [r for r in reqs if r.get("kind") == "chat"]
            assert len(atmo_reqs) == 1, (
                f"Debounce should merge burst into 1 AtmosphereReader call, got {len(atmo_reqs)}"
            )
            assert len(chat_reqs) == 1, (
                f"Expected 1 final chat reply after debounce, got {len(chat_reqs)}"
            )
            return f"debounced 2 msgs -> 1 decision + 1 reply ({len(replies)} segs)"
        return f"woke on non-@ group chat ({len(replies)} segs: {_join_texts(replies)[:50]})"

    async def case_08_group_non_at_ignore_ci_only(self) -> str:
        """When AtmosphereReader returns IGNORE, bot stays silent (CI deterministic)."""
        if self.mock_llm is None:
            return "SKIPPED (requires deterministic mock LLM)"
        await self._set_state("IDLE", "刷群聊")
        self.mock_llm.reset()
        cur = self.client.clear_outbound()
        await self.client.send_group(
            self.group_id, self.l1_uid, "我俩私下对个账单 [MOCK_IGNORE]"
        )
        silent, msgs = await self.client.expect_no_reply(
            cursor=cur, message_type="group", target_id=self.group_id, wait_sec=4.5
        )
        assert silent, f"Expected IGNORE silence, got: {[m.text for m in msgs]}"
        reqs = self.mock_llm.requests()
        assert any(r.get("kind") == "atmosphere_ignore" for r in reqs), (
            f"Expected atmosphere_ignore decision, got {[r.get('kind') for r in reqs]}"
        )
        assert not any(r.get("kind") == "chat" for r in reqs), (
            "Main chat LLM should not run after AtmosphereReader IGNORE"
        )
        return "AtmosphereReader IGNORE -> 0 replies, 0 chat LLM calls"

    async def case_09_unread_flush_and_proactive_toggle(self) -> str:
        """Gate-blocked private message queues unread -> flush delivers proactive msg -> toggle skips."""
        # Step A: Clear unread & put bot in RESTING so L1 message is gate-blocked -> unread
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l3_uid, "/onlyyou unread clear")
        await self.client.wait_replies(
            cursor=cur, message_type="private", target_id=self.l3_uid, timeout=8.0, settle_sec=0.3
        )

        await self._set_state("RESTING", "午睡")
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l1_uid, "醒了记得回我一下，有事找你！")
        silent, _ = await self.client.expect_no_reply(
            cursor=cur, message_type="private", target_id=self.l1_uid, wait_sec=3.0
        )
        assert silent, "Expected RESTING to block L1 private message"

        # Step B: Switch to IDLE and flush unread -> L1 should receive proactive catch-up!
        await self._set_state("IDLE", "刚睡醒")
        cur = self.client.clear_outbound()
        await self.client.send_private(self.l3_uid, "/onlyyou unread flush")
        catchup = await self.client.wait_replies(
            cursor=cur,
            message_type="private",
            target_id=self.l1_uid,
            timeout=self.reply_timeout,
            settle_sec=self.settle_sec,
        )
        assert catchup, "Expected proactive unread catch-up delivered to L1 over OneBot WS"

        # Step C: Disable proactive_enabled for L1 (if Dashboard API available) and verify skip
        toggle_note = ""
        if self.dashboard is not None:
            self.dashboard.update_user(
                self.soul_id, str(self.l1_uid), proactive_enabled=False
            )
            await self._set_state("RESTING", "小憩")
            await self.client.send_private(self.l1_uid, "第二条离线留言")
            await asyncio.sleep(1.5)
            await self._set_state("IDLE", "醒来")
            cur = self.client.clear_outbound()
            await self.client.send_private(self.l3_uid, "/onlyyou unread flush")
            silent_after, leaked = await self.client.expect_no_reply(
                cursor=cur, message_type="private", target_id=self.l1_uid, wait_sec=4.0
            )
            assert silent_after, (
                f"proactive_enabled=false still sent proactive catch-up: {[m.text for m in leaked]}"
            )
            # Re-enable
            self.dashboard.update_user(
                self.soul_id, str(self.l1_uid), proactive_enabled=True
            )
            toggle_note = " + proactive_enabled=false skip verified"

        return f"proactive catch-up delivered ({len(catchup)} segs){toggle_note}"

    async def run_all(self) -> List[CaseResult]:
        self._setup_virtual_world()
        self._prepare_plugin_state()

        cases: List[tuple[str, Callable[[], Awaitable[str]]]] = [
            ("01_handshake_and_commands", self.case_01_handshake_and_commands),
            ("02_non_admin_command_blocked", self.case_02_non_admin_command_blocked),
            ("03_notice_poke_ignored", self.case_03_notice_poke_ignored),
            ("04_resting_gate_blocks_l1_l2", self.case_04_resting_gate_blocks_l1_l2),
            ("05_busy_tier_filter", self.case_05_busy_tier_filter),
            ("06_group_at_and_reply_chain", self.case_06_group_at_and_reply_chain),
            (
                "07_group_non_at_atmosphere_debounce",
                self.case_07_group_non_at_atmosphere_debounce,
            ),
            (
                "08_group_non_at_ignore_ci_only",
                self.case_08_group_non_at_ignore_ci_only,
            ),
            (
                "09_unread_flush_and_proactive_toggle",
                self.case_09_unread_flush_and_proactive_toggle,
            ),
        ]

        results: List[CaseResult] = []
        try:
            await self.client.connect(timeout=15.0)
            # Brief settle after lifecycle connect
            await asyncio.sleep(0.5)
            await self._ensure_user_tiers()

            for name, fn in cases:
                t0 = time.monotonic()
                try:
                    detail = await fn()
                    skipped = detail.startswith("SKIPPED")
                    res = CaseResult(
                        name=name,
                        passed=True,
                        duration=time.monotonic() - t0,
                        detail=detail,
                        skipped=skipped,
                    )
                except Exception as exc:
                    res = CaseResult(
                        name=name,
                        passed=False,
                        duration=time.monotonic() - t0,
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                results.append(res)
                tag = "SKIP" if res.skipped else ("PASS" if res.passed else "FAIL")
                print(
                    f"[{tag}] {res.name} ({res.duration:.2f}s) - {res.detail}",
                    flush=True,
                )
        finally:
            await self.client.close()
            self._restore_plugin_state()
        return results


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="OnlyYou OneBot v11 E2E Test Suite")
    p.add_argument("--mode", choices=("ci", "live"), default="live")
    p.add_argument("--ws-url", default=os.environ.get("ONEBOT_WS_URL", "ws://127.0.0.1:16198/ws"))
    p.add_argument("--ws-token", default=os.environ.get("ONEBOT_WS_TOKEN", ""))
    p.add_argument("--bot-uid", type=int, default=int(os.environ.get("ONEBOT_BOT_UID", "3999900001")))
    p.add_argument("--platform-id", default=os.environ.get("ONEBOT_PLATFORM_ID", "mock_onebot"))
    p.add_argument("--soul-id", default=os.environ.get("ONEBOT_SOUL_ID", "default_soul"))
    p.add_argument("--admin-uid", type=int, default=int(os.environ.get("ONEBOT_ADMIN_UID", "990003")))
    p.add_argument("--group-id", type=int, default=int(os.environ.get("ONEBOT_GROUP_ID", "9900001")))
    p.add_argument("--dashboard-url", default=os.environ.get("ASTRBOT_DASHBOARD_URL", ""))
    p.add_argument("--dashboard-user", default=os.environ.get("ASTRBOT_DASHBOARD_USERNAME", "astrbot"))
    p.add_argument("--dashboard-pass", default=os.environ.get("ASTRBOT_DASHBOARD_PASSWORD", "astrbot"))
    p.add_argument("--mock-llm-url", default=os.environ.get("MOCK_LLM_URL", ""))
    p.add_argument("--reply-timeout", type=float, default=25.0)
    p.add_argument("--settle-sec", type=float, default=-1.0)
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    settle_sec = args.settle_sec if args.settle_sec >= 0 else (4.2 if args.mode == "live" else 1.2)
    dashboard = (
        DashboardClient(
            args.dashboard_url,
            username=args.dashboard_user,
            password=args.dashboard_pass,
        )
        if args.dashboard_url
        else None
    )
    mock_llm = MockLLMInspector(args.mock_llm_url) if args.mock_llm_url else None

    runner = OnlyYouOneBotE2ERunner(
        mode=args.mode,
        ws_url=args.ws_url,
        ws_token=args.ws_token,
        bot_uid=args.bot_uid,
        platform_id=args.platform_id,
        soul_id=args.soul_id,
        admin_uid=args.admin_uid,
        group_id=args.group_id,
        dashboard=dashboard,
        mock_llm=mock_llm,
        reply_timeout=args.reply_timeout,
        settle_sec=settle_sec,
    )
    results = asyncio.run(runner.run_all())
    failed = [r for r in results if not r.passed]
    passed = [r for r in results if r.passed and not r.skipped]
    skipped = [r for r in results if r.skipped]
    print(
        f"\nSummary: {len(passed)} passed, {len(skipped)} skipped, {len(failed)} failed.",
        flush=True,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
