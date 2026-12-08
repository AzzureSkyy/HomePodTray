"""Dialog helpers (thin wrappers over the dark, Mac-styled dialogs in ui.py)."""

from __future__ import annotations

from typing import Optional

from . import ui


def ask_text(title: str, prompt: str, secret: bool = False) -> Optional[str]:
    return ui.ask_text(title, prompt, secret)


def show_info(title: str, message: str) -> None:
    ui.show_info(title, message)


def show_error(title: str, message: str) -> None:
    ui.show_error(title, message)


def ask_yes_no(title: str, message: str) -> bool:
    return ui.ask_yes_no(title, message)

