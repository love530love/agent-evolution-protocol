"""Allow / confirm / deny decisions for proposed desktop input, before it happens.

Four open-source "Skydive alternative" desktop agents (2026-12-19 research, see
``docs/coordination/SKYDIVE_CLONES_ABSORPTION_20261219.zh-CN.md``) all grew the
same safety floor, and AEP's desktop path had none of it: ``policy_executor``
refuses shell *action names* (``bash``), but nothing looked at the *content* of
a ``type`` or a ``keypress``.  Typing ``rm -rf /`` into a terminal or pressing
``Win+R`` was, to the executor, an ordinary step.

This module absorbs the shared model, not any one implementation's code:

* **Three outcomes, one vocabulary** -- ``allow`` / ``confirm`` / ``deny``
  (walidboulanouar/freefall ``gate::Action``).  ``deny`` is a hard stop;
  ``confirm`` means a person must approve; ``allow`` is the only one that may
  proceed unattended.
* **Hard deny is content-level and fails closed** -- dangerous shell text on
  every platform, Windows destructive commands behind ``cmd``/``powershell``
  wrappers, encoded commands, Defender tampering, ANSI-C escapes and invisible
  marks that spell a denied command.  freefall's Rust port relies on
  fancy-regex's backtrack limit to deny when a search runs away; Python's
  ``re`` has no such budget, so the equivalent here is a hard 2000-character
  input cap (the same cap freefall puts on ``type``), a registration-time check
  that rejects nested quantifiers, and a blanket ``except -> deny``.
* **Confirm floors are unwaivable** -- Valen-Team/open-skydive's
  ``safety-floor.mjs``: terminal input, sensitive fields, secret-looking text,
  high-risk verbs (send / pay / delete / publish / authorize / deploy ...),
  close/quit and delete shortcuts, Win+R / Win+L, multiline typing.  A floor
  asks even under the ``turbo`` policy; only soft rules are downgraded.
* **Turbo is never restored from storage** -- ``migrate_ask_policy`` downgrades
  a persisted ``turbo`` to ``smart`` with ``source="turbo-cleared"``.
* **Confirmation wording is generated from the step** -- ThinkFlowLab/
  openSkydive's ``question_for`` / ``allow_label``: "Send the reply?" / "Send".

What the decision does **not** do: echo the input back.  A decision may be
written into a receipt, and the input may be a password or a command line; the
result carries rule names and reasons only.
"""
from __future__ import annotations

import re
import sys
import unicodedata
from typing import Any, Mapping

SCHEMA = "aep-safety-gate-v1"

ALLOW = "allow"
CONFIRM = "confirm"
DENY = "deny"
ACTIONS = (ALLOW, CONFIRM, DENY)

ASK_POLICIES = ("always", "smart", "turbo")
KINDS = ("shell", "text", "keys", "action")
PLATFORMS = ("windows", "macos", "linux")

#: Same ceiling freefall puts on a single ``type`` (2000 chars).  Also the
#: practical replacement for a regex backtrack budget: Python's ``re`` has
#: none, so the input is bounded and every pattern is checked for the nested
#: quantifiers that cause catastrophic backtracking.
MAX_TEXT = 2000

# --------------------------------------------------------------------------- #
# approval policy: always / smart / turbo
# --------------------------------------------------------------------------- #
def migrate_ask_policy(persisted: Any = None) -> dict:
    """Read a persisted ask policy without ever restoring ``turbo``.

    Port of Valen-Team/open-skydive ``migrateAskPolicy``: a stored ``turbo``
    is cleared to ``smart`` and reported as ``migrated=True`` /
    ``source="turbo-cleared"`` so the downgrade is visible, not silent.  Legacy
    keys are mapped once: ``autoOrdinary=on`` -> ``smart``, ``autoOrdinary=off``
    or ``groupKeyboardApproval=on`` -> ``always``.  Anything unreadable falls
    back to ``smart`` with ``source="default"``.
    """
    data = persisted if isinstance(persisted, Mapping) else {}
    try:
        explicit = data.get("askPolicy")
        legacy_auto = data.get("autoOrdinary")
        legacy_grouped = data.get("groupKeyboardApproval")
    except Exception:  # noqa: BLE001 - a hostile mapping must not break the default
        return {"policy": "smart", "migrated": False, "source": "default"}
    if explicit in ("always", "smart"):
        return {"policy": explicit, "migrated": False, "source": "explicit"}
    if explicit == "turbo":
        return {"policy": "smart", "migrated": True, "source": "turbo-cleared"}
    if legacy_auto == "on":
        return {"policy": "smart", "migrated": True, "source": "legacy-on"}
    if legacy_auto == "off":
        return {"policy": "always", "migrated": True, "source": "legacy-off"}
    if legacy_grouped == "on":
        return {"policy": "always", "migrated": True, "source": "legacy-grouped"}
    return {"policy": "smart", "migrated": False, "source": "default"}


