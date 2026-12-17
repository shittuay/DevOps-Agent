"""Prompt context and sandbox flag from a user's preferences, for the developer APIs.

Sandbox is independent of Learning mode: a user with Sandbox on must get simulated
tool results on every entry point, or a call they believe is practice changes their
real account. The web chat routes in app.py apply the same rule inline.
"""
from typing import Optional, Tuple


def agent_preferences(prefs) -> Tuple[Optional[str], bool]:
    """Return (preferences_context, sandbox_active) for a UserPreferences row (or None)."""
    if not prefs:
        return None, False
    from app import LEARNING_MODE_CONTEXT, SANDBOX_MODE_ADDENDUM

    context = prefs.get_context_for_prompt()
    if prefs.learning_mode:
        context = (context or '') + '\n\n' + LEARNING_MODE_CONTEXT
    sandbox_active = bool(prefs.sandbox_mode)
    if sandbox_active:
        context = (context or '') + '\n' + SANDBOX_MODE_ADDENDUM
    return context, sandbox_active
