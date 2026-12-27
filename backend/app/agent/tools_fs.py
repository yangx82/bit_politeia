"""
FileSystem tools for Agent.
Ported/Adapted from Nanobot's agent/tools/filesystem.py
"""

import logging
import os
from pathlib import Path

try:
    from langchain_core.tools import tool
except ImportError:
    def tool(func):
        return func

logger = logging.getLogger(__name__)

# Security: restrict file operations to project root and allowed workspace paths
PROJECT_ROOT = Path(os.path.realpath(os.getcwd())).resolve()

_ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SENSITIVE_NAMES = frozenset({
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "credentials.json",
    "secrets.json",
})


def _is_sensitive_path(path: Path) -> bool:
    """Return True if the path targets a sensitive credential or secret file."""
    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return name not in _ALLOWED_ENV_TEMPLATES
    if any(name.endswith(ext) for ext in _SENSITIVE_SUFFIXES):
        return True
    if name in _SENSITIVE_NAMES:
        return True
    if name.startswith("private_key"):
        return True
    return False


def _get_allowed_roots() -> list[Path]:
    roots = [Path(os.path.realpath(str(PROJECT_ROOT))).resolve()]
    extra = os.getenv("ALLOWED_FS_PATHS", "")
    if extra:
        for p in extra.split(os.pathsep):
            if p.strip():
                expanded = os.path.expanduser(p.strip())
                roots.append(Path(os.path.realpath(expanded)).resolve())
    return roots


def _resolve_path(path: str) -> Path:
    """Resolve path via realpath and strictly enforce directory & sensitive-file restrictions."""
    path_str = str(path)
    if "\x00" in path_str:
        logger.error("Security Alert: Null byte in path blocked.")
        raise PermissionError("Access denied: invalid path containing null byte.")

    expanded = os.path.expanduser(path_str)
    resolved = Path(os.path.realpath(expanded)).resolve()
    allowed_roots = _get_allowed_roots()

    is_safe = any(resolved.is_relative_to(root) for root in allowed_roots)
    if not is_safe:
        logger.error(f"Security Alert: Path access blocked outside project root: {resolved}")
        raise PermissionError(f"Access denied: path '{path}' is outside allowed directories.")

    if _is_sensitive_path(resolved) or _is_sensitive_path(Path(expanded)):
        logger.error(f"Security Alert: Sensitive file access blocked: {resolved}")
        raise PermissionError("Access denied: sensitive file blocked")

    return resolved


def _check_dir_for_sensitive_files(dir_path: Path) -> None:
    """Block copying or moving a directory that contains sensitive credential files."""
    if not dir_path.is_dir():
        return
    for child in dir_path.rglob("*"):
        real_child = Path(os.path.realpath(str(child))).resolve()
        if _is_sensitive_path(child) or _is_sensitive_path(real_child):
            logger.error(f"Security Alert: Sensitive file in directory blocked: {child}")
            raise PermissionError("Access denied: sensitive file blocked")


@tool
async def list_dir(path: str = ".") -> str:
    """
    List the contents of a directory.
    Args:
        path: Relative or absolute path to the directory. Defaults to current directory.
    """
    try:
        dir_path = _resolve_path(path)
        if not dir_path.exists():
            return f"Error: Directory not found: {path}"
        if not dir_path.is_dir():
            return f"Error: Not a directory: {path}"

        items = []
        for item in sorted(dir_path.iterdir()):
            prefix = "📁 " if item.is_dir() else "📄 "
            items.append(f"{prefix}{item.name}")

        if not items:
            return f"Directory {dir_path} is empty"

        return "\n".join(items)
    except Exception as e:
        return f"Error listing directory: {e!s}"


@tool
async def read_file(path: str) -> str:
    """
    Read the contents of a file.
    Args:
        path: Path to the file.
    """
    try:
        file_path = _resolve_path(path)
        if not file_path.exists():
            return f"Error: File not found: {path}"
        if not file_path.is_file():
            return f"Error: Not a file: {path}"

        content = file_path.read_text(encoding="utf-8", errors="replace")
        return content
    except Exception as e:
        return f"Error reading file: {e!s}"


@tool
async def write_file(path: str, content: str) -> str:
    """
    Write content to a file. Creates parent directories if needed.
    Args:
        path: Path to the target file.
        content: The text content to write.
    """
    try:
        from .capability_policy import check_file_write_allowed, get_current_origin

        file_path = _resolve_path(path)
        allowed, reason = check_file_write_allowed(
            file_path, origin=get_current_origin(), project_root=PROJECT_ROOT
        )
        if not allowed:
            extra = (
                " Use 'update_system_parameter' directly for 'general_rules' or allowlisted governance parameters."
                if reason == "code_write_policy_readonly:community_rules"
                else ""
            )
            raise PermissionError(f"Access denied: {reason} ({path}).{extra}")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return f"Successfully wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error writing file: {e!s}"


