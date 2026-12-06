"""Every action type by name, and the command for a plan item."""
from __future__ import annotations

from actions.base import Action
from actions.move_time import MoveTime
from actions.price_list import AssignPriceList
from actions.quota import SetQuota
from core.errors import StalePlan

ACTIONS: dict[str, type[Action]] = {a.name: a for a in (AssignPriceList, SetQuota, MoveTime)}


def command_for(item: dict, reason: str) -> Action:
    action = ACTIONS.get(item["action_type"])
    if action is None:
        raise StalePlan(f"unsupported action_type {item['action_type']!r}")
    return action.from_item(item, reason)