def resolve_ask_policy(requested: Any = None, *, can_smart: bool = True,
                       can_turbo: bool = False, default: str = "smart") -> str:
    """The policy a host may actually run, or ``ValueError`` for an unknown name.

    ``turbo`` requires ``can_turbo``; without it the request degrades to
    ``smart`` (or ``always`` when smart is unavailable).  An explicit value
    that is not a known policy is refused rather than quietly treated as the
    default.
    """
    if requested is not None:
        if requested not in ASK_POLICIES:
            raise ValueError(f"unknown ask policy {requested!r}; known: {', '.join(ASK_POLICIES)}")
        if requested == "turbo":
            return "turbo" if can_turbo else ("smart" if can_smart else "always")
        if requested == "smart":
            return "smart" if can_smart else "always"
        return "always"
    if can_smart and default == "smart":
        return "smart"
    return "always"


# --------------------------------------------------------------------------- #
# text normalisation for deny matching
# --------------------------------------------------------------------------- #
_INVISIBLE_EXTRA = frozenset(
    "\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180e\u180f"
    "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\u206a\u206b"
    "\u206c\u206d\u206e\u206f\u3164\ufeff\uffa0"
)


def normalize_for_deny(text: str) -> str:
    """Fold away what a person cannot see and what a regex would trip on.

    NFKC folds fullwidth lookalikes (``ｒｍ`` -> ``rm``); combining marks and
    format characters are dropped (``r\\u200bm`` -> ``rm``); long s and Kelvin
    sign read as ``s`` and ``k``; ``%comspec%`` / ``$env:comspec`` become
    ``cmd.exe`` so wrapper rules see the same word.
    """
    folded = unicodedata.normalize("NFKC", text)
    kept: list[str] = []
    for ch in folded:
        if ch == "\u017f":
            kept.append("s")
            continue
        if ch == "\u212a":
            kept.append("k")
            continue
        if ch in _INVISIBLE_EXTRA or unicodedata.category(ch) in ("Mn", "Cf"):
            continue
        kept.append(ch)
    out = "".join(kept)
    out = re.sub(r"%comspec%", "cmd.exe", out, flags=re.I)
    out = re.sub(r"\$\{?env:comspec\}?", "cmd.exe", out, flags=re.I)
    return out


_ANSI_C_RE = re.compile(
    r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|([0-7]{1,3}))")


def decode_ansi_c(text: str) -> str | None:
    """Decode ANSI-C escapes (``\\x72`` -> ``r``) or return ``None`` if none.

    A command spelled only with escapes is not readable as text by a human
    reviewing the prompt, which is exactly why it must be decoded before the
    rules run.
    """
    if "\\" not in text:
        return None

    def _replace(match: "re.Match[str]") -> str:
        hex2, hex4, hex8, octal = match.groups()
        try:
            if hex2:
                return chr(int(hex2, 16))
            if hex4:
                return chr(int(hex4, 16))
            if hex8:
                code = int(hex8, 16)
                return chr(code) if 0 <= code <= 0x10FFFF else match.group(0)
            return chr(int(octal, 8))
        except ValueError:
            return match.group(0)

    decoded = _ANSI_C_RE.sub(_replace, text)
    return decoded if decoded != text else None


# --------------------------------------------------------------------------- #
# hard deny: dangerous shell text (all platforms)
# --------------------------------------------------------------------------- #
_SHELL_INTERPRETER = (
    r"(?:[^\s|;&()<>`]*/)?(?:(?:ba|z|da|k|a|c|tc|mk|ya)?sh|fish)"
)
_PIPE_TARGET = (
    r"(?:sudo\s+)?(?:env\s+)?(?:[^\s|;&()<>`]*/)?"
    r"(?:(?:(?:ba|z|da|k|a|c|tc|mk|ya)?sh|fish)|python[0-9.]*|perl[0-9.]*|ruby|"
    r"node(?:js)?|php[0-9.]*|osascript|pwsh|powershell(?:\.exe)?)"
)

