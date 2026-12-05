"""CI & local Docker bootstrap helper for containerized AstrBot + OnlyYou E2E tests.

Subcommands:
- ``init-data``: Creates a clean AstrBot ``data/`` directory pre-configured with:
  * An isolated ``aiocqhttp`` Reverse WebSocket instance (``mock_onebot``)
  * An OpenAI-compatible provider pointing at MockOpenAIServer (or a real LLM)
  * Pre-hashed PBKDF2 Dashboard credentials (no first-run password prompt)
  * ``plugin_data/astrbot_plugin_only_you/souls/default_soul.json`` bound to
    ``mock_onebot`` and configured to use the test provider
- ``wait-ready``: Polls AstrBot Dashboard + OnlyYou Plugin Web API + Reverse WS
  TCP port until the stack is completely initialized and ready for E2E tests.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict

from .dashboard_client import DashboardClient


def _hash_pbkdf2(raw_password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        raw_password.encode("utf-8"),
        bytes.fromhex(salt),
        600_000,
    ).hex()
    return f"pbkdf2_sha256$600000${salt}${digest}"


def _hash_md5(raw_password: str) -> str:
    return hashlib.md5(raw_password.encode("utf-8")).hexdigest()


def init_astrbot_data(
    *,
    data_dir: Path,
    platform_id: str,
    ws_port: int,
    ws_token: str,
    dashboard_port: int,
    dashboard_user: str,
    dashboard_pass: str,
    admin_uid: str,
    llm_api_base: str,
    llm_api_key: str,
    llm_model: str,
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)

    cmd_config: Dict[str, Any] = {
        "config_version": 5,
        "admins_id": [str(admin_uid), dashboard_user],
        "platform": [
            {
                "id": platform_id,
                "type": "aiocqhttp",
                "enable": True,
                "ws_reverse_host": "0.0.0.0",
                "ws_reverse_port": int(ws_port),
                "ws_reverse_token": ws_token,
            }
        ],
        "provider_sources": [
            {
                "id": "mock_openai",
                "provider": "openai",
                "type": "openai_chat_completion",
                "provider_type": "chat_completion",
                "key": [llm_api_key],
                "api_base": llm_api_base,
                "timeout": 30,
                "proxy": "",
                "custom_headers": {},
                "enable": True,
            }
        ],
        "provider": [
            {
                "id": f"mock_openai/{llm_model}",
                "enable": True,
                "provider_source_id": "mock_openai",
                "model": llm_model,
                "modalities": ["text", "image", "tool_use"],
                "custom_extra_body": {},
            }
        ],
        "provider_settings": {
            "enable": True,
            "provider_pool": ["*"],
            "wake_prefix": "",
            "web_search": False,
            "streaming_response": False,
            "identifier": True,
            "datetime_system_prompt": True,
            "reachability_check": False,
        },
        "platform_settings": {
            "unique_session": False,
            "enable_id_white_list": False,
            "no_permission_reply": False,
            "friend_message_needs_wake_prefix": False,
            "segmented_reply": {
                "enable": False,
                "only_llm_result": True,
            },
        },
        "dashboard": {
            "enable": True,
            "username": dashboard_user,
            "password": _hash_md5(dashboard_pass),
            "pbkdf2_password": _hash_pbkdf2(dashboard_pass),
            "password_storage_upgraded": True,
            "password_change_required": False,
            "jwt_secret": secrets.token_hex(32),
            "host": "0.0.0.0",
            "port": int(dashboard_port),
            "disable_access_log": True,
            "auth_rate_limit": {
                "enable": False,
                "average_interval": 1.0,
                "max_burst": 30,
            },
        },
    }

    (data_dir / "cmd_config.json").write_text(
        json.dumps(cmd_config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Pre-seed default_soul.json bound to mock_onebot and wired to mock_openai
    souls_dir = data_dir / "plugin_data" / "astrbot_plugin_only_you" / "souls"
    souls_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    default_soul: Dict[str, Any] = {
        "soul_id": "default_soul",
        "name": "灵魂酱",
        "archetype": "活泼机灵的群聊测试助手",
        "speaking_style": "自然口语化、简短直接",
        "bound_platforms": [platform_id],
        "model_config": {
            "main": {
                "inherit": False,
                "inherit_from": "",
                "source_id": "mock_openai",
                "model": llm_model,
            },
            "dialogue": {
                "inherit": True,
                "inherit_from": "main",
                "source_id": "",
                "model": "",
            },
            "decision": {
                "inherit": True,
                "inherit_from": "main",
                "source_id": "",
                "model": "",
                "mode": "chat",
                "threshold": 0.5,
                "endpoint": "",
            },
            "vision": {
                "inherit": True,
                "inherit_from": "main",
                "source_id": "",
                "model": "",
            },
            "tts": {
                "mode": "off",
                "source_id": "",
                "model": "",
                "voice": "",
                "provider_id": "",
                "probability": 1.0,
                "scope": "private",
                "dual_output": False,
            },
        },
        "settings": {},
        "updated_at": now,
        "revision": 1,
    }
    (souls_dir / "default_soul.json").write_text(
        json.dumps(default_soul, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[ci_bootstrap] Initialized AstrBot data dir at {data_dir}", flush=True)


def _tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, int(port))) == 0
    finally:
        s.close()


def wait_ready(
    *,
    dashboard_url: str,
    dashboard_user: str,
    dashboard_pass: str,
    ws_host: str,
    ws_port: int,
    timeout: float,
) -> int:
    deadline = time.monotonic() + timeout
    client = DashboardClient(
        dashboard_url, username=dashboard_user, password=dashboard_pass, timeout=5.0
    )
    last_err = ""
    while time.monotonic() < deadline:
        ws_ok = _tcp_open(ws_host, ws_port, timeout=1.0)
        if not ws_ok:
            last_err = f"OneBot Reverse WS port {ws_host}:{ws_port} not open yet"
            time.sleep(2.0)
            continue
        try:
            client.login()
            summary = client.plugin_get("init_summary")
            if isinstance(summary, dict) and summary.get("souls") is not None:
                print(
                    f"[ci_bootstrap] AstrBot + OnlyYou ready (souls={len(summary.get('souls') or [])})",
                    flush=True,
                )
                return 0
            last_err = f"Unexpected init_summary payload: {summary}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(2.0)

    print(f"[ci_bootstrap] Timed out waiting for AstrBot readiness: {last_err}", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="AstrBot CI bootstrap helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-data")
    p_init.add_argument("--data-dir", required=True)
    p_init.add_argument("--platform-id", default="mock_onebot")
    p_init.add_argument("--ws-port", type=int, default=6198)
    p_init.add_argument("--ws-token", default="ci-mock-onebot-token")
    p_init.add_argument("--dashboard-port", type=int, default=6185)
    p_init.add_argument("--dashboard-user", default="astrbot")
    p_init.add_argument("--dashboard-pass", default="CiTestPass123")
    p_init.add_argument("--admin-uid", default="990003")
    p_init.add_argument("--llm-api-base", default="http://127.0.0.1:18080/v1")
    p_init.add_argument("--llm-api-key", default="mock-ci-key")
    p_init.add_argument("--llm-model", default="mock-chat")

    p_wait = sub.add_parser("wait-ready")
    p_wait.add_argument("--dashboard-url", default="http://127.0.0.1:6185")
    p_wait.add_argument("--dashboard-user", default="astrbot")
    p_wait.add_argument("--dashboard-pass", default="CiTestPass123")
    p_wait.add_argument("--ws-host", default="127.0.0.1")
    p_wait.add_argument("--ws-port", type=int, default=6198)
    p_wait.add_argument("--timeout", type=float, default=120.0)

    args = parser.parse_args()
    if args.cmd == "init-data":
        init_astrbot_data(
            data_dir=Path(args.data_dir),
            platform_id=args.platform_id,
            ws_port=args.ws_port,
            ws_token=args.ws_token,
            dashboard_port=args.dashboard_port,
            dashboard_user=args.dashboard_user,
            dashboard_pass=args.dashboard_pass,
            admin_uid=args.admin_uid,
            llm_api_base=args.llm_api_base,
            llm_api_key=args.llm_api_key,
            llm_model=args.llm_model,
        )
        return 0
    if args.cmd == "wait-ready":
        return wait_ready(
            dashboard_url=args.dashboard_url,
            dashboard_user=args.dashboard_user,
            dashboard_pass=args.dashboard_pass,
            ws_host=args.ws_host,
            ws_port=args.ws_port,
            timeout=args.timeout,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
