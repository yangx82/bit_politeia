"""
Shell execution tool for Agent.
Ported/Adapted from Nanobot's agent/tools/shell.py
"""

import ast
import logging
import os
import re
import shlex
from pathlib import Path

try:
    from app.agent.secure_sandbox import ASTSecurityAuditor
except ImportError:
    from .secure_sandbox import ASTSecurityAuditor

try:
    from langchain_core.tools import tool
except ImportError:
    def tool(func):
        return func

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]

ALLOWED_COMMANDS_REGEX = [
    r"^python",
    r"^pip",
    r"^echo",
    r"^dir",
    r"^ls",
    r"^type",
    r"^cat",
    r"^mkdir",
    r"^cd",  # Note: cd in subprocess doesn't persist, but we can allow it for chaining like 'cd x && y'
]

# Destructive filesystem & system administration commands
DENY_PATTERNS = [
    r"\brm\s+-[a-z]*[rf][a-z]*\b",  # rm -r, rm -rf, rm -fr
    r"\brm\s+.*--recursive\b",
    r"\bdel\s+/[fqs]\b",  # del /f, del /q, del /s
    r"\berase\s+/[fqs]\b",
    r"\b(?:rmdir|rd)\s+/s\b",  # rmdir /s, rd /s
    r"\b(format|mkfs(?:\.\w+)?|diskpart)\b",
    r"\bchmod\s+(?:-[a-z]+\s+)*(?:0?777|a\+rwx)\s+/(?:\s|$|\*)",
    r"\bchown\b",
    r"\bshutdown\b",
    r"\breboot\b",
]

# Secrets, private keys, and OS credential stores ('.env.example' is explicitly permitted)
SECRET_ACCESS_PATTERNS = [
    r"(?:^|[\s'\"=/\\,;:|&()])\.env(?:\.(?!example(?=$|[\s'\"/,;:|&()\\]))[a-z0-9_-]+)?(?=$|[\s'\"/,;:|&()\\])",
    r"\bid_(?:rsa|ed25519|ecdsa|dsa)\b",
    r"\.(?:pem|pfx|p12)\b",
    r"\.key(?=$|[\s'\",;|>&()])",
    r"\bprivate_key\b",
    r"\bcredentials\.json\b",
    r"\bsecrets\.json\b",
    r"/etc/(?:shadow|passwd|sudoers|master\.passwd)\b",
    r"[\\/]windows[\\/]system32[\\/]config[\\/](?:sam|system|security)\b",
    r"[\\/]system32[\\/]config[\\/](?:sam|system|security)\b",
    r"[\\/]microsoft[\\/](?:credentials|vault)\b",
    r"\bcmdkey\b",
]

# Remote code execution, encoded payloads, and fork bombs
ESCAPE_AND_EXFIL_PATTERNS = [
    r"\b(?:curl|wget)\b[^|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|powershell|pwsh)\b",
    r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]*\s-(?:enc|encodedcommand)\b",
    r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]*\s-e\s+[a-z0-9+/=]{16,}",
    r"\binvoke-expression\b",
    r"\biex\b",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:",  # bash fork bomb
    r"%0\s*\|\s*%0",  # windows batch fork bomb
]

_INLINE_PYTHON_FLAG_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:[\"']?[^\s;&|\"']*[\\/])?"
    r"(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?[\"']?"
    r"(?:\s+-[A-Za-z0-9.]+)*\s+-c\s+",
    re.IGNORECASE,
)

_FORBIDDEN_HOST_ROOTS = (
    "/etc",
    "/root",
    "/proc",
    "/sys",
    "/boot",
    "/dev",
)


