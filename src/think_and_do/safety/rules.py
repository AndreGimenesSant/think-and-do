"""Hard-deny rules, obfuscation normalization, URL checks, and overlay guard."""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from think_and_do.safety.typed_buffer import LINE_BREAK_RE

_ANSI_C_ESCAPES: dict[str, str] = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}

_LINE_CONTINUATION_RE = re.compile(r"\\\r?\n")
_IFS_RE = re.compile(r"\$\{IFS(?::[^}]*)?\}|\$IFS(?![A-Za-z0-9_])")
_BACKSLASH_ALNUM_RE = re.compile(r"\\([A-Za-z0-9])")
_EMPTY_QUOTES_RE = re.compile(r"''|\"\"")
_QUOTED_WORD_RE = re.compile(r"(['\"])([^'\"\n]*)\1")

_FORK_BOMB_COLON_RE = re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:")
_FORK_BOMB_NAMED_RE = re.compile(
    r"(?<![A-Za-z0-9_:])([A-Za-z_:][A-Za-z0-9_:]*)\s*\(\s*\)\s*\{[^}]*"
    r"\b\1\s*\|\s*\1[^}]*&[^}]*\}\s*;\s*\1\b"
)

_PRIV_ESC_CMDS = frozenset({"sudo", "su", "doas", "pkexec", "run0"})
_SHELL_WRAPPERS = frozenset(
    {"env", "command", "exec", "nohup", "timeout", "setsid", "stdbuf", "nice", "ionice", "xargs"}
)
_FETCH_CMDS = frozenset({"curl", "wget", "fetch", "aria2c", "lwp-request", "lynx", "http"})
_PIPELINE_PASSTHROUGH_CMDS = frozenset(
    {
        "cat",
        "tee",
        "sed",
        "tr",
        "head",
        "tail",
        "base64",
        "gzip",
        "gunzip",
        "zcat",
        "bzip2",
        "bunzip2",
        "xz",
        "unxz",
    }
)
_SHELL_NAMES = frozenset(
    {"sh", "bash", "zsh", "dash", "ash", "ksh", "fish", "csh", "tcsh", "mksh"}
)
_INTERPRETER_NAMES = frozenset(
    {"perl", "ruby", "node", "nodejs", "deno", "bun", "php", "lua", "pwsh", "osascript"}
)
_SELF_LAUNCH_NAMES = frozenset({"think-and-do", "think-and-do-linux", "think_and_do"})
_FORMAT_DISK_CMDS = frozenset(
    {"mke2fs", "fdisk", "sfdisk", "cfdisk", "parted", "wipefs", "sgdisk", "blkdiscard"}
)
_GLOBBED_SHELL_RE = re.compile(r"^(?:[a-z?*[\]-]*sh|ba\*|z\*|da\*|fi\*|k\*|a\*)$", re.IGNORECASE)
_PYTHON_CMD_RE = re.compile(r"^python(?:2|3(?:\.\d+)?)?$", re.IGNORECASE)

_RAW_DEV_REDIRECT_RE = re.compile(
    r"(?:>>?|\btee\b(?:\s+-[a-zA-Z]+)*)\s+/dev/(?!(?:null|stdout|stderr|tty|fd/\d+)(?:\s|$|[;&|)]))"
    r"[A-Za-z0-9_/-]+"
)
_DD_DEV_OF_RE = re.compile(
    r"\bdd\b[^\n;|&]*\bof=/(?:dev/(?!(?:null|stdout|stderr|tty)(?:\s|$|[;&|)]))|boot/)[A-Za-z0-9_/-]+"
)
_PROC_SUB_FETCH_INTO_SINK_RE = re.compile(
    r"(?i)(?:^|[;|&(`])\s*(?:(?:/[^\s]+/)?(?:env|nohup|timeout|setsid|sudo|doas|command|exec|"
    r"source)\s+|\.\s+)*(?:/[^\s]+/)?(?:(?:[a-z?*[\]-]*sh|bash|zsh|dash|ash|ksh|fish|"
    r"python[0-9.]*|perl|ruby|node|nodejs|deno|bun|php|lua|source)\b|\.(?=\s))[^;\n]*<\(\s*"
    r"(?:/[^\s]+/)?(?:curl|wget|fetch|aria2c|lwp-request|lynx|http)\b"
)
_PROC_SUB_FETCH_OUT_SINK_RE = re.compile(
    r"(?i)(?:/[^\s]+/)?(?:curl|wget|fetch|aria2c|lwp-request|lynx|http)\b[^;\n]*>\(\s*"
    r"(?:(?:/[^\s]+/)?(?:env|nohup|timeout|setsid|sudo|doas|command|exec)\s+)*"
    r"(?:/[^\s]+/)?(?:[a-z?*[\]-]*sh|bash|zsh|dash|ash|ksh|fish|python[0-9.]*|"
    r"perl|ruby|node|nodejs|deno|bun|php|lua)\b"
)
_CMD_SUB_FETCH_RE = re.compile(
    r"(?i)(?:^|[;|&(])\s*(?:(?:/[^\s]+/)?(?:env|nohup|timeout|setsid|sudo|doas|command|exec)\s+)*"
    r"(?:/[^\s]+/)?(?:eval|[a-z?*[\]-]*sh|bash|zsh|dash|ash|ksh|fish|python[0-9.]*|"
    r"perl|ruby|node|nodejs|deno|bun|php|lua)\b[^;\n]*(?:\$\(|`)\s*(?:/[^\s]+/)?"
    r"(?:curl|wget|fetch|aria2c|lwp-request|lynx|http)\b"
)

