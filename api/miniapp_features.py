"""Переключатель нового сценария Mini App."""
import os


def search_flow() -> bool:
    return os.getenv("MINIAPP_SEARCH_FLOW", "").strip().lower() in {"1", "true", "yes"}


def free_mode() -> bool:
    return search_flow() and os.getenv("MINIAPP_FREE_MODE", "").strip().lower() in {"1", "true", "yes"}


def messenger_enabled() -> bool:
    return os.getenv("MINIAPP_HIDE_MESSENGER", "").strip().lower() not in {"1", "true", "yes"}