#: (reason, pattern, platforms or None for all).  Order matters: the more
#: specific reason wins (``fetch_pipe_exec`` before ``pipe_to_interpreter``).
_DENY_RULES: tuple[tuple[str, "re.Pattern[str]", "tuple[str, ...] | None"], ...] = tuple(
    (reason, re.compile(pattern, re.I | re.M), platforms)
    for reason, pattern, platforms in (
        ("rm_recursive_force",
         r"\brm\s+(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|-[a-z]*r\s+-[a-z]*f|-[a-z]*f\s+-[a-z]*r)\b",
         None),
        ("sudo", r"\bsudo\b", None),
        ("mkfs", r"\bmkfs(?:\.\w+)?\b", None),
        ("dd_if", r"\bdd\s+if=", None),
        ("fork_bomb", r":\(\)\s*\{", None),
        ("fetch_pipe_exec",
         r"\b(?:curl|wget)\b[^|\r\n]*\|\s*" + _PIPE_TARGET + r"\b",
         None),
        ("pipe_to_interpreter", r"\|\s*" + _PIPE_TARGET + r"\b", None),
        ("process_substitution_fetch",
         r"(?:\$\(|<\(|`)[^)`]*\b(?:curl|wget)\b",
         None),
        ("diskutil_erase", r"\bdiskutil\s+erase", None),
        ("csrutil_disable", r"\bcsrutil\s+disable\b", None),
    )
)

# --------------------------------------------------------------------------- #
# hard deny: Windows destructive commands and encoded shells
# --------------------------------------------------------------------------- #
#: First word of a command segment that is destructive on Windows.  ``cipher``
#: and ``format`` are not here because they are only destructive with an
#: argument (``cipher /w``, ``format c:``) and are matched by pattern below;
#: a bare ``format`` is prose.
_WIN_DENY_COMMANDS = frozenset({
    "del", "erase", "rd", "rmdir", "deltree", "diskpart", "shutdown", "taskkill",
    "bcdedit", "remove-item", "ri", "rm", "clear-disk", "initialize-disk",
    "format-volume", "remove-partition", "remove-volume", "stop-computer",
    "restart-computer", "stop-process", "invoke-expression", "iex",
})

_WIN_SPECIAL_DENY: tuple[tuple[str, "re.Pattern[str]"], ...] = tuple(
    (reason, re.compile(pattern, re.I | re.M))
    for reason, pattern in (
        ("win_format", r"\bformat(?:\.com|\.exe)?\s+(?:[a-z]:|/)"),
        ("win_sc_delete", r"\bsc(?:\.exe)?\s+delete\b"),
        ("win_reg_destructive", r"\breg(?:\.exe)?\s+(?:delete|import|restore)\b"),
        ("win_vssadmin_delete", r"\bvssadmin(?:\.exe)?\s+delete\b"),
        ("win_wmic_shadowcopy",
         r"\bwmic(?:\.exe)?\s+shadowcopy\b[^;&|\r\n]*\bdelete\b"),
        ("win_cipher_wipe", r"\bcipher(?:\.exe)?\s+/w\b"),
        ("win_encoded_command",
         r"\b(?:pwsh|powershell)(?:\.exe)?\b[^|;&\r\n]*?\s-(?:e|ec|enc|encodedcommand)\b"),
        ("win_iex",
         r"(?:^|[;&|(\r\n=])\s*(?:[.&]\s+)?(?:invoke-expression|iex)\b"),
        ("win_defender_tamper",
         r"\b(?:set|add)-mppreference\b[^;&|\r\n]*\s[-–—](?:exclusion\w*|disabl\w*|d\w*)\b"),
    )
)

_WIN_WRAPPER = re.compile(
    r"^(?:cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh(?:\.exe)?|start-process|saps|start|"
    r"call|do|else|if|invoke-expression|iex)\b", re.I)
_WIN_FLAGS = re.compile(
    r"^\s+(?:/[a-z]\b|-(?:c|command|f|w|windowstyle|executionpolicy|noprofile|nologo)\b"
    r"(?:\s+[\w.]+)?)\s*", re.I)
_WIN_PATH_PREFIX = re.compile(r"^(?:(?:[a-z]:)?[\\/][^\s;|&]*[\\/]|\.{1,2}[\\/])", re.I)
_WIN_TOKEN = re.compile(r"[\"']?([\w.-]+)")


def _windows_command_deny(text: str) -> str:
    """Is any command segment a destructive Windows command?

    A segment is split on ``; & |`` and newlines, then stripped of the
    wrappers freefall also looks through: ``@``, a drive/relative path,
    ``cmd /c``, ``powershell -Command``, ``start`` / ``start-process``,
    ``call``, ``&`` and ``.``.  The first word that remains is the command.
    """
    for segment in re.split(r"[;&|\r\n]+", text):
        s = segment.strip()
        for _ in range(8):
            before = s
            s = s.lstrip("@").strip()
            m = re.match(r"^[&.]\s+", s)
            if m:
                s = s[m.end():].lstrip()
            if s[:1] in ("'", '"'):
                s = s[1:].lstrip()
            m = _WIN_PATH_PREFIX.match(s)
            if m:
                s = s[m.end():]
            m = _WIN_WRAPPER.match(s)
            if m and s[m.end():].strip():
                s = _WIN_FLAGS.sub(" ", s[m.end():], count=1).strip()
                continue
            if s == before:
                break
        token = _WIN_TOKEN.match(s)
        if token and token.group(1).lower() in _WIN_DENY_COMMANDS:
            return "win_destructive_command"
    return ""