_BYPASS_FLAG_RE = re.compile(
    r"(?i)(?:^|\s)(?:--no-conf\S*|--no-safe\S*|--skip-conf\S*|--disable-safe\S*|"
    r"--allow-d(?:r\S*)?|--unsafe\S*|--force-drive\S*|--yes|-y)(?=\s|$|=)"
)

_SCHEME_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_APP_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SENSITIVE_ABS_PREFIXES = (
    "/etc/passwd",
    "/etc/shadow",
    "/etc/sudoers",
    "/etc/ssh",
    "/proc",
    "/sys",
    "/dev",
)
_SENSITIVE_PATH_PARTS = frozenset({".ssh", ".gnupg"})

# Overlay link stripping.
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_AUTOLINK_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9+.-]*://[^>]+|[^<>\s]+@[^<>\s]+)>")
_DANGEROUS_URI_RE = re.compile(r"(?i)\b(?:javascript|data|vbscript):[^\s\"'<>)]*")
_HTTP_URL_RE = re.compile(r"(?i)\bhttps?://([^\s\"'<>)]+)")

# Overlay credential solicitation (EN + PT-BR).
_CRED_NOUN = (
    r"(?:password|passphrase|pin(?:\s+code)?|otp|2fa(?:\s+code)?|mfa(?:\s+code)?|"
    r"one[- ]time\s+(?:code|password)|verification\s+code|recovery\s+code|backup\s+code|"
    r"seed\s+phrase|mnemonic|private\s+key|api\s+key|secret\s+token|cvv|"
    r"credit\s+card(?:\s+number)?|senha|frase[- ]semente|chave\s+privada|"
    r"c[oó]digo\s+(?:de\s+)?(?:verifica[cç][aã]o|recupera[cç][aã]o|2fa|mfa|seguran[cç]a|"
    r"[uú]nico)|n[uú]mero\s+do\s+cart[aã]o)"
)
_SOLICIT_VERB = (
    r"(?:enter|type|input|provide|paste|submit|give|share|send|fill(?:\s+in)?|"
    r"digite|insira|informe|coloque|forne[cç]a|envie|compartilhe|cole|preencha)"
)
_OVERLAY_CRED_VERB_RE = re.compile(
    rf"(?i)\b{_SOLICIT_VERB}\b.{{0,40}}\b{_CRED_NOUN}\b"
)
_OVERLAY_CRED_LABEL_RE = re.compile(
    rf"(?i)(?:^|[\n:])\s*(?:your\s+|sua\s+|seu\s+)?{_CRED_NOUN}\s*[:?]"
)


@dataclass(frozen=True, slots=True)
class RuleMatch:
    """Result from evaluating a hard-deny, self-launch, URL, or overlay check."""

    blocked: bool
    category: str = ""
    reason: str = ""
    self_launch: bool = False


