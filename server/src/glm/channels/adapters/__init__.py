"""Each public module exports kind and build(Account), discovered without a registry edit."""

from glm.channels.settings import Account
from glm.channels.types import Channel
from glm.discovery import modules


def build(account: Account) -> Channel:
    for module in modules(__name__):
        if getattr(module, "kind", None) == account.channel:
            return module.build(account)
    raise ValueError("Unknown channel adapter")