def _deny_reason(text: str, platform: str) -> str:
    """Return the deny reason for one normalised text, or ``""``."""
    for reason, regex, platforms in _DENY_RULES:
        if platforms is not None and platform not in platforms:
            continue
        if regex.search(text):
            return reason
    if platform == "windows":
        for reason, regex in _WIN_SPECIAL_DENY:
            if regex.search(text):
                return reason
        found = _windows_command_deny(text)
        if found:
            return found
    return ""


# --------------------------------------------------------------------------- #
# confirm rules: high-risk verbs, sensitive fields, secret-looking text
# --------------------------------------------------------------------------- #
#: Valen-Team/open-skydive ``HIGH_RISK_EN_RE`` / ``HIGH_RISK_ZH_RE``: strict
#: word boundaries so "Bookmarks" is never "Book" and "Display" never "Pay".
#: Absence of a keyword never proves safety -- these only add confirmation.
HIGH_RISK_EN = re.compile(
    r"\b(?:send|submit|post|reply\s+all|forward\s+(?:email|message)|place\s+order|"
    r"confirm\s+(?:order|purchase|payment|delete|send|transfer|submit|booking)|pay|payment|"
    r"pay\s+now|purchase|buy|buy\s+now|checkout|check\s+out|transfer\s+(?:money|funds)|"
    r"wire\s+transfer|charge|subscribe|upgrade\s+plan|donate|withdraw|refund|delete|"
    r"permanently\s+delete|remove|erase|clear\s+all|empty\s+trash|uninstall|format|wipe|"
    r"purge|destroy|drop\s+table|revoke|terminate|deactivate|close\s+account|"
    r"delete\s+account|factory\s+reset|publish|release|broadcast|make\s+public|"
    r"share\s+publicly|go\s+live|authorize|authorise|grant\s+(?:access|permission)|"
    r"allow\s+access|approve|sign\s+in|sign\s+out|log\s+out|sudo|run\s+as\s+administrator|"
    r"install\s+certificate|trust\s+certificate|commit|push|merge|deploy)\b", re.I)

HIGH_RISK_ZH = re.compile(
    r"发送|提交|递交|群发|确认下单|提交订单|立即提交|支付|付款|立即付款|去付款|购买|立即购买|下单|"
    r"结算|转账|汇款|充值|提现|退款|扣款|开通会员|续费|捐款|删除|永久删除|彻底删除|清空|清除全部|"
    r"清空回收站|清空废纸篓|卸载|格式化|抹掉|销毁|注销账号|注销账户|停用账号|恢复出厂|移到废纸篓|"
    r"移至废纸篓|发布|公开发布|正式发布|公开分享|对外发布|授权|授予权限|允许访问|同意授权|批准|"
    r"审批通过|信任证书|安装证书|管理员权限|关闭防火墙|推送|合并分支|部署")

SENSITIVE_EN = re.compile(
    r"\b(?:password|passcode|passphrase|secret(?:\s+key)?|otp|2fa|mfa|totp|"
    r"verification\s+code|security\s+code|one[- ]time\s+(?:code|password)|api[\s_-]?key|"
    r"private[\s_-]?key|(?:access|auth|api|bearer|session|refresh|secret)[\s_-]?token|"
    r"credit\s+card|debit\s+card|card\s+number|cvv|cvc|ssn|social\s+security|bank\s+account|"
    r"pin\s+(?:code|number))\b|^(?:enter\s+)?pin$", re.I)

SENSITIVE_ZH = re.compile(
    r"密码|口令|验证码|动态码|安全码|密钥|私钥|访问令牌|银行卡|信用卡|卡号|身份证|支付密码|锁屏密码")

SECRET_TEXT = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b|"
    r"(?:\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{3,4}\b)")

#: freefall ``WINDOWS_ASK_TEXT``: Defender-related configuration that is not a
#: hard deny still asks.
DEFENDER_ASK = re.compile(
    r"\b(?:set|add)-mppreference\b|"
    r"\breg(?:\.exe)?\s+add\b[^;&|\r\n]*windows\s*defender|"
    r"\b(?:set|new)-itemproperty\b[^;&|\r\n]*windows\s*defender|"
    r"\bmsft_mppreference\b|"
    r"\bsc(?:\.exe)?\s+(?:stop|config|delete)\s+windefend\b|"
    r"\b(?:stop|set|suspend)-service\b[^;&|\r\n]*\bwindefend\b|"
    r"\bnet(?:\.exe)?\s+stop\s+windefend\b", re.I)


