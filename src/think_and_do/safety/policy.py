"""Confirmation policy and defense-in-depth safety gate for desktop actions."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from think_and_do.config import SafetyConfig
from think_and_do.protocol import ErrorCode
from think_and_do.safety.rules import (
    check_hard_deny,
    check_overlay_text,
    strip_links_to_plain_text,
    validate_launch_target,
)
from think_and_do.safety.typed_buffer import LINE_BREAK_RE, TypedLineBuffer

_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "alt_l": "alt",
    "alt_r": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "meta": "alt",
    "shift_l": "shift",
    "shift_r": "shift",
    "lshift": "shift",
    "rshift": "shift",
    "super_l": "super",
    "super_r": "super",
    "win": "super",
    "logo": "super",
    "mod4": "super",
    "enter": "return",
    "kp_enter": "return",
    "bksp": "backspace",
    "del": "delete",
    "esc": "escape",
}
_MODIFIERS = frozenset({"ctrl", "alt", "shift", "super"})

_RISKY_KEYWORD_RE = re.compile(
    r"(?i)\b(?:send|delete|remove|pay|buy|purchase|publish|transfer|uninstall|"
    r"password|passwd|secret|token|enviar|apagar|excluir|pagar|comprar|"
    r"publicar|transferir|desinstalar|senha)\b"
)


class RiskDecision(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class SafetyVerdict:
    decision: RiskDecision
    category: str = ""
    reason: str = ""
    error_code: ErrorCode | None = None
    sanitized_text: str | None = None

    @property
    def allowed(self) -> bool:
        return self.decision is RiskDecision.ALLOW


def normalize_key_chord(keys: Sequence[str]) -> tuple[frozenset[str], frozenset[str]]:
    """Split a chord into `(modifiers, non_modifiers)` with canonical lowercase names."""
    mods: set[str] = set()
    non_mods: set[str] = set()
    for raw in keys:
        norm = raw.strip().lower()
        norm = _KEY_ALIASES.get(norm, norm)
        if norm in _MODIFIERS:
            mods.add(norm)
        elif norm:
            non_mods.add(norm)
    return frozenset(mods), frozenset(non_mods)


def _is_close_or_quit_chord(mods: frozenset[str], keys: frozenset[str]) -> bool:
    if "ctrl" in mods and ("w" in keys or "q" in keys or "f4" in keys):
        return True
    return "alt" in mods and "f4" in keys


def _is_return_chord(mods: frozenset[str], keys: frozenset[str]) -> bool:
    if "return" in keys and not (mods & {"ctrl", "alt", "super"}):
        return True
    return mods == frozenset({"ctrl"}) and keys in (frozenset({"m"}), frozenset({"j"}))


class SafetyPolicy:
    """Evaluates desktop actions against hard-deny, split-typing, and confirmation policies."""

    def __init__(
        self,
        *,
        confirmations: bool = False,
        confirm_close_quit: bool | None = None,
    ) -> None:
        self.confirmations = bool(confirmations)
        # Per build plan: defaults to `confirmations` unless explicitly specified.
        self.confirm_close_quit = (
            self.confirmations if confirm_close_quit is None else bool(confirm_close_quit)
        )
        self.typed_buffer = TypedLineBuffer()

    @classmethod
    def from_config(cls, cfg: SafetyConfig) -> SafetyPolicy:
        return cls(
            confirmations=cfg.confirmations,
            confirm_close_quit=cfg.confirm_close_quit,
        )

    def reset_typed_buffer(self) -> None:
        self.typed_buffer.clear()

    def _evaluate_line(self, line: str, *, overflowed: bool) -> SafetyVerdict:
        match = check_hard_deny(line)
        if match.blocked:
            return SafetyVerdict(
                decision=RiskDecision.DENY,
                category=match.category,
                reason=match.reason,
                error_code=ErrorCode.SAFETY_BLOCKED,
            )
        if match.self_launch and self.confirmations:
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="self_launch",
                reason="confirm launching another Think and Do process",
            )
        if overflowed and self.confirmations:
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="typed_buffer_overflow",
                reason="confirm submitting long line exceeding buffer cap",
            )
        if self.confirmations and _RISKY_KEYWORD_RE.search(line):
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="risky_keyword",
                reason="confirm typing line containing sensitive action keyword",
            )
        return SafetyVerdict(decision=RiskDecision.ALLOW)

    def check_typed_text(self, text: str, *, commit: bool = True) -> SafetyVerdict:
        """Check `type_text`, including accumulated prefix from prior split-typing chunks."""
        has_newline = bool(LINE_BREAK_RE.search(text))
        completed, trailing, trailing_overflowed = self.typed_buffer.simulate_text(text)

        for line, overflowed in completed:
            verdict = self._evaluate_line(line, overflowed=overflowed)
            if verdict.decision is RiskDecision.DENY:
                return verdict

        # Also inspect the trailing (not yet submitted) chunk for hard-deny / self-launch.
        trail_match = check_hard_deny(trailing, partial=True)
        if trail_match.blocked:
            return SafetyVerdict(
                decision=RiskDecision.DENY,
                category=trail_match.category,
                reason=trail_match.reason,
                error_code=ErrorCode.SAFETY_BLOCKED,
            )
        if trail_match.self_launch and self.confirmations:
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="self_launch",
                reason="confirm launching another Think and Do process",
            )

        if has_newline and self.confirmations:
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="multiline_text",
                reason="confirm multi-line text containing newline",
            )

        for line, overflowed in completed:
            verdict = self._evaluate_line(line, overflowed=overflowed)
            if verdict.decision is not RiskDecision.ALLOW:
                return verdict

        if self.confirmations and (
            (trailing_overflowed and has_newline) or _RISKY_KEYWORD_RE.search(text)
        ):
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="risky_keyword",
                reason="confirm typing sensitive action keyword",
            )

        if commit:
            self.typed_buffer.push_text(text)
        return SafetyVerdict(decision=RiskDecision.ALLOW)

    def check_key_chord(self, keys: Sequence[str], *, commit: bool = True) -> SafetyVerdict:
        mods, non_mods = normalize_key_chord(keys)

        if _is_close_or_quit_chord(mods, non_mods) and self.confirm_close_quit:
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="close_or_quit",
                reason="confirm closing window/tab or quitting application",
            )

        if (
            mods == frozenset({"shift"})
            and non_mods == frozenset({"delete"})
            and self.confirmations
        ):
            return SafetyVerdict(
                decision=RiskDecision.CONFIRM,
                category="permanent_delete",
                reason="confirm permanent delete shortcut",
            )

        is_send_chord = (
            (mods == frozenset({"ctrl"}) and non_mods == frozenset({"return"}))
            or (mods == frozenset({"alt"}) and non_mods == frozenset({"s"}))
        )
        if is_send_chord:
            line, overflowed = self.typed_buffer.peek()
            hard = check_hard_deny(line)
            if hard.blocked:
                return SafetyVerdict(
                    decision=RiskDecision.DENY,
                    category=hard.category,
                    reason=hard.reason,
                    error_code=ErrorCode.SAFETY_BLOCKED,
                )
            if self.confirmations:
                return SafetyVerdict(
                    decision=RiskDecision.CONFIRM,
                    category="send_or_submit",
                    reason="confirm send/submit keyboard shortcut",
                )
            if commit:
                self.typed_buffer.clear()
            return SafetyVerdict(decision=RiskDecision.ALLOW)

        if not mods and non_mods == frozenset({"backspace"}):
            if commit:
                self.typed_buffer.backspace(1)
            return SafetyVerdict(decision=RiskDecision.ALLOW)

        if _is_return_chord(mods, non_mods):
            line, overflowed = self.typed_buffer.peek()
            verdict = self._evaluate_line(line, overflowed=overflowed)
            if verdict.decision is RiskDecision.DENY:
                if commit:
                    self.typed_buffer.clear()
                return verdict
            if verdict.decision is RiskDecision.CONFIRM:
                return verdict
            if commit:
                self.typed_buffer.flush_return()
            return SafetyVerdict(decision=RiskDecision.ALLOW)

        # Ctrl+C interrupts/resets the current terminal line.
        if commit and mods == frozenset({"ctrl"}) and non_mods == frozenset({"c"}):
            self.typed_buffer.clear()

        return SafetyVerdict(decision=RiskDecision.ALLOW)

    def check_launch_target(self, target: str) -> SafetyVerdict:
        match = validate_launch_target(target)
        if match.blocked:
            return SafetyVerdict(
                decision=RiskDecision.DENY,
                category=match.category,
                reason=match.reason,
                error_code=ErrorCode.SAFETY_BLOCKED,
            )
        return SafetyVerdict(decision=RiskDecision.ALLOW)

    def check_overlay(self, text: str) -> SafetyVerdict:
        plain = strip_links_to_plain_text(text)
        match = check_overlay_text(plain)
        if match.blocked:
            return SafetyVerdict(
                decision=RiskDecision.DENY,
                category=match.category,
                reason=match.reason,
                error_code=ErrorCode.SAFETY_BLOCKED,
            )
        return SafetyVerdict(decision=RiskDecision.ALLOW, sanitized_text=plain)

    def check_step(
        self,
        kind: str,
        args: Mapping[str, Any],
        *,
        commit: bool = True,
    ) -> SafetyVerdict:
        """Dispatch a `tad.ipc/1` action step to the matching safety rule."""
        if kind == "type_text":
            return self.check_typed_text(str(args.get("text", "")), commit=commit)
        if kind == "key_chord":
            raw_keys = args.get("keys", ())
            if not isinstance(raw_keys, Sequence) or isinstance(raw_keys, str):
                return SafetyVerdict(
                    decision=RiskDecision.DENY,
                    category="invalid_payload",
                    reason="key_chord keys must be a list",
                    error_code=ErrorCode.INVALID_PAYLOAD,
                )
            return self.check_key_chord(raw_keys, commit=commit)
        if kind == "launch_target":
            return self.check_launch_target(str(args.get("target", "")))
        return SafetyVerdict(decision=RiskDecision.ALLOW)


__all__ = ["RiskDecision", "SafetyPolicy", "SafetyVerdict", "normalize_key_chord"]