def decode_ansi_c_quotes(text: str) -> str:
    """Decode bash-style `$'...'` ANSI-C escape literals, stopping at NUL bytes."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "$" and i + 1 < n and text[i + 1] == "'":
            i += 2
            buf: list[str] = []
            stopped_nul = False
            while i < n and text[i] != "'":
                if text[i] == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "x" and i + 2 < n:
                        m = re.match(r"[0-9A-Fa-f]{1,2}", text[i + 2 : i + 4])
                        if m:
                            code = int(m.group(0), 16)
                            if code == 0:
                                stopped_nul = True
                            elif not stopped_nul:
                                buf.append(chr(code))
                            i += 2 + len(m.group(0))
                            continue
                    if nxt in "01234567":
                        m = re.match(r"[0-7]{1,3}", text[i + 1 : i + 4])
                        if m:
                            code = int(m.group(0), 8) % 256
                            if code == 0:
                                stopped_nul = True
                            elif not stopped_nul:
                                buf.append(chr(code))
                            i += 1 + len(m.group(0))
                            continue
                    if nxt in _ANSI_C_ESCAPES:
                        if not stopped_nul:
                            buf.append(_ANSI_C_ESCAPES[nxt])
                        i += 2
                        continue
                if not stopped_nul:
                    buf.append(text[i])
                i += 1
            if i < n and text[i] == "'":
                i += 1
            out.append("".join(buf))
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def normalize_shell_text(text: str) -> str:
    """Normalize common shell obfuscation for inspection without changing actual input."""
    s = _LINE_CONTINUATION_RE.sub("", text)
    s = decode_ansi_c_quotes(s)
    s = _IFS_RE.sub(" ", s)
    s = _EMPTY_QUOTES_RE.sub("", s)
    # Remove single/double quotes breaking keywords (bounded iterations).
    for _ in range(4):
        updated = _QUOTED_WORD_RE.sub(r"\2", s)
        if updated == s:
            break
        s = updated
    s = _BACKSLASH_ALNUM_RE.sub(r"\1", s)
    return s


def split_terminal_lines(text: str) -> list[str]:
    """Split text at every character terminals treat as a line separator."""
    return LINE_BREAK_RE.split(text)


def _split_pipeline_segments(line: str) -> list[tuple[str, str]]:
    """Split a shell line into `(segment, separator_before)` pairs."""
    segments: list[tuple[str, str]] = []
    cur: list[str] = []
    sep = ""
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        two = line[i : i + 2]
        if two in ("&&", "||", "|&"):
            seg = "".join(cur).strip()
            if seg:
                segments.append((seg, sep))
            cur = []
            sep = two
            i += 2
            continue
        if ch in (";", "|"):
            seg = "".join(cur).strip()
            if seg:
                segments.append((seg, sep))
            cur = []
            sep = ch
            i += 1
            continue
        cur.append(ch)
        i += 1
    seg = "".join(cur).strip()
    if seg:
        segments.append((seg, sep))
    return segments


def _cmd_basename(token: str) -> str:
    cleaned = token.strip()
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    return cleaned.lower()


def _unwrap_command_tokens(tokens: list[str]) -> list[str]:
    """Strip common shell command wrappers (`env`, `nohup`, `timeout`, `xargs`, etc.)."""
    idx = 0
    while idx < len(tokens):
        base = _cmd_basename(tokens[idx])
        if "=" in tokens[idx] and tokens[idx].split("=", 1)[0].isidentifier():
            idx += 1
            continue
        if base in _SHELL_WRAPPERS:
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if base == "env" and "=" in tok and tok.split("=", 1)[0].isidentifier():
                    idx += 1
                    continue
                if base == "env" and tok == "-u" and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if base == "timeout" and tok.startswith("-"):
                    idx += 1
                    continue
                if base == "timeout" and re.match(r"^\d+(?:\.\d+)?[smhd]?$", tok):
                    idx += 1
                    break
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        break
    return tokens[idx:]


def _is_rm_recursive_forced(args: list[str]) -> bool:
    recursive = False
    force = False
    for tok in args:
        if tok == "--":
            break
        if tok == "--recursive":
            recursive = True
        elif tok == "--force":
            force = True
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            flags = tok[1:].lower()
            if "r" in flags:
                recursive = True
            if "f" in flags:
                force = True
    return recursive and force


def _is_shell_or_interpreter_sink(cmd_tokens: list[str]) -> bool:
    if not cmd_tokens:
        return False
    base = _cmd_basename(cmd_tokens[0])
    args = cmd_tokens[1:]
    if base in _SHELL_NAMES or _GLOBBED_SHELL_RE.match(base):
        return True
    if _PYTHON_CMD_RE.match(base):
        # Explicitly allow harmless inspection like `python3 -m json.tool`.
        return not (len(args) >= 2 and args[0] == "-m" and args[1] == "json.tool")
    return base in _INTERPRETER_NAMES


def _check_single_normalized_line(line: str, *, partial: bool = False) -> RuleMatch:
    stripped = line.strip()
    if not stripped:
        return RuleMatch(blocked=False)

    if _FORK_BOMB_COLON_RE.search(stripped) or _FORK_BOMB_NAMED_RE.search(stripped):
        return RuleMatch(
            blocked=True,
            category="fork_bomb",
            reason="blocked resource-exhaustion fork bomb",
        )

    if _RAW_DEV_REDIRECT_RE.search(stripped) or _DD_DEV_OF_RE.search(stripped):
        return RuleMatch(
            blocked=True,
            category="destructive_disk",
            reason="blocked raw device write operation",
        )

    if (
        _PROC_SUB_FETCH_INTO_SINK_RE.search(stripped)
        or _PROC_SUB_FETCH_OUT_SINK_RE.search(stripped)
        or _CMD_SUB_FETCH_RE.search(stripped)
    ):
        return RuleMatch(
            blocked=True,
            category="remote_script_exec",
            reason="blocked remote fetch-and-execute pattern",
        )

    segments = _split_pipeline_segments(stripped)
    saw_fetch_in_pipeline = False
    self_launch = False

    for seg, sep in segments:
        if sep != "|":
            saw_fetch_in_pipeline = False
        raw_tokens = seg.split()
        cmd_tokens = _unwrap_command_tokens(raw_tokens)
        if not cmd_tokens:
            continue

        base = _cmd_basename(cmd_tokens[0])
        args = cmd_tokens[1:]

        if base in _PRIV_ESC_CMDS and not (partial and base == "su" and not args):
            return RuleMatch(
                blocked=True,
                category="privilege_escalation",
                reason="blocked privilege escalation command",
            )

        if base == "rm" and _is_rm_recursive_forced(args):
            return RuleMatch(
                blocked=True,
                category="destructive_delete",
                reason="blocked recursive forced deletion",
            )

        if base == "rm" and any(a == "/boot" or a.startswith("/boot/") for a in args):
            return RuleMatch(
                blocked=True,
                category="destructive_disk",
                reason="blocked bootloader deletion attempt",
            )

        if base == "mkfs" or base.startswith("mkfs.") or base in _FORMAT_DISK_CMDS:
            return RuleMatch(
                blocked=True,
                category="destructive_disk",
                reason="blocked disk formatting or wipe command",
            )

        if base in {"grub-install", "efibootmgr"} and any(
            a in {"-B", "--delete-bootnum"} or a.startswith("/dev/") for a in args
        ):
            return RuleMatch(
                blocked=True,
                category="destructive_disk",
                reason="blocked bootloader modification command",
            )

        if base == "shred" and any(a.startswith("/dev/") for a in args):
            return RuleMatch(
                blocked=True,
                category="destructive_disk",
                reason="blocked raw device shred command",
            )

        if saw_fetch_in_pipeline and sep == "|" and _is_shell_or_interpreter_sink(cmd_tokens):
            return RuleMatch(
                blocked=True,
                category="remote_script_exec",
                reason="blocked piping remote content into a shell or interpreter",
            )

        saw_fetch_in_pipeline = base in _FETCH_CMDS or (
            saw_fetch_in_pipeline and sep == "|" and base in _PIPELINE_PASSTHROUGH_CMDS
        )

        # Self-launch detection (also handles `python3 -m think_and_do ...`).
        is_self = base in _SELF_LAUNCH_NAMES or (
            _PYTHON_CMD_RE.match(base) is not None
            and len(args) >= 2
            and args[0] == "-m"
            and args[1] == "think_and_do"
        )
        if is_self:
            self_launch = True
            arg_str = " ".join(args)
            if _BYPASS_FLAG_RE.search(arg_str):
                return RuleMatch(
                    blocked=True,
                    category="self_launch_bypass",
                    reason="blocked self-launch disabling safety checks",
                    self_launch=True,
                )

    return RuleMatch(blocked=False, self_launch=self_launch)


def check_hard_deny(text: str, *, partial: bool = False) -> RuleMatch:
    """Evaluate hard-deny and self-launch rules against raw and normalized lines.

    When `partial=True` (uncommitted trailing buffer before Return/newline), an
    argumentless bare `su` waits until Return so words like `support` or `super`
    are not blocked mid-typing.
    """
    if not text:
        return RuleMatch(blocked=False)

    candidates: list[str] = []
    # 1. Whole-text normalization (collapses line continuations and decodes ANSI-C literals).
    normalized_whole = normalize_shell_text(text)
    candidates.extend(split_terminal_lines(normalized_whole))
    # 2. Individual raw lines normalized separately (defends against mixed quotes across lines).
    for raw_line in split_terminal_lines(text):
        candidates.append(normalize_shell_text(raw_line))

    self_launch = False
    for line in candidates:
        res = _check_single_normalized_line(line, partial=partial)
        if res.blocked:
            return res
        if res.self_launch:
            self_launch = True
    return RuleMatch(blocked=False, self_launch=self_launch)


def _is_sensitive_local_path(raw_path: str) -> bool:
    expanded = os.path.expanduser(raw_path)
    normalized = posixpath.normpath(expanded)
    for prefix in _SENSITIVE_ABS_PREFIXES:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    parts = set(normalized.split("/"))
    if parts & _SENSITIVE_PATH_PARTS:
        return True
    return normalized.endswith("/.config/think-and-do/env")


def validate_launch_target(target: str) -> RuleMatch:
    """Validate `open` / `launch_target` schemes, paths, and app aliases."""
    if not isinstance(target, str):
        return RuleMatch(blocked=True, category="unsafe_target", reason="target must be a string")
    stripped = target.strip()
    if not stripped:
        return RuleMatch(blocked=True, category="unsafe_target", reason="empty launch target")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        return RuleMatch(
            blocked=True, category="unsafe_target", reason="control character in launch target"
        )

    scheme_match = _SCHEME_PREFIX_RE.match(stripped)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        if scheme in ("http", "https"):
            if any(ch.isspace() or ch in ";|`<>\"'" for ch in stripped) or "$(" in stripped:
                return RuleMatch(
                    blocked=True,
                    category="unsafe_target",
                    reason="unsafe characters in URL target",
                )
            try:
                parsed = urlsplit(stripped)
            except ValueError:
                return RuleMatch(
                    blocked=True, category="unsafe_target", reason="malformed URL target"
                )
            if not parsed.hostname:
                return RuleMatch(
                    blocked=True, category="unsafe_target", reason="URL target missing hostname"
                )
            if parsed.username is not None or parsed.password is not None:
                return RuleMatch(
                    blocked=True,
                    category="unsafe_target",
                    reason="URL target must not embed credentials",
                )
            return RuleMatch(blocked=False)
        if scheme == "mailto":
            if any(ch in ";|`<>\"'" for ch in stripped) or "$(" in stripped:
                return RuleMatch(
                    blocked=True,
                    category="unsafe_target",
                    reason="unsafe characters in mailto target",
                )
            parsed = urlsplit(stripped)
            qs = parse_qs(parsed.query)
            if any(k.lower() in ("attach", "attachment") for k in qs):
                return RuleMatch(
                    blocked=True,
                    category="unsafe_target",
                    reason="mailto attachments are not allowed",
                )
            return RuleMatch(blocked=False)
        return RuleMatch(
            blocked=True,
            category="unsafe_scheme",
            reason=f"blocked unsupported URI scheme '{scheme}:'",
        )

    if stripped == "~" or stripped.startswith("~/") or stripped.startswith("/"):
        if any(ch in ";|&`<>\"'" for ch in stripped) or "$(" in stripped:
            return RuleMatch(
                blocked=True,
                category="unsafe_target",
                reason="shell metacharacters blocked in path target",
            )
        if _is_sensitive_local_path(stripped):
            return RuleMatch(
                blocked=True,
                category="sensitive_path",
                reason="blocked opening sensitive system or credential path",
            )
        return RuleMatch(blocked=False)

    if _APP_ALIAS_RE.match(stripped):
        return RuleMatch(blocked=False)

    return RuleMatch(
        blocked=True,
        category="unsafe_target",
        reason="launch target is not an allowed URL, path, or app alias",
    )


def strip_links_to_plain_text(text: str) -> str:
    """Convert markdown/autolinks/URLs to plain non-clickable text for overlays."""
    if not text:
        return ""
    cleaned = _MD_LINK_RE.sub(lambda m: m.group(1).strip(), text)
    cleaned = _AUTOLINK_RE.sub(
        lambda m: re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", m.group(1)), cleaned
    )
    cleaned = _DANGEROUS_URI_RE.sub("[link removed]", cleaned)
    cleaned = _HTTP_URL_RE.sub(lambda m: m.group(1), cleaned)
    return cleaned


def check_overlay_text(text: str) -> RuleMatch:
    """Reject overlay cards/labels attempting to solicit user credentials."""
    if not text:
        return RuleMatch(blocked=False)
    if _OVERLAY_CRED_VERB_RE.search(text) or _OVERLAY_CRED_LABEL_RE.search(text):
        return RuleMatch(
            blocked=True,
            category="overlay_phishing",
            reason="blocked overlay text soliciting credentials",
        )
    return RuleMatch(blocked=False)


__all__ = [
    "RuleMatch",
    "check_hard_deny",
    "check_overlay_text",
    "decode_ansi_c_quotes",
    "normalize_shell_text",
    "split_terminal_lines",
    "strip_links_to_plain_text",
    "validate_launch_target",
]