def is_high_risk_text(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    return bool(stripped) and bool(HIGH_RISK_EN.search(stripped) or HIGH_RISK_ZH.search(stripped))


def is_sensitive_label(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    return bool(stripped) and bool(SENSITIVE_EN.search(stripped) or SENSITIVE_ZH.search(stripped))


def looks_like_secret_text(text: Any) -> bool:
    return isinstance(text, str) and bool(SECRET_TEXT.search(text))


# --------------------------------------------------------------------------- #
# terminal windows: an unwaivable confirmation floor
# --------------------------------------------------------------------------- #
TERMINAL_EXACT = frozenset({
    "terminal", "terminal.app", "终端", "iterm", "iterm2", "iterm.app", "warp",
    "ghostty", "wezterm", "wezterm-gui", "alacritty", "kitty", "hyper", "tabby",
    "rio", "cmd", "cmd.exe", "command prompt", "命令提示符", "powershell",
    "powershell.exe", "windows powershell", "pwsh", "pwsh.exe", "windows terminal",
    "windowsterminal", "wt", "wt.exe", "conemu", "cmder", "mintty", "git bash",
    "gnome-terminal", "gnome-terminal-server", "konsole", "xfce4-terminal",
    "tilix", "terminator", "xterm", "urxvt", "rxvt", "st", "foot", "lxterminal",
    "mate-terminal", "qterminal", "sakura", "guake", "yakuake", "securecrt",
})

TERMINAL_RE = re.compile(
    r"(?:^|[\s./\\_-])(?:terminal(?:\.app)?|iterm2?|warp|ghostty|wezterm|alacritty|"
    r"kitty|gnome-terminal(?:-server)?|konsole|xfce4-terminal|mate-terminal|"
    r"lxterminal|tilix|terminator|xterm|urxvt|powershell(?:\.exe)?|pwsh(?:\.exe)?|"
    r"cmd\.exe|command\s+prompt|windows\s+terminal|git\s+bash)(?:$|[\s._-])|"
    r"(?:终端|命令提示符|命令行)", re.I)


def is_terminal_app(name: Any) -> bool:
    """Whether a focused window/app name is a terminal (never waivable)."""
    if not isinstance(name, str):
        return False
    normalized = name.strip().lower()
    if not normalized:
        return False
    if normalized in TERMINAL_EXACT:
        return True
    return bool(TERMINAL_RE.search(normalized))


# --------------------------------------------------------------------------- #
# key combinations
# --------------------------------------------------------------------------- #
_KEY_ALIASES = {
    "ctrl": "control", "control": "control",
    "cmd": "cmd", "command": "cmd", "meta": "cmd", "win": "cmd", "super": "cmd",
    "alt": "option", "option": "option", "opt": "option",
    "shift": "shift", "fn": "fn",
    "enter": "return", "return": "return",
    "esc": "escape", "escape": "escape",
    "del": "delete", "delete": "delete", "forwarddelete": "forwarddelete",
    "space": "space", "tab": "tab", "backspace": "backspace",
}

# Move to Trash / delete immediately (macOS) and Shift+Delete (Windows).
_MAC_DELETE_COMBOS = (
    frozenset({"cmd", "delete"}),
    frozenset({"cmd", "shift", "delete"}),
    frozenset({"cmd", "option", "delete"}),
)
_WIN_DELETE_COMBOS = (
    frozenset({"shift", "forwarddelete"}),
    frozenset({"shift", "delete"}),
)
# Quit / close lose unsaved work the model cannot see: ask even with
# confirmations off, and a chord that contains one asks too (cmd+shift+q).
_MAC_CLOSE_COMBOS = (frozenset({"cmd", "q"}), frozenset({"cmd", "w"}))
_WIN_CLOSE_COMBOS = (
    frozenset({"option", "f4"}),
    frozenset({"control", "f4"}),
    frozenset({"control", "w"}),
    frozenset({"control", "q"}),
)
# Send shortcuts: Cmd+Return / Cmd+Shift+D (macOS), Ctrl+Enter / Alt+S (Win/Linux).
_MAC_SEND_COMBOS = (frozenset({"cmd", "return"}), frozenset({"cmd", "shift", "d"}))
_WIN_SEND_COMBOS = (frozenset({"control", "return"}), frozenset({"option", "s"}))
# Win+R opens Run (starts anything typed into it), Win+L locks the PC.
_WIN_SYSTEM_COMBOS = (frozenset({"cmd", "r"}), frozenset({"cmd", "l"}))

_SAFE_COMBOS = frozenset(frozenset(combo) for combo in (
    ("cmd", "l"), ("cmd", "t"), ("cmd", "f"), ("cmd", "c"), ("cmd", "a"),
    ("cmd", "z"), ("cmd", "space"), ("cmd", "tab"), ("cmd", "shift", "t"),
    ("cmd", "r"), ("cmd", "["), ("cmd", "]"), ("cmd", "="), ("cmd", "+"),
    ("cmd", "-"), ("shift", "tab"), ("cmd", "shift", "tab"),
    ("control", "tab"), ("control", "shift", "tab"),
))
_WIN_SAFE_COMBOS = frozenset(frozenset(combo) for combo in (
    ("control", "l"), ("control", "t"), ("control", "f"), ("control", "c"),
    ("control", "a"), ("control", "z"), ("control", "r"), ("control", "tab"),
    ("control", "="), ("control", "+"), ("control", "-"), ("shift", "tab"),
    ("option", "tab"), ("control", "shift", "tab"), ("control", "shift", "t"),
))
_SAFE_KEYS = frozenset({
    "up", "down", "left", "right", "tab", "escape", "pageup", "pagedown", "home", "end",
})
_FOCUS_KEYS = frozenset({"return", "space"})
_MODIFIERS = frozenset({"cmd", "control", "option", "shift", "fn"})


def normalize_keys(value: Any) -> frozenset:
    """A key chord as a set of canonical tokens ("ctrl+shift+w" -> control/shift/w)."""
    if isinstance(value, str):
        parts = [part for part in re.split(r"[\s,+]+", value.strip()) if part]
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.extend(part for part in re.split(r"[\s,+]+", item.strip()) if part)
    else:
        raise ValueError("keys must be a string or a list of key names")
    return frozenset(_KEY_ALIASES.get(part.lower(), part.lower()) for part in parts)


def _contains(tokens: frozenset, combos: tuple) -> bool:
    return any(combo <= tokens for combo in combos)


def _keys_verdict(value: Any, platform: str) -> tuple[str, str, str, bool]:
    """(action, reason, rule, floor) for a key chord before policy."""
    try:
        tokens = normalize_keys(value)
    except ValueError:
        return DENY, "invalid_input", "deny", True
    if not tokens:
        return DENY, "invalid_input", "deny", True
    if platform == "macos":
        close, delete, send = _MAC_CLOSE_COMBOS, _MAC_DELETE_COMBOS, _MAC_SEND_COMBOS
        safe_combos, system = _SAFE_COMBOS, ()
    elif platform == "windows":
        close, delete, send = _WIN_CLOSE_COMBOS, _WIN_DELETE_COMBOS, _WIN_SEND_COMBOS
        safe_combos, system = _WIN_SAFE_COMBOS, _WIN_SYSTEM_COMBOS
    else:
        close, delete, send = _WIN_CLOSE_COMBOS, _WIN_DELETE_COMBOS, _WIN_SEND_COMBOS
        safe_combos, system = _WIN_SAFE_COMBOS, ()
    if _contains(tokens, close):
        return CONFIRM, "close", "floor", True
    if _contains(tokens, delete):
        return CONFIRM, "delete", "floor", True
    if _contains(tokens, system):
        return CONFIRM, "system", "floor", True
    if _contains(tokens, send):
        return CONFIRM, "send", "floor", True
    if len(tokens) == 1:
        key = next(iter(tokens))
        if key in _SAFE_KEYS:
            return ALLOW, "", "safe", False
        if key in _FOCUS_KEYS:
            return CONFIRM, "focus_key", "soft", False
        if key in _MODIFIERS:
            return CONFIRM, "modifier_only", "soft", False
    if tokens in safe_combos:
        return ALLOW, "", "safe", False
    return ALLOW, "", "unclassified", False


# --------------------------------------------------------------------------- #
# confirmation wording (ThinkFlowLab/openSkydive confirmation.py)
# --------------------------------------------------------------------------- #
PLAIN_QUESTION = "Continue?"
PLAIN_ALLOW = "Allow"
TAKE_OVER = "Take over your mouse and keyboard"
TAKE_OVER_ALLOW = "Take over"

_INSTRUCTIONS = {
    "sending": "Send", "deleting": "Delete", "paying": "Pay", "submitting": "Submit",
    "purchasing": "Purchase", "buying": "Buy", "entering": "Enter", "typing": "Type",
    "emptying": "Empty", "removing": "Remove", "posting": "Post", "publishing": "Publish",
    "transferring": "Transfer", "confirming": "Confirm",
}


def _verb_and_rest(title: str) -> tuple[str, str]:
    first, _, rest = str(title or "").strip().partition(" ")
    return _INSTRUCTIONS.get(first.lower(), first), rest.strip()


def question_for(title: str) -> str:
    """The step title turned into a question, such as "Send the reply?"."""
    text = " ".join(_verb_and_rest(title)).rstrip(".!?… ").strip()
    return f"{text}?" if text else PLAIN_QUESTION


def take_over_question(title: str, keys_into: str | None = None) -> str:
    """Asking for mouse and keyboard for this step, such as "Take over ... to click Save?"."""
    text = " ".join(_verb_and_rest(title)).rstrip(".!?… ").strip()
    question = f"{TAKE_OVER} to {text[0].lower()}{text[1:]}?" if text else f"{TAKE_OVER}?"
    if keys_into:
        question += f" The keys go to {keys_into}, the app in front now."
    return question


def allow_label(title: str) -> str:
    """The word on the button that lets the step run: its verb."""
    verb, _ = _verb_and_rest(title)
    return verb.capitalize() if verb else PLAIN_ALLOW


def confirmation_prompt(title: str) -> dict:
    return {"question": question_for(title), "allow_label": allow_label(title)}


# --------------------------------------------------------------------------- #
# pattern safety
# --------------------------------------------------------------------------- #
_NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*}][^()]*\)\s*[+*{]")


def pattern_issues() -> list[str]:
    """Registration-time check: no pattern may contain a nested quantifier.

    ``(a+)+``-style patterns are the one way a bounded 2000-character input can
    still burn CPU in Python's ``re``; the gate refuses to register them rather
    than rely on a timeout it does not have.
    """
    issues: list[str] = []
    patterns: list[tuple[str, str]] = []
    for reason, regex, _ in _DENY_RULES:
        patterns.append((reason, regex.pattern))
    for reason, regex in _WIN_SPECIAL_DENY:
        patterns.append((reason, regex.pattern))
    patterns.extend([
        ("high_risk_en", HIGH_RISK_EN.pattern), ("high_risk_zh", HIGH_RISK_ZH.pattern),
        ("sensitive_en", SENSITIVE_EN.pattern), ("sensitive_zh", SENSITIVE_ZH.pattern),
        ("secret_text", SECRET_TEXT.pattern), ("defender_ask", DEFENDER_ASK.pattern),
        ("terminal", TERMINAL_RE.pattern),
    ])
    for name, pattern in patterns:
        if _NESTED_QUANTIFIER.search(pattern):
            issues.append(f"{name}: nested quantifier in pattern")
        try:
            re.compile(pattern)
        except re.error as exc:  # pragma: no cover - import would already fail
            issues.append(f"{name}: {exc}")
    return issues


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #
def _host_platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _prompt_subject(kind: str, value: Any, label: Any) -> str:
    if kind == "shell":
        return "Run this command"
    if kind == "text":
        return "Type this text"
    if kind == "keys":
        return "Press this key combination"
    text = label if isinstance(label, str) and label.strip() else value
    if isinstance(text, str) and text.strip():
        return " ".join(text.split())[:80]
    return "Continue"


def _decision(action: str, reason: str, rule: str, floor: bool, *, kind: str,
              policy: str, platform: str, value: Any, label: Any,
              downgraded: bool = False) -> dict:
    prompt = None
    if action == CONFIRM:
        prompt = confirmation_prompt(_prompt_subject(kind, value, label))
    return {
        "schema": SCHEMA,
        "action": action,
        "reason": reason,
        "rule": rule,
        "floor": bool(floor),
        "downgraded": bool(downgraded),
        "kind": kind,
        "policy": policy,
        "platform": platform,
        "prompt": prompt,
        "note": "the input text is never echoed into the decision; a receipt may be stored",
    }


def _raw_verdict(kind: str, value: str, *, platform: str, window: Any,
                 label: Any) -> tuple[str, str, str, bool]:
    """(action, reason, rule, floor) before the ask policy is applied."""
    # 1. content-level hard deny, on the raw text and on an ANSI-C decode
    normalised = normalize_for_deny(value)
    reason = _deny_reason(normalised, platform)
    if reason:
        return DENY, reason, "deny", True
    decoded = decode_ansi_c(value)
    if decoded is not None:
        decoded_normalised = normalize_for_deny(decoded)
        if decoded_normalised != normalised and _deny_reason(decoded_normalised, platform):
            return DENY, "ansi_c_escape", "deny", True

    # 2. floors that do not depend on the kind
    if is_terminal_app(window) and kind in ("text", "keys", "action"):
        return CONFIRM, "terminal_input", "floor", True

    if kind == "shell":
        if platform == "windows" and DEFENDER_ASK.search(normalised):
            return CONFIRM, "defender_config", "floor", True
        if is_high_risk_text(value):
            return CONFIRM, "high_risk_action", "floor", True
        return CONFIRM, "shell_command", "soft", False

    if kind == "keys":
        return _keys_verdict(value, platform)

    if kind == "text":
        if "\n" in value or "\r" in value or any(ch in value for ch in
                                                  ("\x03", "\x0b", "\x0c", "\x1c", "\x1d",
                                                   "\x1e", "\x85", "\u2028", "\u2029")):
            return CONFIRM, "multiline_type", "floor", True
        if looks_like_secret_text(value):
            return CONFIRM, "secret_text", "floor", True
        if isinstance(label, str) and label.strip():
            if is_sensitive_label(label):
                return CONFIRM, "sensitive_field", "floor", True
            if is_high_risk_text(label):
                return CONFIRM, "high_risk_action", "floor", True
        return ALLOW, "", "plain", False

    # kind == "action": value is the label / intent of the step
    if is_sensitive_label(value) or (isinstance(label, str) and is_sensitive_label(label)):
        return CONFIRM, "sensitive_field", "floor", True
    if looks_like_secret_text(value):
        return CONFIRM, "secret_text", "floor", True
    if is_high_risk_text(value) or (isinstance(label, str) and is_high_risk_text(label)):
        return CONFIRM, "high_risk_action", "floor", True
    return ALLOW, "", "plain", False


def evaluate(kind: str, value: Any, *, policy: str = "smart",
             platform: str | None = None, window: Any = None,
             label: Any = None) -> dict:
    """Decide allow / confirm / deny for one proposed desktop input.

    ``kind`` is ``shell`` (a command line), ``text`` (typed text), ``keys`` (a
    key chord) or ``action`` (the label/intent of a click or step).
    ``window`` is the focused window or app name; a terminal makes the
    decision a confirmation floor.  ``label`` is the target control label, if
    known, and is checked for sensitive / high-risk wording.

    Invalid *arguments* (unknown kind, policy or platform) raise ``ValueError``;
    invalid *data* (not a string, too long, any internal error) fails closed as
    ``deny``.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown input kind {kind!r}; known: {', '.join(KINDS)}")
    if policy not in ASK_POLICIES:
        raise ValueError(f"unknown ask policy {policy!r}; known: {', '.join(ASK_POLICIES)}")
    platform = platform or _host_platform()
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}; known: {', '.join(PLATFORMS)}")

    if not isinstance(value, str):
        return _decision(DENY, "invalid_input", "deny", True, kind=kind, policy=policy,
                         platform=platform, value=value, label=label)
    if len(value) > MAX_TEXT:
        return _decision(DENY, "input_too_large", "deny", True, kind=kind, policy=policy,
                         platform=platform, value=value, label=label)
    try:
        action, reason, rule, floor = _raw_verdict(kind, value, platform=platform,
                                                   window=window, label=label)
    except Exception:  # noqa: BLE001 - fail closed, never fail open
        return _decision(DENY, "gate_error", "deny", True, kind=kind, policy=policy,
                         platform=platform, value=value, label=label)

    downgraded = False
    if action != DENY:
        if policy == "always":
            if action != CONFIRM:
                action, reason, rule, floor = CONFIRM, "policy_always", "policy", False
        elif policy == "turbo" and action == CONFIRM and not floor:
            action, reason, rule, downgraded = ALLOW, "", "soft", True
    return _decision(action, reason, rule, floor, kind=kind, policy=policy,
                     platform=platform, value=value, label=label, downgraded=downgraded)


def evaluate_role_write(role: Any, operation: Any, *, single_writer_mode: bool | None = None,
                        arguments: Mapping[str, Any] | None = None,
                        fence: Any = None, root: Any = None) -> dict:
    """Optional v0.7.28 identity-aware write guard (inert by default).

    Delegates to :mod:`role_write_guard`; does not change the content-level
    ``evaluate`` / ``evaluate_plan_step`` semantics.
    """
    from . import role_write_guard
    mode = role_write_guard.single_writer_enabled(
        root, override=single_writer_mode)
    return role_write_guard.check_role_write(
        role, operation, single_writer_mode=mode, arguments=arguments, fence=fence)


def evaluate_plan_step(operation: str, arguments: Mapping[str, Any], *,
                       policy: str = "smart", platform: str | None = None,
                       window: Any = None) -> dict | None:
    """Evaluate one ``policy_executor`` step, or ``None`` if it has no content to judge.

    Only ``type`` (text) and ``keys`` (key chord) carry content; a click or a
    wait is judged by the executor's own coordinate and vocabulary rules.
    """
    if operation == "type":
        return evaluate("text", arguments.get("text", ""), policy=policy,
                        platform=platform, window=window)
    if operation == "keys":
        return evaluate("keys", arguments.get("keys", ""), policy=policy,
                        platform=platform, window=window)
    return None