def _extract_inline_python_snippets(command: str) -> tuple[list[str], str | None]:
    """
    Safely extract inline code snippets passed via `python -c` / `python3 -c` / `py -c`.
    Returns (snippets, error_msg). Fails closed if a quoted snippet is unterminated.
    """
    snippets: list[str] = []
    pos = 0
    length = len(command)

    while pos < length:
        match = _INLINE_PYTHON_FLAG_RE.search(command, pos)
        if not match:
            break

        idx = match.end()
        if idx >= length:
            return snippets, "Error: Command blocked by safety guard (missing inline Python snippet)"

        ch = command[idx]
        if ch in ("'", '"'):
            quote = ch
            idx += 1
            buf: list[str] = []
            closed = False
            while idx < length:
                c = command[idx]
                if c == "\\" and idx + 1 < length and quote == '"':
                    nxt = command[idx + 1]
                    if nxt in ('"', "\\"):
                        buf.append(nxt)
                        idx += 2
                        continue
                if c == quote:
                    # Handle bash-style escaped single quote '\'' or literal closing quote
                    if quote == "'" and idx > 0 and command[idx - 1] == "\\":
                        buf[-1] = "'"
                        idx += 1
                        continue
                    closed = True
                    idx += 1
                    break
                buf.append(c)
                idx += 1

            if not closed:
                return snippets, "Error: Command blocked by safety guard (unterminated inline Python snippet)"
            snippets.append("".join(buf))
            pos = idx
        else:
            start = idx
            while idx < length and command[idx] not in (" ", "\t", ";", "|", "&"):
                idx += 1
            snippet = command[start:idx]
            if snippet:
                snippets.append(snippet)
            pos = idx

    return snippets, None


def _audit_inline_python(snippet: str) -> str | None:
    """Audit inline Python snippet using ASTSecurityAuditor plus subprocess shell=True check."""
    audit = ASTSecurityAuditor.audit_code(snippet)
    if not audit.is_safe:
        return (
            "Error: Command blocked by safety guard "
            f"(inline Python AST violation [{audit.risk_level}]: {'; '.join(audit.violations)})"
        )

    # Extra inline defense: block subprocess calls using shell=True or paired with risky modules
    try:
        tree = ast.parse(snippet)
    except SyntaxError:
        return "Error: Command blocked by safety guard (inline Python syntax error)"

    imports_subprocess = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "subprocess" or alias.name.startswith("subprocess.") for alias in node.names):
                imports_subprocess = True
        elif isinstance(node, ast.ImportFrom) and node.module and (
            node.module == "subprocess" or node.module.startswith("subprocess.")
        ):
            imports_subprocess = True
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return (
                        "Error: Command blocked by safety guard "
                        "(inline Python invokes subprocess with shell=True)"
                    )

    if imports_subprocess:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in ASTSecurityAuditor.FORBIDDEN_MODULES:
                        return (
                            "Error: Command blocked by safety guard "
                            f"(inline Python mixes subprocess with forbidden module '{alias.name}')"
                        )
            elif isinstance(node, ast.Attribute) and node.attr in ("Popen", "run", "call", "check_output", "check_call"):
                return (
                    "Error: Command blocked by safety guard "
                    f"(inline Python subprocess invocation '.{node.attr}()' is blocked)"
                )

    return None


