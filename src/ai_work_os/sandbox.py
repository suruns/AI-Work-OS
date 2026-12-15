from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

AUTH_ENV_KEYS = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "AWS_BEARER_TOKEN_BEDROCK",
    "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_VERTEX_PROJECT_ID", "CLOUD_ML_REGION", "AWS_REGION",
    "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
}
SAFE_ENV_KEYS = {"LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM"}
GIT_ENV_KEYS = {
    "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_OPTIONAL_LOCKS",
    "GIT_TERMINAL_PROMPT",
}
SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64")


_PREFLIGHTED_BWRAP: set[str] = set()


def _preflight_bubblewrap(bwrap_path: str) -> None:
    """Check required namespaces and a minimal system mount once per Worker process."""
    if bwrap_path in _PREFLIGHTED_BWRAP:
        return
    system_mounts, dirs = _system_mounts()
    probe = [
        bwrap_path, "--die-with-parent", "--unshare-user",
        "--uid", str(os.getuid()), "--gid", str(os.getgid()),
        "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net",
    ]
    for directory in _target_dirs(dirs):
        probe.extend(["--dir", directory])
    for mount in system_mounts:
        probe.extend(mount)
    probe.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "/usr/bin/true"])
    try:
        subprocess.run(
            probe, check=True, capture_output=True, text=True, timeout=8,
            env={"PATH": "/usr/bin:/bin"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        suffix = f": {detail.strip()[:1000]}" if detail else ""
        raise RuntimeError(f"Bubblewrap namespace/mount preflight failed{suffix}") from exc
    _PREFLIGHTED_BWRAP.add(bwrap_path)


@dataclass(frozen=True)
class SandboxInvocation:
    command: list[str]
    cwd: str
    env: dict[str, str] | None
    metadata: dict


def sandbox_mode() -> str:
    mode = os.getenv("AI_WORK_OS_SANDBOX_MODE", "off").strip().lower()
    if mode not in {"off", "bubblewrap"}:
        raise ValueError("AI_WORK_OS_SANDBOX_MODE must be 'off' or 'bubblewrap'")
    return mode


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _nested_mountpoints(workspace: Path, mountinfo_text: str) -> list[str]:
    """Return mount points nested below workspace (not the workspace mount itself)."""
    nested: set[str] = set()
    for line in mountinfo_text.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        mountpoint = re.sub(
            r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[4]
        )
        candidate = Path(mountpoint)
        if candidate != workspace and _inside(candidate, workspace):
            nested.add(str(candidate))
    return sorted(nested)


def _target_dirs(paths: set[str]) -> list[str]:
    result: set[str] = set()
    for value in paths:
        current = Path(value)
        while str(current) not in {".", "/"}:
            result.add(str(current))
            current = current.parent
    return sorted(result, key=lambda item: (item.count("/"), item))


def _system_mounts() -> tuple[list[list[str]], set[str]]:
    args: list[list[str]] = []
    dirs = {"/etc", "/proc", "/dev", "/tmp", "/workspace"}
    for source in SYSTEM_ROOTS:
        path = Path(source)
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            args.append(["--symlink", os.readlink(path), source])
        else:
            dirs.add(source)
            args.append(["--ro-bind", source, source])
    for source in (
        "/etc/ssl/certs", "/etc/ssl/cert.pem", "/etc/ssl/openssl.cnf",
        "/etc/pki/ca-trust", "/etc/pki/tls/certs",
        "/etc/pki/tls/cert.pem", "/etc/pki/tls/ca-bundle.pem",
    ):
        path = Path(source)
        if path.exists():
            resolved = path.resolve(strict=True)
            if path.is_dir():
                dirs.add(source)
            else:
                dirs.add(str(Path(source).parent))
            args.append(["--ro-bind", str(resolved), source])
    for source in ("/etc/passwd", "/etc/group", "/etc/localtime", "/etc/os-release"):
        path = Path(source)
        if path.exists():
            args.append(["--ro-bind", str(path.resolve(strict=True)), source])
    return args, dirs


def _resolve_executable(command: Sequence[str], env: dict[str, str] | None) -> Path:
    if not command:
        raise ValueError("sandbox command is empty")
    found = shutil.which(command[0], path=(env or {}).get("PATH"))
    if found is None:
        raise FileNotFoundError(f"execution executable not found: {command[0]}")
    resolved = Path(found).resolve(strict=True)
    if not resolved.is_file():
        raise ValueError(f"execution executable is not a regular file: {resolved}")
    return resolved


def _sandbox_path(path: Path, workspace: Path) -> str:
    if _inside(path, workspace):
        return str(Path("/workspace") / path.relative_to(workspace))
    return str(path)


def _runtime_mounts(
    executable: Path, workspace: Path, env: dict[str, str] | None, include_node: bool,
) -> tuple[list[list[str]], set[str], list[str], str, str]:
    mounts: list[list[str]] = []
    dirs: set[str] = set()
    visible: list[str] = []
    command_path = _sandbox_path(executable, workspace)
    if not _inside(executable, workspace) and not any(
        _inside(executable, Path(root)) for root in SYSTEM_ROOTS
    ):
        if include_node:
            package_dir = executable.parent
            mounts.append(["--ro-bind", str(package_dir), str(package_dir)])
            dirs.add(str(package_dir))
            visible.append(str(package_dir))
            # Only follow launcher symlinks into this Node prefix's
            # installed Claude Code package. Arbitrary sibling symlinks may
            # point at user credentials or other host data, and read-only
            # mounts would still expose those files to the sandbox.
            claude_package_root = (
                package_dir.parent / "lib" / "node_modules"
                / "@anthropic-ai" / "claude-code"
            ).resolve()
            try:
                entries = sorted(package_dir.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                if not entry.is_symlink():
                    continue
                try:
                    target = entry.resolve(strict=True)
                except OSError:
                    continue
                if (
                    not target.is_file()
                    or not _inside(target, claude_package_root)
                    or any(_inside(target, Path(root)) for root in SYSTEM_ROOTS)
                ):
                    continue
                mount = ["--ro-bind", str(target), str(target)]
                if mount in mounts:
                    continue
                mounts.append(mount)
                dirs.add(str(target.parent))
                visible.append(str(target))
        else:
            configured = [
                Path(item).expanduser().resolve(strict=True)
                for item in os.getenv("AI_WORK_OS_SANDBOX_RUNTIME_PATHS", "").split(os.pathsep)
                if item.strip()
            ]
            match = next((item for item in configured if executable == item or _inside(executable, item)), None)
            if match is None:
                raise ValueError(
                    f"executable outside workspace/system paths requires "
                    f"AI_WORK_OS_SANDBOX_RUNTIME_PATHS: {executable}"
                )
            source = match if match.is_dir() else executable
            mounts.append(["--ro-bind", str(source), str(source)])
            dirs.add(str(source) if source.is_dir() else str(Path(source).parent))
            visible.append(str(source))
    node_dir = ""
    if include_node:
        node_found = shutil.which("node", path=(env or {}).get("PATH", os.defpath))
        if node_found is None:
            raise FileNotFoundError("Node.js runtime not found in Claude execution PATH")
        node_path = Path(node_found).resolve(strict=True)
        if not node_path.is_file():
            raise ValueError(f"Node.js runtime is not a regular file: {node_path}")
        node_dir = _sandbox_path(node_path.parent, workspace)
        if not _inside(node_path, workspace) and not any(
            _inside(node_path, Path(root)) for root in SYSTEM_ROOTS
        ):
            mounts.append(["--ro-bind", str(node_path), str(node_path)])
            dirs.add(str(node_path.parent))
            visible.append(str(node_path))
    return mounts, dirs, visible, command_path, node_dir


def build_sandbox_invocation(
    command: Sequence[str], workspace: Path, task_dir: Path, permission_mode: str,
    env: dict[str, str] | None, *, mcp_config_path: Path | None = None,
    execution_kind: str = "task", claude_config_dir: Path | None = None,
    mcp_broker_socket_path: Path | None = None,
    mcp_runtime_paths: Sequence[Path] = (),
    snapshot_git_common_dir: Path | None = None,
) -> SandboxInvocation:
    """Build a fail-closed Bubblewrap invocation; never falls back to host execution."""
    if snapshot_git_common_dir is not None and execution_kind != "snapshot":
        raise ValueError("snapshot Git common directory is only allowed for snapshot execution")
    if sandbox_mode() == "off":
        return SandboxInvocation(list(command), str(workspace), env, {
            "enabled": False, "backend": "none", "network": "host",
            "workspace_access": "read_only" if permission_mode == "plan" else "read_write",
            "runtime_mounts": [], "execution_kind": execution_kind,
        })
    if permission_mode not in {"plan", "configured"}:
        raise ValueError(f"unsupported sandbox permission mode: {permission_mode}")
    if execution_kind not in {"task", "repair", "verification", "snapshot", "master_agent"}:
        raise ValueError(f"unsupported sandbox execution kind: {execution_kind}")
    bwrap_setting = os.getenv("AI_WORK_OS_BWRAP_BIN", "bwrap")
    bwrap = shutil.which(bwrap_setting)
    if bwrap is None:
        raise FileNotFoundError(f"Bubblewrap executable not found: {bwrap_setting}")
    if os.getuid() == 0 or os.getgid() == 0:
        raise ValueError("Bubblewrap Worker must run as an unprivileged host user")
    bwrap_path = str(Path(bwrap).resolve(strict=True))
    _preflight_bubblewrap(bwrap_path)
    workspace_input = Path(workspace).expanduser().absolute()
    if workspace_input.is_symlink() or workspace_input != workspace_input.resolve(strict=True):
        raise ValueError("sandbox workspace must be a canonical, non-symlink path")
    workspace_path = workspace_input.resolve(strict=True)
    if not workspace_path.is_dir():
        raise ValueError("sandbox workspace must be a directory")
    reserved_roots = ("/", "/home", "/etc", "/proc", "/dev")
    if workspace_path in {Path(root) for root in reserved_roots} or any(
        _inside(workspace_path, Path(root)) for root in (*SYSTEM_ROOTS, "/etc", "/proc", "/dev")
    ):
        raise ValueError("sandbox workspace cannot be a filesystem or reserved runtime path")
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"cannot inspect host mount table for workspace isolation: {exc}") from exc
    nested_mounts = _nested_mountpoints(workspace_path, mountinfo)
    if nested_mounts:
        raise ValueError(f"workspace contains nested mount points: {nested_mounts}")
    task_path = Path(task_dir).resolve(strict=True)
    if not task_path.is_dir():
        raise ValueError("sandbox task artifact directory must exist")
    snapshot_git_common = None
    if snapshot_git_common_dir is not None:
        common_input = Path(snapshot_git_common_dir).expanduser().absolute()
        if common_input.is_symlink() or common_input != common_input.resolve(strict=True):
            raise ValueError("snapshot Git common directory must be canonical and not a symlink")
        common = common_input.resolve(strict=True)
        if not common.is_dir():
            raise ValueError("snapshot Git common directory must be a directory")
        broad_roots = {Path("/"), Path("/home"), Path("/etc"), Path("/proc"),
                       Path("/dev"), Path("/tmp"), Path("/var"), Path("/run")}
        home = Path.home().resolve(strict=True)
        if common in broad_roots or _inside(home, common):
            raise ValueError(f"snapshot Git common directory is too broad to mount safely: {common}")
        if _inside(workspace_path, common):
            raise ValueError("snapshot Git common directory cannot contain the workspace")
        if _inside(task_path, common):
            raise ValueError("snapshot Git common directory cannot contain task artifacts")
        # A repository whose metadata lives inside the workspace (a normal checkout)
        # is already covered by the read-only workspace mount.
        if not _inside(common, workspace_path) and not any(
            _inside(common, Path(root)) for root in SYSTEM_ROOTS
        ):
            snapshot_git_common = common
    persistent_claude_path = None
    if claude_config_dir is not None:
        config_input = Path(claude_config_dir).expanduser().absolute()
        if config_input.is_symlink() or config_input != config_input.resolve(strict=True):
            raise ValueError("persistent Claude config directory must be canonical and not a symlink")
        persistent_claude_path = config_input.resolve(strict=True)
        if not persistent_claude_path.is_dir():
            raise ValueError("persistent Claude config path must be a directory")
        if _inside(persistent_claude_path, workspace_path) or _inside(persistent_claude_path, task_path):
            raise ValueError("persistent Claude config directory must be outside workspace and task artifacts")
    task_hidden_target = None
    if _inside(task_path, workspace_path):
        relative_task_path = task_path.relative_to(workspace_path)
        if not relative_task_path.parts:
            raise ValueError("task artifact directory cannot be the workspace root")
        task_hidden_target = str(Path("/workspace") / relative_task_path)
    network = os.getenv("AI_WORK_OS_SANDBOX_NETWORK", "none").strip().lower()
    if network not in {"none", "host"}:
        raise ValueError("AI_WORK_OS_SANDBOX_NETWORK must be 'none' or 'host'")
    executable = _resolve_executable(command, env)
    include_node = execution_kind in {"task", "repair", "master_agent"}
    runtime_mounts, runtime_dirs, visible_mounts, command_path, node_dir = _runtime_mounts(
        executable, workspace_path, env, include_node
    )
    mcp_runtime_visible: list[str] = []
    for extra in mcp_runtime_paths:
        candidate = Path(extra).expanduser().absolute()
        if candidate.is_symlink() or candidate != candidate.resolve(strict=True):
            raise ValueError(f"MCP runtime path must be canonical and not a symlink: {candidate}")
        candidate = candidate.resolve(strict=True)
        broad_roots = {Path("/"), Path("/home"), Path("/etc"), Path("/proc"),
                       Path("/dev"), Path("/tmp"), Path("/var"), Path("/run")}
        home = Path.home().resolve(strict=True)
        if candidate in broad_roots or candidate == home or _inside(home, candidate):
            raise ValueError(f"MCP runtime path is too broad to mount safely: {candidate}")
        if not (candidate.is_file() or candidate.is_dir()):
            raise ValueError(f"MCP runtime path must be a regular file or directory: {candidate}")
        if _inside(candidate, workspace_path) or any(_inside(candidate, Path(root)) for root in SYSTEM_ROOTS):
            continue
        runtime_mounts.append(["--ro-bind", str(candidate), str(candidate)])
        runtime_dirs.add(str(candidate) if candidate.is_dir() else str(candidate.parent))
        visible_mounts.append(str(candidate))
        mcp_runtime_visible.append(str(candidate))
    broker_socket = None
    if mcp_broker_socket_path is not None:
        socket_input = Path(mcp_broker_socket_path).expanduser().absolute()
        if socket_input.is_symlink() or socket_input != socket_input.resolve(strict=True):
            raise ValueError("MCP broker socket path must be canonical and not a symlink")
        broker_socket = socket_input.resolve(strict=True)
        socket_stat = broker_socket.stat()
        if not stat.S_ISSOCK(socket_stat.st_mode):
            raise ValueError("MCP broker path must be a Unix domain socket")
        if socket_stat.st_uid != os.getuid() or stat.S_IMODE(socket_stat.st_mode) != 0o600:
            raise ValueError("MCP broker socket must be owned by the Worker user and private (0600)")
        if _inside(broker_socket, workspace_path) or _inside(broker_socket, task_path):
            raise ValueError("MCP broker socket must be outside workspace and task artifacts")
        if len(str(broker_socket).encode()) >= 104:
            raise ValueError("MCP broker socket path is too long for Unix domain sockets")
    system_mounts, dirs = _system_mounts()
    if broker_socket is not None:
        dirs.add("/run")
    dirs.update(runtime_dirs)
    dirs.update({"/tmp/home", "/tmp/home/.cache", "/tmp/home/.config",
                 "/tmp/home/.local", "/tmp/home/.local/share", "/tmp/home/.claude"})
    config_target = None
    config_source = None
    if mcp_config_path is not None:
        original_config = Path(mcp_config_path)
        if original_config.is_symlink():
            raise ValueError("MCP config symlinks are not allowed")
        config_source = original_config.resolve(strict=True)
        if not _inside(config_source, task_path) or not config_source.is_file():
            raise ValueError("MCP config must be a regular file inside the task artifact directory")
        config_target = "/awos/task/mcp-config.isolated.json"
        dirs.update({"/awos", "/awos/task"})
    workspace_alias = not any(
        _inside(workspace_path, Path(root)) for root in SYSTEM_ROOTS
    )
    if workspace_alias and not _inside(workspace_path, Path("/tmp")):
        dirs.add(str(workspace_path.parent))
    args = [
        bwrap_path, "--die-with-parent", "--new-session",
        "--unshare-user", "--uid", str(os.getuid()), "--gid", str(os.getgid()),
        "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
    ]
    if network == "none":
        args.append("--unshare-net")
    args.append("--hostname")
    args.append("ai-work-os")
    for directory in _target_dirs(dirs):
        args.extend(["--dir", directory])
    if network == "host":
        for source in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf"):
            path = Path(source)
            if path.exists():
                args.extend(["--ro-bind", str(path.resolve(strict=True)), source])
    for mount in system_mounts:
        args.extend(mount)
    # Mount the broker socket before hiding host /tmp; its host-side endpoint may
    # live there, while the fixed in-sandbox target is outside the tmpfs.
    if broker_socket is not None:
        args.extend(["--bind", str(broker_socket), "/run/awos-mcp.sock"])
    # Create /tmp before runtime binds: a later tmpfs would hide any runtime
    # executable mounted below it (for example a Node install under /tmp).
    args.extend(["--proc", "/proc", "--dev", "/dev", "--perms", "01777", "--tmpfs", "/tmp"])
    for directory in _target_dirs({
        item for item in dirs
        if item != "/tmp" and _inside(Path(item), Path("/tmp"))
    }):
        args.extend(["--dir", directory])
    for mount in runtime_mounts:
        args.extend(mount)
    if snapshot_git_common is not None:
        # Linked worktrees keep their shared object database and worktree
        # metadata outside the workspace. Read-only Git snapshots still need it.
        for directory in _target_dirs({str(snapshot_git_common.parent)}):
            if directory != "/tmp":
                args.extend(["--dir", directory])
        args.extend(["--ro-bind", str(snapshot_git_common), str(snapshot_git_common)])
    args.extend(["--ro-bind" if permission_mode == "plan" else "--bind",
                 str(workspace_path), "/workspace"])
    if task_hidden_target:
        args.extend(["--tmpfs", task_hidden_target])
    if config_target and config_source:
        args.extend(["--ro-bind", str(config_source), config_target])
    for directory in (
        "/tmp/home", "/tmp/home/.cache", "/tmp/home/.config",
        "/tmp/home/.local", "/tmp/home/.local/share", "/tmp/home/.claude",
    ):
        args.extend(["--dir", directory, "--chmod", "0777", directory])
    if persistent_claude_path is not None:
        args.extend(["--bind", str(persistent_claude_path), "/tmp/home/.claude"])
    if workspace_alias:
        if _inside(workspace_path, Path("/tmp")):
            for directory in _target_dirs({str(workspace_path.parent)}):
                if directory != "/tmp":
                    args.extend(["--dir", directory])
        args.extend(["--symlink", "/workspace", str(workspace_path)])
    path_parts = ["/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    if node_dir:
        path_parts.insert(0, node_dir)
    sandbox_env = {
        "PATH": os.pathsep.join(dict.fromkeys(path_parts)),
        "HOME": "/tmp/home", "TMPDIR": "/tmp",
        "XDG_CACHE_HOME": "/tmp/home/.cache",
        "XDG_CONFIG_HOME": "/tmp/home/.config",
        "XDG_DATA_HOME": "/tmp/home/.local/share",
    }
    for key in SAFE_ENV_KEYS:
        if (env or {}).get(key):
            sandbox_env[key] = (env or {})[key]
    if execution_kind == "snapshot":
        for key in GIT_ENV_KEYS:
            if (env or {}).get(key):
                sandbox_env[key] = (env or {})[key]
    if execution_kind in {"task", "repair", "master_agent"}:
        for key in AUTH_ENV_KEYS:
            if (env or {}).get(key):
                sandbox_env[key] = (env or {})[key]
    if persistent_claude_path is not None:
        sandbox_env["CLAUDE_CONFIG_DIR"] = "/tmp/home/.claude"
    if broker_socket is not None:
        python_roots = []
        for extra in mcp_runtime_paths:
            candidate = Path(extra).resolve(strict=True)
            if candidate.is_dir() and not any(_inside(candidate, Path(root)) for root in SYSTEM_ROOTS):
                python_roots.append(_sandbox_path(candidate, workspace_path))
        if python_roots:
            sandbox_env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_roots))
    # Pass a sanitized environment to bubblewrap via execve's envp, not argv:
    # secrets therefore do not appear in /proc/<pid>/cmdline.
    sandbox_args = list(command)
    if config_target and mcp_config_path is not None:
        host_config_path = str(Path(mcp_config_path).resolve(strict=True))
        sandbox_args = [
            config_target if argument == host_config_path else argument
            for argument in sandbox_args
        ]
    args.extend(["--chdir", "/workspace", "--", command_path, *sandbox_args[1:]])
    return SandboxInvocation(args, "/", sandbox_env, {
        "enabled": True, "backend": "bubblewrap", "bwrap_path": bwrap_path,
        "network": network,
        "workspace_access": "read_only" if permission_mode == "plan" else "read_write",
        "workspace_mount": "/workspace", "workspace_path_alias": bool(workspace_alias),
        "sandbox_uid": os.getuid(), "sandbox_gid": os.getgid(),
        "nested_user_namespaces": "disabled",
        "runtime_mounts": sorted(set(visible_mounts)),
        "task_config_mount": config_target, "task_artifacts_hidden_at": task_hidden_target,
        "persistent_claude_config": persistent_claude_path is not None,
        "mcp_broker_socket": "/run/awos-mcp.sock" if broker_socket is not None else None,
        "mcp_runtime_mounts": sorted(set(mcp_runtime_visible)),
        "snapshot_git_common_dir": str(snapshot_git_common) if snapshot_git_common else None,
        "execution_kind": execution_kind,
    })