@tool
async def edit_file(path: str, old_text: str, new_text: str) -> str:
    """
    Edit a file by replacing specific text.
    Args:
        path: Path to the file.
        old_text: The exact block of text to be replaced.
        new_text: The new text to insert.
    """
    try:
        from .capability_policy import check_file_write_allowed, get_current_origin

        file_path = _resolve_path(path)
        allowed, reason = check_file_write_allowed(
            file_path, origin=get_current_origin(), project_root=PROJECT_ROOT
        )
        if not allowed:
            extra = (
                " Use 'update_system_parameter' directly for 'general_rules' or allowlisted governance parameters."
                if reason == "code_write_policy_readonly:community_rules"
                else ""
            )
            raise PermissionError(f"Access denied: {reason} ({path}).{extra}")
        if not file_path.exists():
            return f"Error: File not found: {path}"

        content = file_path.read_text(encoding="utf-8")

        if old_text not in content:
            return "Error: old_text not found in file. Make sure it matches exactly (including whitespace)."

        count = content.count(old_text)
        if count > 1:
            return f"Warning: old_text appears {count} times. Please provide more context to make it unique."

        new_content = content.replace(old_text, new_text, 1)
        file_path.write_text(new_content, encoding="utf-8")

        return f"Successfully edited {path}"
    except Exception as e:
        return f"Error editing file: {e!s}"


@tool
async def copy_files(source: str, destination: str) -> str:
    """
    Copy a file or directory recursively.
    Args:
        source: Source path.
        destination: Destination path.
    """
    import shutil

    try:
        from .capability_policy import check_file_write_allowed, get_current_origin

        src_path = _resolve_path(source)
        dst_path = _resolve_path(destination)

        if not src_path.exists():
            return f"Error: Source not found: {source}"

        if src_path.is_dir():
            _check_dir_for_sensitive_files(src_path)

        allowed, reason = check_file_write_allowed(
            dst_path, origin=get_current_origin(), project_root=PROJECT_ROOT
        )
        if not allowed:
            extra = (
                " Use 'update_system_parameter' directly for 'general_rules' or allowlisted governance parameters."
                if reason == "code_write_policy_readonly:community_rules"
                else ""
            )
            raise PermissionError(f"Access denied: {reason} ({destination}).{extra}")

        if src_path.is_dir():
            shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
        else:
            # Ensure parent dir exists
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)

        return f"Successfully copied {source} to {destination}"
    except Exception as e:
        return f"Error copying files: {e!s}"


@tool
async def move_files(source: str, destination: str) -> str:
    """
    Move a file or directory.
    Args:
        source: Source path.
        destination: Destination path.
    """
    import shutil

    try:
        from .capability_policy import check_file_write_allowed, get_current_origin

        src_path = _resolve_path(source)
        dst_path = _resolve_path(destination)

        if not src_path.exists():
            return f"Error: Source not found: {source}"

        if src_path.is_dir():
            _check_dir_for_sensitive_files(src_path)

        origin = get_current_origin()
        src_allowed, src_reason = check_file_write_allowed(
            src_path, origin=origin, project_root=PROJECT_ROOT
        )
        if not src_allowed:
            extra = (
                " Use 'update_system_parameter' directly for 'general_rules' or allowlisted governance parameters."
                if src_reason == "code_write_policy_readonly:community_rules"
                else ""
            )
            raise PermissionError(f"Access denied: {src_reason} ({source}).{extra}")
        dst_allowed, dst_reason = check_file_write_allowed(
            dst_path, origin=origin, project_root=PROJECT_ROOT
        )
        if not dst_allowed:
            extra = (
                " Use 'update_system_parameter' directly for 'general_rules' or allowlisted governance parameters."
                if dst_reason == "code_write_policy_readonly:community_rules"
                else ""
            )
            raise PermissionError(f"Access denied: {dst_reason} ({destination}).{extra}")

        # Ensure parent dir exists
        dst_path.parent.mkdir(parents=True, exist_ok=True)

        shutil.move(src_path, dst_path)
        return f"Successfully moved {source} to {destination}"
    except Exception as e:
        return f"Error moving files: {e!s}"
