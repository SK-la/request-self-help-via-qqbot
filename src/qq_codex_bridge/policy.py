"""Who may append, view, or approve. Approval is an identity check, not a phrase in the ticket text."""

from __future__ import annotations

from qq_codex_bridge.models import Ticket


def owner_is_configured(owner_openid: str) -> bool:
    value = owner_openid.strip()
    if not value or value == "YOUR_OWNER_OPENID":
        return False
    return True


def is_owner(sender_openid: str, owner_openid: str) -> bool:
    return owner_is_configured(owner_openid) and sender_openid == owner_openid


def can_append(sender_openid: str, ticket: Ticket, owner_openid: str) -> bool:
    return sender_openid == ticket.submitter_openid or is_owner(sender_openid, owner_openid)


def can_view(sender_openid: str, ticket: Ticket, owner_openid: str) -> bool:
    return can_append(sender_openid, ticket, owner_openid)


def can_approve(sender_openid: str, owner_openid: str) -> bool:
    return is_owner(sender_openid, owner_openid)
