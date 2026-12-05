"""Pure-stdlib OneBot v11 mock client, mock OpenAI server, and E2E test suite for OnlyYou."""

from .client import MockOneBotClient, OutboundMessage, VirtualGroup, VirtualUser
from .dashboard_client import DashboardClient

__all__ = [
    "DashboardClient",
    "MockOneBotClient",
    "OutboundMessage",
    "VirtualGroup",
    "VirtualUser",
]
