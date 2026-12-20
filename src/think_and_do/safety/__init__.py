"""Defense-in-depth safety package for Think and Do."""

from think_and_do.safety.lock import (
    DEFAULT_LOCK_REL,
    ActorLock,
    ActorLockError,
    default_acting_lock_path,
)
from think_and_do.safety.policy import (
    RiskDecision,
    SafetyPolicy,
    SafetyVerdict,
    normalize_key_chord,
)
from think_and_do.safety.rules import (
    RuleMatch,
    check_hard_deny,
    check_overlay_text,
    decode_ansi_c_quotes,
    normalize_shell_text,
    split_terminal_lines,
    strip_links_to_plain_text,
    validate_launch_target,
)
from think_and_do.safety.typed_buffer import TYPED_LINE_CAP, TypedLineBuffer

__all__ = [
    "ActorLock",
    "ActorLockError",
    "DEFAULT_LOCK_REL",
    "RiskDecision",
    "RuleMatch",
    "SafetyPolicy",
    "SafetyVerdict",
    "TYPED_LINE_CAP",
    "TypedLineBuffer",
    "check_hard_deny",
    "check_overlay_text",
    "decode_ansi_c_quotes",
    "default_acting_lock_path",
    "normalize_key_chord",
    "normalize_shell_text",
    "split_terminal_lines",
    "strip_links_to_plain_text",
    "validate_launch_target",
]
