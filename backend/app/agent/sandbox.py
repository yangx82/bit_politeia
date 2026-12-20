import asyncio
import logging
import os
import shutil
import sys
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SEC = 300
MAX_TIMEOUT_SEC = 600

_SENSITIVE_ENV_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD")
_SENSITIVE_ENV_NAMES = frozenset({"PRIVATE_KEY", "AUTHORIZATION"})
_ESSENTIAL_ENV_ALLOWLIST = (
    "PATH",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
    "RESEARCHCLAW_HOME",
    "OPENALEX_EMAIL",
)
_WINDOWS_ESSENTIAL_ENV = ("COMSPEC", "SystemRoot", "SystemDrive")


def _get_project_root() -> Path:
    """Return the repository root directory containing backend/."""
    return Path(__file__).resolve().parents[3]


def _is_sensitive_env_key(key: str) -> bool:
    """Return True if an environment variable name looks like a secret/credential."""
    upper = key.upper()
    return upper in _SENSITIVE_ENV_NAMES or upper.endswith(_SENSITIVE_ENV_SUFFIXES)


def _resolve_within_roots(target: str, roots: tuple[Path, ...]) -> Path | None:
    """Resolve target via realpath/symlinks and return it only if relative to one of roots."""
    if "\x00" in target:
        return None
    raw_path = Path(target)
    if raw_path.is_absolute():
        resolved = Path(os.path.realpath(target)).resolve()
    else:
        resolved = Path(os.path.realpath(str(roots[0] / raw_path))).resolve()

    for root in roots:
        resolved_root = Path(os.path.realpath(str(root))).resolve()
        if resolved.is_relative_to(resolved_root):
            return resolved
    return None


def _build_safe_env(temp_dir: str) -> dict[str, str]:
    """Construct a minimal subprocess environment with sensitive keys scrubbed."""
    python_bin_dir = os.path.dirname(sys.executable)
    current_path = os.environ.get("PATH", "")
    effective_path = (
        f"{python_bin_dir}{os.pathsep}{current_path}" if current_path else python_bin_dir
    )

    safe_env: dict[str, str] = {
        "PATH": effective_path,
        "TEMP": temp_dir,
        "TMP": temp_dir,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
    }

    for key in _ESSENTIAL_ENV_ALLOWLIST:
        if key in safe_env or _is_sensitive_env_key(key):
            continue
        val = os.environ.get(key)
        if val is not None:
            safe_env[key] = val

    if os.name == "nt":
        for key in _WINDOWS_ESSENTIAL_ENV:
            if _is_sensitive_env_key(key):
                continue
            val = os.environ.get(key)
            if val:
                safe_env[key] = val

    # Final defensive scrub to guarantee no sensitive keys slip through
    return {k: v for k, v in safe_env.items() if not _is_sensitive_env_key(k)}


def _normalize_timeout(timeout: int | float | None) -> int:
    """Apply safe default and upper bound cap to command execution timeouts."""
    if timeout is None or timeout <= 0:
        return DEFAULT_TIMEOUT_SEC
    if timeout > MAX_TIMEOUT_SEC:
        logger.warning(
            f"Sandbox timeout {timeout}s exceeds cap {MAX_TIMEOUT_SEC}s; clamping."
        )
        return MAX_TIMEOUT_SEC
    return int(timeout)


class Sandbox(ABC):
    """Abstract interface for tool execution environments."""

    @abstractmethod
    async def execute(
        self, command: str, working_dir: str | None = None, timeout: int = 300
    ) -> tuple[str, str, int]:
        """
        Execute a command in the sandbox.
        Returns: (stdout, stderr, exit_code)
        """
        pass

    @abstractmethod
    def cleanup(self):
        """Cleanup any resources used by the sandbox."""
        pass


class LocalSandbox(Sandbox):
    """
    Simulated sandbox using local processes with isolation features.
    - Temporary working directory.
    - Cleansed environment variables.
    - Timeout enforcement.
    """

    def __init__(self, base_dir: str | None = None, allowed_root: str | None = None):
        self.base_dir = os.path.realpath(base_dir) if base_dir else None
        self.temp_dir = tempfile.mkdtemp(prefix="agent_sandbox_", dir=base_dir)
        self._explicit_allowed_root = os.path.realpath(allowed_root) if allowed_root else None
        self.allowed_root = self._explicit_allowed_root or self.base_dir or str(_get_project_root())
        logger.info(f"Initialized LocalSandbox at {self.temp_dir}")

    def execute_sync(
        self,
        command: str,
        working_dir: str | None = None,
        timeout: int = DEFAULT_TIMEOUT_SEC,
        allowed_root: str | None = None,
    ) -> tuple[str, str, int]:
        if working_dir is None:
            cwd = os.path.realpath(self.temp_dir)
        else:
            if allowed_root is not None:
                roots: tuple[Path, ...] = (Path(allowed_root),)
            elif self._explicit_allowed_root is not None:
                roots = (Path(self._explicit_allowed_root),)
            elif self.base_dir is not None:
                roots = (Path(self.base_dir),)
            else:
                roots = (_get_project_root(), Path(self.temp_dir))

            resolved = _resolve_within_roots(working_dir, roots)
            if resolved is None:
                logger.warning(f"Rejected working_dir escaping sandbox root: {working_dir!r}")
                return ("", "Error: working_dir escapes sandbox root", 1)
            cwd = str(resolved)

        effective_timeout = _normalize_timeout(timeout)

        # Prepare scrubbed environment (essential OS/Python vars only; strip secrets)
        safe_env = _build_safe_env(self.temp_dir)

        try:
            import subprocess

            # On Windows, we need to hide the console window when creating subprocess
            startupinfo = None
            if os.name == "nt":
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

            try:
                result = subprocess.run(
                    command,
                    shell=True,  # nosec B602 (Internal tool execution in managed sandbox)
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=safe_env,
                    text=True,
                    timeout=effective_timeout,
                    startupinfo=startupinfo,
                    errors="replace",
                )
                return result.stdout, result.stderr, result.returncode
            except subprocess.TimeoutExpired as e:
                stdout_str = (
                    e.stdout.decode("utf-8", errors="replace")
                    if isinstance(e.stdout, bytes)
                    else e.stdout or ""
                )
                stderr_str = (
                    e.stderr.decode("utf-8", errors="replace")
                    if isinstance(e.stderr, bytes)
                    else e.stderr or ""
                )
                return stdout_str, f"{stderr_str}\nError: Command timed out", 124

        except Exception as e:
            logger.error(f"Sandbox execution error: {e!r}", exc_info=True)
            return ("", f"Sandbox Error ({type(e).__name__}): {e!s}", -1)

    async def execute(
        self,
        command: str,
        working_dir: str | None = None,
        timeout: int = DEFAULT_TIMEOUT_SEC,
        allowed_root: str | None = None,
    ) -> tuple[str, str, int]:
        # Keep async interface for backwards compatibility if needed elsewhere
        return await asyncio.to_thread(
            self.execute_sync, command, working_dir, timeout, allowed_root
        )

    def cleanup(self):
        try:
            if os.path.exists(self.temp_dir):
                shutil.rmtree(self.temp_dir)
                logger.info(f"Cleaned up Sandbox at {self.temp_dir}")
        except Exception as e:
            logger.error(f"Failed to cleanup sandbox: {e}")


class SandboxManager:
    """Manages sandbox instances."""

    @staticmethod
    def get_sandbox() -> Sandbox:
        # Future: detection of docker and return DockerSandbox
        return LocalSandbox()


# Global accessor pattern used in bit_politeia
def get_default_sandbox() -> Sandbox:
    return LocalSandbox()