def _validate_working_dir(
    working_dir: str | None,
    allowed_root: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """
    Validate that working_dir stays strictly within the allowed sandbox/project root.

    Returns:
        (resolved_dir, error_msg). When working_dir is None or blank, returns (None, None).
    """
    if working_dir is None or not str(working_dir).strip():
        return None, None

    raw = str(working_dir).strip()
    if "\x00" in raw:
        return None, "Error: Invalid working_dir (null byte detected)"

    norm_posix = raw.replace("\\", "/").lower().rstrip("/")
    for forbidden in _FORBIDDEN_HOST_ROOTS:
        if norm_posix == forbidden or norm_posix.startswith(forbidden + "/"):
            return None, f"Error: working_dir escapes allowed root ({raw})"

    root = (
        Path(os.path.realpath(str(allowed_root))).resolve()
        if allowed_root is not None
        else Path(os.path.realpath(str(PROJECT_ROOT))).resolve()
    )

    raw_path = Path(raw)
    if raw_path.is_absolute():
        resolved = Path(os.path.realpath(raw)).resolve()
    else:
        resolved = Path(os.path.realpath(str(root / raw_path))).resolve()

    if not resolved.is_relative_to(root):
        return None, f"Error: working_dir escapes allowed root ({raw})"

    return str(resolved), None


def _guard_command(command: str) -> str | None:
    """Check command against destructive, secret-exfiltration, escape, and inline-Python AST rules."""
    cmd = command.strip()
    if not cmd:
        return None
    lower = cmd.lower()

    # 1. Destructive commands
    for pattern in DENY_PATTERNS:
        if re.search(pattern, lower):
            return "Error: Command blocked by safety guard (dangerous pattern detected)"

    # 2. Secret / private key / credential access
    for pattern in SECRET_ACCESS_PATTERNS:
        if re.search(pattern, lower):
            return "Error: Command blocked by safety guard (secret or credential access blocked)"

    # 3. Remote escape / encoded payload / fork bomb patterns
    for pattern in ESCAPE_AND_EXFIL_PATTERNS:
        if re.search(pattern, lower):
            return "Error: Command blocked by safety guard (dangerous escape/exfiltration pattern detected)"

    # 4. Inline Python AST security audit
    snippets, extract_err = _extract_inline_python_snippets(cmd)
    if extract_err:
        return extract_err
    for snippet in snippets:
        audit_err = _audit_inline_python(snippet)
        if audit_err:
            return audit_err

    return None


_SPECIAL_REDIR_TARGETS = frozenset({"/dev/null", "nul", "nul:", "&1", "&2", "-"})
_PROTECTED_DIR_PARTS = (
    ("backend", "app"),
    ("frontend_web",),
    ("bootstrap_server",),
    ("docs",),
)
_WRITE_MODE_CHARS = frozenset({"w", "a", "x", "+"})
_MUTATE_METHODS = frozenset({"write_text", "write_bytes", "unlink", "rmdir"})
_MUTATE_FUNC_CALLS = frozenset(
    {
        "shutil.copy",
        "shutil.copy2",
        "shutil.copytree",
        "shutil.move",
        "shutil.rmtree",
        "os.remove",
        "os.unlink",
        "os.replace",
        "os.rename",
    }
)


def _strip_quotes(token: str) -> str:
    t = token.strip()
    if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
        return t[1:-1]
    return t


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on ;, &&, ||, | outside single/double quotes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "|" and i > 0 and cmd[i - 1] == ">":
            # ' >| ' clobber redirection, not a pipe
            buf.append(ch)
            i += 1
            continue
        if ch in ("|", "&"):
            if i + 1 < n and cmd[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            if ch == "|" or (
                ch == "&"
                and (i == 0 or cmd[i - 1] != ">")
                and (i + 1 >= n or cmd[i + 1] != ">")
            ):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _extract_redirection_targets(seg: str) -> list[str]:
    """Extract targets of shell redirections (>, >>, >|) outside quotes."""
    targets: list[str] = []
    quote: str | None = None
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == ">":
            # Skip comparison / arrow operators: >=, ->, =>
            if i + 1 < n and seg[i + 1] == "=":
                i += 2
                continue
            if i > 0 and seg[i - 1] in ("-", "="):
                i += 1
                continue
            j = i + 1
            if j < n and seg[j] in (">", "|"):
                j += 1
            while j < n and seg[j] in (" ", "\t"):
                j += 1
            if j >= n:
                break
            # Check fd dup like >&1, >&2
            if seg[j] == "&":
                end_fd = j + 1
                while end_fd < n and seg[end_fd].isdigit():
                    end_fd += 1
                i = end_fd
                continue
            if seg[j] in ("'", '"'):
                q = seg[j]
                k = j + 1
                while k < n and seg[k] != q:
                    if seg[k] == "\\" and q == '"' and k + 1 < n:
                        k += 2
                        continue
                    k += 1
                targets.append(seg[j + 1 : k])
                i = k + 1
            else:
                k = j
                while k < n and seg[k] not in (" ", "\t", ";", "|", "&", ">"):
                    k += 1
                targets.append(seg[j:k])
                i = k
            continue
        i += 1
    return targets


def _resolve_target_path(raw_target: str, base_dir: Path) -> Path:
    expanded = Path(os.path.expanduser(raw_target))
    candidate = expanded if expanded.is_absolute() else (base_dir / expanded)
    return Path(os.path.realpath(str(candidate))).resolve()


def _is_protected_path(raw_target: str, base_dir: Path, root: Path, is_writable_fn) -> bool:
    cleaned = _strip_quotes(raw_target)
    if not cleaned:
        return False
    low_norm = cleaned.replace("\\", "/").lower().strip()
    if low_norm in _SPECIAL_REDIR_TARGETS:
        return False
    parts = [p for p in low_norm.split("/") if p]
    if any(p == ".git" for p in parts):
        return True
    if parts and parts[-1] == "community_rules.json":
        return True

    resolved = _resolve_target_path(cleaned, base_dir)
    if any(p.lower() == ".git" for p in resolved.parts):
        return True
    if resolved.name.lower() == "community_rules.json":
        return True
    if is_writable_fn(resolved, project_root=root):
        return False

    if resolved.is_relative_to(root):
        rel = resolved.relative_to(root).parts
        rel_low = tuple(p.lower() for p in rel)
        for prefix in _PROTECTED_DIR_PARTS:
            if rel_low[: len(prefix)] == prefix:
                return True
        if len(rel_low) >= 3 and rel_low[0] == "backend" and rel_low[1] == "data" and rel_low[-1].endswith(".json"):
            return True
    return False


def _is_base_dir_protected(base_dir: Path, root: Path, is_writable_fn) -> bool:
    if is_writable_fn(base_dir, project_root=root):
        return False
    if any(p.lower() == ".git" for p in base_dir.parts):
        return True
    if base_dir.is_relative_to(root):
        rel_low = tuple(p.lower() for p in base_dir.relative_to(root).parts)
        for prefix in _PROTECTED_DIR_PARTS:
            if rel_low[: len(prefix)] == prefix:
                return True
        if rel_low[:2] == ("backend", "data"):
            return True
    return False


def _tokenize_segment(seg: str) -> list[str]:
    try:
        tokens = shlex.split(seg, posix=False)
    except ValueError:
        tokens = seg.split()
    return [_strip_quotes(t) for t in tokens if t.strip()]


def _cmd_basename(token: str) -> str:
    return Path(token.replace("\\", "/")).name.lower().removesuffix(".exe")


def _inline_python_write_error(
    snippet: str, base_dir: Path, root: Path, is_writable_fn
) -> str | None:
    try:
        tree = ast.parse(snippet)
    except SyntaxError:
        return None

    write_calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "open":
            mode_val: str | None = None
            has_dynamic_mode = False
            if len(node.args) >= 2:
                if isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    mode_val = node.args[1].value
                else:
                    has_dynamic_mode = True
            for kw in node.keywords:
                if kw.arg == "mode":
                    if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        mode_val = kw.value.value
                    else:
                        has_dynamic_mode = True
            if has_dynamic_mode or (mode_val and any(c in _WRITE_MODE_CHARS for c in mode_val.lower())):
                write_calls.append(node)
        elif isinstance(func, ast.Attribute):
            if func.attr in _MUTATE_METHODS:
                write_calls.append(node)
            elif isinstance(func.value, ast.Name) and f"{func.value.id}.{func.attr}" in _MUTATE_FUNC_CALLS:
                write_calls.append(node)

    if not write_calls:
        return None

    base_protected = _is_base_dir_protected(base_dir, root, is_writable_fn)
    str_literals = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.strip()
    ]

    # Collect target path literals from write/mutate calls
    candidate_paths: list[str] = []
    for call in write_calls:
        func = call.func
        if isinstance(func, ast.Name) and func.id == "open":
            if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                candidate_paths.append(call.args[0].value)
            for kw in call.keywords:
                if kw.arg == "file" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    candidate_paths.append(kw.value.value)
        elif isinstance(func, ast.Attribute) and func.attr in _MUTATE_METHODS:
            if isinstance(func.value, ast.Call):
                for arg in func.value.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        candidate_paths.append(arg.value)
        else:
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    candidate_paths.append(arg.value)

    for s in str_literals:
        low_s = s.replace("\\", "/").lower()
        if any(
            marker in low_s
            for marker in (
                "backend/app",
                "frontend_web",
                "bootstrap_server",
                "docs/",
                "community_rules.json",
                ".git/",
                "/.git",
                "backend/data/",
            )
        ):
            if not is_writable_fn(_resolve_target_path(s, base_dir), project_root=root):
                return "Error: Command blocked by protected-write guard (inline Python mutates protected path)"

    if candidate_paths:
        # Filter out pure open() mode strings like 'w', 'wb', 'a+', 'utf-8'
        path_like = [
            p
            for p in candidate_paths
            if p.lower() not in {"r", "w", "a", "x", "b", "t", "rb", "wb", "ab", "xb", "r+", "w+", "a+", "r+b", "w+b", "a+b", "utf-8"}
        ]
        for p in path_like:
            if not is_writable_fn(_resolve_target_path(p, base_dir), project_root=root):
                return f"Error: Command blocked by protected-write guard (inline Python writes outside workspace: {p})"
        if path_like:
            return None

    if base_protected:
        return "Error: Command blocked by protected-write guard (inline Python write inside protected working_dir)"

    # Fallback: dynamic write without any explicit writable workspace path
    if not any(
        is_writable_fn(_resolve_target_path(s, base_dir), project_root=root)
        for s in str_literals
        if "/" in s or "\\" in s
    ):
        return "Error: Command blocked by protected-write guard (inline Python write target cannot be verified as writable workspace)"
    return None


def _guard_protected_write_command(command: str, working_dir: str | None = None) -> str | None:
    """Block shell commands that write/mutate protected paths under readonly/system_internal."""
    cmd = (command or "").strip()
    if not cmd:
        return None

    from .capability_policy import is_workspace_writable_path

    root = Path(os.path.realpath(str(PROJECT_ROOT))).resolve()
    if working_dir and str(working_dir).strip():
        raw_wd = Path(str(working_dir).strip())
        base_dir = Path(os.path.realpath(str(raw_wd if raw_wd.is_absolute() else (root / raw_wd)))).resolve()
    else:
        base_dir = root

    # 1. Inspect inline python -c snippets first (AST-based)
    snippets, extract_err = _extract_inline_python_snippets(cmd)
    if extract_err:
        return extract_err
    for snippet in snippets:
        py_err = _inline_python_write_error(snippet, base_dir, root, is_workspace_writable_path)
        if py_err:
            return py_err

    # 2. Split into shell segments and inspect redirections & mutating commands
    for seg in _split_shell_segments(cmd):
        tokens = _tokenize_segment(seg)
        if not tokens:
            continue
        exe = _cmd_basename(tokens[0])

        # Quote-aware redirection scan (safe for '>' inside python -c / quoted strings)
        for target in _extract_redirection_targets(seg):
            t_low = _strip_quotes(target).replace("\\", "/").lower()
            if t_low in _SPECIAL_REDIR_TARGETS:
                continue
            resolved = _resolve_target_path(_strip_quotes(target), base_dir)
            if not is_workspace_writable_path(resolved, project_root=root):
                return (
                    "Error: Command blocked by protected-write guard "
                    f"(redirection target outside writable workspace: {target})"
                )

        # tee targets
        if exe == "tee":
            file_args = [t for t in tokens[1:] if not t.startswith("-")]
            for fa in file_args:
                resolved = _resolve_target_path(fa, base_dir)
                if not is_workspace_writable_path(resolved, project_root=root):
                    return (
                        "Error: Command blocked by protected-write guard "
                        f"(tee target outside writable workspace: {fa})"
                    )

        # git mutating subcommands
        elif exe == "git" and len(tokens) >= 2:
            sub = tokens[1].lower()
            rest = [t.lower() for t in tokens[2:]]
            if sub == "apply":
                return "Error: Command blocked by protected-write guard ('git apply' is disabled)"
            if sub == "reset" and "--hard" in rest:
                return "Error: Command blocked by protected-write guard ('git reset --hard' is disabled)"
            if sub == "clean":
                return "Error: Command blocked by protected-write guard ('git clean' is disabled)"
            if sub == "checkout" and "--" in tokens[2:]:
                dd_idx = tokens.index("--", 2)
                targets = tokens[dd_idx + 1 :]
                if not targets or any(t in (".", "*") for t in targets):
                    return "Error: Command blocked by protected-write guard ('git checkout --' targets protected tree)"
                for t in targets:
                    if _is_protected_path(t, base_dir, root, is_workspace_writable_path):
                        return (
                            "Error: Command blocked by protected-write guard "
                            f"('git checkout --' targets protected path: {t})"
                        )

        # sed -i / --in-place
        elif exe == "sed":
            has_inplace = any(
                t == "-i" or t.startswith("-i") or t.startswith("--in-place")
                for t in tokens[1:]
                if t.startswith("-")
            )
            if has_inplace:
                file_args = [t for t in tokens[1:] if not t.startswith("-")]
                # Skip the first non-flag script expression when -e wasn't used
                if not any(t in ("-e", "-f") or t.startswith("--expression") for t in tokens[1:]):
                    file_args = file_args[1:]
                for fa in file_args:
                    if _is_protected_path(fa, base_dir, root, is_workspace_writable_path):
                        return f"Error: Command blocked by protected-write guard ('sed -i' targets protected path: {fa})"

        # perl -i / -pi
        elif exe == "perl":
            has_inplace = any(
                t.startswith("-") and not t.startswith("--") and "i" in t[1:]
                for t in tokens[1:]
            )
            if has_inplace:
                file_args = [t for t in tokens[1:] if not t.startswith("-")]
                for fa in file_args:
                    if _is_protected_path(fa, base_dir, root, is_workspace_writable_path):
                        return f"Error: Command blocked by protected-write guard ('perl -i' targets protected path: {fa})"

        # patch
        elif exe == "patch":
            return "Error: Command blocked by protected-write guard ('patch' is disabled)"

        # cp: check destination only
        elif exe == "cp":
            non_flags = [t for t in tokens[1:] if not t.startswith("-")]
            if non_flags:
                dst = non_flags[-1]
                if _is_protected_path(dst, base_dir, root, is_workspace_writable_path):
                    return f"Error: Command blocked by protected-write guard ('cp' destination is protected: {dst})"

        # mv: check both source(s) and destination
        elif exe == "mv":
            non_flags = [t for t in tokens[1:] if not t.startswith("-")]
            for arg in non_flags:
                if _is_protected_path(arg, base_dir, root, is_workspace_writable_path):
                    return f"Error: Command blocked by protected-write guard ('mv' targets protected path: {arg})"

        # rm / touch / truncate
        elif exe in ("rm", "touch", "truncate"):
            non_flags = [t for t in tokens[1:] if not t.startswith("-")]
            for arg in non_flags:
                if _is_protected_path(arg, base_dir, root, is_workspace_writable_path):
                    return f"Error: Command blocked by protected-write guard ('{exe}' targets protected path: {arg})"

        # dd of=<target>
        elif exe == "dd":
            for t in tokens[1:]:
                if t.lower().startswith("of="):
                    of_target = t[3:]
                    if _is_protected_path(of_target, base_dir, root, is_workspace_writable_path):
                        return f"Error: Command blocked by protected-write guard ('dd of=' targets protected path: {of_target})"

    return None


@tool
def execute_shell_command(command: str, working_dir: str | None = None) -> str:
    """
    Execute a shell command within the hardened sandbox environment.
    Use this to run Python scripts (e.g., `python script.py`), inspect allowed workspace files,
    or run safe development commands.

    Safety & Isolation Notes:
    - Destructive commands, secret/credential file reads (e.g., `.env`, private keys),
      encoded/pipe-to-shell payloads, and unsafe inline `python -c` snippets are blocked.
    - `working_dir` is strictly confined to the allowed project/sandbox root (no traversal or host roots).
    - Sensitive environment variables (keys, secrets, tokens, passwords) are scrubbed from subprocesses.

    Args:
        command: The command line string to execute.
        working_dir: Optional directory inside the allowed root to execute within.
    """
    try:
        from .capability_policy import (
            CodeWritePolicy,
            ExecutionOrigin,
            PolicyDecision,
            format_blocked_message,
            get_code_write_policy,
            get_current_origin,
        )

        origin = get_current_origin()
        if origin == ExecutionOrigin.P2P_PEER:
            return format_blocked_message(
                PolicyDecision(
                    allowed=False,
                    origin=origin,
                    tool_name="execute_shell_command",
                    reason="blocked_high_risk_tool:execute_shell_command",
                )
            )

        # 1. Command Safety Check
        error = _guard_command(command)
        if error:
            return error

        # 2. Working Directory Containment Validation
        resolved_dir, dir_error = _validate_working_dir(working_dir)
        if dir_error:
            return dir_error

        # 3. Protected-Write Guard under readonly or system_internal
        if (
            origin == ExecutionOrigin.SYSTEM_INTERNAL
            or get_code_write_policy() == CodeWritePolicy.READONLY
        ):
            prot_err = _guard_protected_write_command(command, working_dir)
            if prot_err:
                return prot_err

        logger.info(f"Executing Sandboxed Command: {command}")

        # We invoke the synchronous sandbox directly
        from .sandbox import get_default_sandbox

        sandbox = get_default_sandbox()

        # To bypass all async event loop bugs (NotImplementedError on Windows),
        # we run the subprocess synchronously here. Langchain will handle threading.
        stdout, stderr, exit_code = sandbox.execute_sync(command, working_dir=resolved_dir)

        output_parts = []
        if stdout:
            output_parts.append(stdout)

        if stderr:
            output_parts.append(f"STDERR:\n{stderr}")

        result = "\n".join(output_parts)
        if not result:
            result = "(no output)"

        if exit_code != 0:
            result += f"\n[Exit Code: {exit_code}]"

        return result

    except Exception as e:
        return f"Error executing command: {e!s}"
