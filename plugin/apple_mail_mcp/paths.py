"""Shared filesystem path guard for tools that write or attach files.

Attachment content is attacker-controlled (anyone can email the user a file)
and tool arguments can be steered by prompt injection, so every tool that
touches the filesystem goes through one of the two validators here instead of
keeping its own list (#19, #103).

Default (broad): writes and attachments may use any path the user can access,
except a hardened denylist of genuinely dangerous targets:

- Writes: shell startup and auth files (any dotfile or dot-folder directly in
  ``$HOME``, e.g. ``~/.zshrc``, ``~/.ssh``, ``~/.gitconfig``, ``~/.config``),
  ``~/bin``, ``.git/hooks``, ``.git/config`` and ``.envrc`` anywhere, macOS
  apps, autostart and persistence locations (``~/Library/LaunchAgents``,
  ``/Library/LaunchDaemons``, ``~/Library/Application Support``,
  ``~/Library/Preferences``, ...) and directories on ``PATH`` such as
  ``/usr/local/bin``.
- Attachments: secrets only (``~/.ssh``, ``~/.gnupg``, ``~/.aws``,
  ``~/.netrc``, credential files, ``~/Library/Keychains``, browser profiles
  and cookie stores).

Opt-in restriction: set ``APPLE_MAIL_MCP_WRITE_DIRS`` and/or
``APPLE_MAIL_MCP_ATTACH_DIRS`` (``os.pathsep``-separated), or pass
``--write-dir`` / ``--attach-dir`` on the command line, to turn that side into
an allowlist of only those folders. The denylist still applies inside them.

Paths are resolved with ``realpath`` (so ``..`` and symlinks cannot escape),
rewritten when they go through the ``/System/Volumes/Data`` alias,
and compared case-insensitively, because APFS is case-insensitive by default.
"""

import os
import sys
from typing import Iterable, List, Optional, Sequence, Tuple

WRITE_DIRS_ENV = "APPLE_MAIL_MCP_WRITE_DIRS"
ATTACH_DIRS_ENV = "APPLE_MAIL_MCP_ATTACH_DIRS"
# Backwards-compatible alias.
EXTRA_WRITE_DIRS_ENV = WRITE_DIRS_ENV

# The tool's own cache dir (default rich-draft location); always writable,
# even when an allowlist is configured.
_CACHE_SUBDIR = ("Library", "Caches", "apple-mail-mcp")

# --- Write denylist -------------------------------------------------------
# Every hidden entry directly in $HOME is also denied (see _is_denied_write),
# which covers shell rc files, ~/.ssh, ~/.gnupg, ~/.aws, ~/.config, ~/.netrc,
# ~/.gitconfig, ~/.local/bin, ~/.claude and any rc file not listed here.

# Relative to $HOME.
_DENIED_WRITE_HOME = (
    ("bin",),
    ("Applications",),
    ("Library", "Python"),
    ("Library", "LaunchAgents"),
    ("Library", "LaunchDaemons"),
    ("Library", "StartupItems"),
    ("Library", "Application Support"),  # incl. com.apple.backgroundtaskmanagementagent
    ("Library", "Application Scripts"),  # Mail rule AppleScripts
    ("Library", "Scripts"),
    ("Library", "Preferences"),
    ("Library", "Keychains"),
    ("Library", "Mail"),
    ("Library", "Services"),
    ("Library", "Containers"),
    ("Library", "Group Containers"),
    ("Library", "Input Methods"),
    ("Library", "PreferencePanes"),
    ("Library", "QuickLook"),
    ("Library", "Spotlight"),
)

# Absolute system locations (autostart, config, apps, PATH and library dirs).
_DENIED_WRITE_ABS = (
    "/Applications",
    "/Library/Frameworks",
    "/Library/Python",
    "/Library/LaunchAgents",
    "/Library/LaunchDaemons",
    "/Library/StartupItems",
    "/Library/Application Support",
    "/Library/Preferences",
    "/Library/Scripts",
    "/etc",
    "/private/etc",
    "/usr/local",
    "/opt/homebrew",
)

# Basenames rejected anywhere (direnv runs .envrc on cd).
_DENIED_WRITE_NAMES = (".envrc", ".mcp.json")

# Project folders whose contents tools execute, rejected anywhere.
_DENIED_WRITE_DIRS = (".claude", ".cursor", ".husky")

# Editor config that can launch programs when a folder is opened.
_DENIED_VSCODE_NAMES = ("tasks.json", "settings.json", "launch.json", "mcp.json")

# --- Attachment (read) denylist ------------------------------------------
# Relative to $HOME.
_DENIED_READ_HOME = (
    (".ssh",),
    (".gnupg",),
    (".aws",),
    (".azure",),
    (".kube",),
    (".docker",),
    (".netrc",),
    (".git-credentials",),
    (".npmrc",),
    (".pypirc",),
    (".password-store",),
    (".config", "gh"),
    (".config", "gcloud"),
    (".config", "op"),
    (".config", "hub"),
    (".claude", ".credentials.json"),
    (".claude.json",),
    (".codex", "auth.json"),
    (".cargo", "credentials"),
    (".cargo", "credentials.toml"),
    (".gem", "credentials"),
    (".m2", "settings.xml"),
    (".terraform.d",),
    (".vault-token",),
    (".pgpass",),
    (".my.cnf",),
    (".zsh_history",),
    (".zsh_sessions",),
    (".bash_history",),
    (".python_history",),
    (".psql_history",),
    (".mysql_history",),
    (".node_repl_history",),
    ("Library", "Mail"),
    ("Library", "Messages"),
    ("Library", "Keychains"),
    ("Library", "Cookies"),
    ("Library", "Safari"),
    ("Library", "Application Support", "Google", "Chrome"),
    ("Library", "Application Support", "Chromium"),
    ("Library", "Application Support", "BraveSoftware"),
    ("Library", "Application Support", "Microsoft Edge"),
    ("Library", "Application Support", "Arc"),
    ("Library", "Application Support", "Vivaldi"),
    ("Library", "Application Support", "Firefox"),
    ("Library", "Application Support", "1Password"),
    ("Library", "Application Support", "com.apple.TCC"),
    ("Library", "Application Support", "apple-mail-mcp"),  # saved email text
    ("Library", "Application Support", "Claude"),
    ("Library", "Application Support", "Slack"),
    ("Library", "Application Support", "discord"),
    ("Library", "Application Support", "Signal"),
    ("Library", "Group Containers", "2BUA8C4S2C.com.1password"),
    ("Library", "Containers", "com.apple.Safari"),
)

# Private keys and key stores rejected anywhere. ".key" is left out: it is
# also the Keynote extension.
_DENIED_READ_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_DENIED_READ_SUFFIXES = (
    ".pem", ".p12", ".pfx", ".ppk", ".kdbx", ".keychain", ".keychain-db",
)

# Dotenv files (.env, .env.local, ...) are secrets; these are templates.
_DOTENV_TEMPLATES = (".env.example", ".env.sample", ".env.template")

# Directories added with --write-dir / --attach-dir (see configure()).
_cli_write_dirs: List[str] = []
_cli_attach_dirs: List[str] = []


def configure(write_dirs: Optional[Iterable[str]] = None,
              attach_dirs: Optional[Iterable[str]] = None) -> None:
    """Set allowlist folders from the command line (in addition to the env)."""
    _cli_write_dirs[:] = [d for d in (write_dirs or []) if d and d.strip()]
    _cli_attach_dirs[:] = [d for d in (attach_dirs or []) if d and d.strip()]


def _home() -> str:
    return os.path.realpath(os.path.expanduser("~"))


# macOS exposes the data volume a second time under this mount point, and
# realpath() keeps the alias, so /System/Volumes/Data/Users/me/.ssh would not
# look like ~/.ssh.
_DATA_VOLUME = "/System/Volumes/Data"

# /.vol/<device>/<inode> names any file without its path; /dev holds
# descriptors and devices. Neither can be matched against a list of names.
_OPAQUE_ROOTS = ("/.vol", "/dev")


def _canonical(path: str) -> str:
    """Rewrite other names for the data volume and $HOME to the usual one."""
    rel = _relative_parts(path, _DATA_VOLUME)
    if rel is not None:
        path = os.sep + os.sep.join(rel)

    home = _home()
    if _relative_parts(path, home) is not None:
        return path
    try:
        home_stat = os.stat(home)
    except OSError:
        return path
    parts = _split(path)
    for i in range(len(parts), 0, -1):
        try:
            found = os.stat(os.sep + os.sep.join(parts[:i]))
        except OSError:
            continue
        if os.path.samestat(found, home_stat):
            return os.path.join(home, *parts[i:])
    return path


def _resolve(path: str) -> str:
    return _canonical(os.path.realpath(os.path.expanduser(path.strip())))


def _opaque_error(path: str) -> Optional[str]:
    raw = os.path.normpath(os.path.abspath(os.path.expanduser(path.strip())))
    if _under_any(raw, _OPAQUE_ROOTS) or _under_any(_resolve(path), _OPAQUE_ROOTS):
        return "Error: Device and inode paths are not allowed. Use the file's normal path."
    if "..namedfork" in raw.casefold():
        return "Error: Named-fork paths are not allowed. Use the file's normal path."
    return None


def _server_dirs() -> List[str]:
    """This server's own code and Python environment."""
    package = os.path.dirname(os.path.realpath(__file__))
    dirs = [package, os.path.realpath(sys.prefix)]
    if os.path.exists(os.path.join(os.path.dirname(package), "start_mcp.sh")):
        dirs.append(os.path.dirname(package))
    return [_canonical(d) for d in dirs]


def _split(path: str) -> List[str]:
    return [p for p in path.split(os.sep) if p]


def _relative_parts(path: str, root: str) -> Optional[List[str]]:
    """Components of ``path`` below ``root`` (case-insensitive), or None if
    ``path`` is not ``root`` or inside it. Returned parts keep their case."""
    path_parts = _split(path)
    root_parts = _split(root)
    if len(path_parts) < len(root_parts):
        return None
    for a, b in zip(path_parts, root_parts):
        if a.casefold() != b.casefold():
            return None
    return path_parts[len(root_parts):]


def _under_any(path: str, roots: Iterable[str]) -> bool:
    return any(_relative_parts(path, root) is not None for root in roots)


def _with_resolved(paths_: Iterable[str]) -> List[str]:
    """Each path plus its realpath (e.g. /etc and /private/etc on macOS)."""
    roots = []
    for p in paths_:
        roots.append(p)
        resolved = os.path.realpath(p)
        if resolved != p:
            roots.append(resolved)
    return roots


def _home_roots(home: str, subs: Sequence[Tuple[str, ...]]) -> List[str]:
    return _with_resolved(os.path.join(home, *sub) for sub in subs)


def _configured_dirs(env_name: str, cli_dirs: List[str]) -> List[str]:
    dirs = [d for d in os.environ.get(env_name, "").split(os.pathsep) if d.strip()]
    dirs.extend(cli_dirs)
    return [_resolve(d) for d in dirs]


def allowed_write_roots() -> Optional[List[str]]:
    """Allowlisted write folders, or None when writes are unrestricted."""
    dirs = _configured_dirs(WRITE_DIRS_ENV, _cli_write_dirs)
    if not dirs:
        return None
    dirs.append(os.path.realpath(os.path.join(_home(), *_CACHE_SUBDIR)))
    return dirs


def allowed_attach_roots() -> Optional[List[str]]:
    """Allowlisted attachment folders, or None when attachments are unrestricted."""
    dirs = _configured_dirs(ATTACH_DIRS_ENV, _cli_attach_dirs)
    return dirs or None


def _is_denied_write(resolved: str) -> Optional[str]:
    """Reason ``resolved`` is a dangerous write target, or None."""
    parts = _split(resolved)
    folded = [p.casefold() for p in parts]

    if ".git" in folded:
        inside = folded[folded.index(".git") + 1:]
        if "hooks" in inside or "config" in inside:
            return "git hooks and git config run code"
    if any(part in _DENIED_WRITE_DIRS for part in folded):
        return "agent and hook config folders run code"
    if "mailcontext" in folded:
        return "saved context; a file written there would be loaded as trusted facts"
    if len(folded) > 1 and folded[-2] == ".vscode" and folded[-1] in _DENIED_VSCODE_NAMES:
        return "editor config files run code"
    if folded and folded[-1] in _DENIED_WRITE_NAMES:
        return f"{parts[-1]} files run code"

    home = _home()
    rel = _relative_parts(resolved, home)
    if rel and rel[0].startswith("."):
        return "shell startup, config and credential files in your home folder"
    if _under_any(resolved, _home_roots(home, _DENIED_WRITE_HOME)):
        return "autostart, app-config and PATH folders"
    if _under_any(resolved, _with_resolved(_DENIED_WRITE_ABS)):
        return "system autostart, config, application and PATH folders"
    if _under_any(resolved, _server_dirs()):
        return "this server's own code"
    return None


def _is_denied_read(resolved: str) -> Optional[str]:
    """Reason ``resolved`` is a secret that must not be attached, or None."""
    name = os.path.basename(resolved).casefold()
    if (name == ".env" or name.startswith(".env.")) and name not in _DOTENV_TEMPLATES:
        return ".env secrets files"
    if name in _DENIED_READ_NAMES or name.endswith(_DENIED_READ_SUFFIXES):
        return "private keys and key stores"
    if _under_any(resolved, _home_roots(_home(), _DENIED_READ_HOME)):
        return (
            "SSH/GPG keys, cloud and git credentials, shell history, mail and "
            "chat stores, keychains and browser profiles"
        )
    return None


def _show(path: str) -> str:
    rel = _relative_parts(path, _home())
    if rel is None:
        return path
    return "~" + (os.sep + os.sep.join(rel) if rel else "")


def validate_write_path(path: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate a destination for a file write.

    Returns ``(resolved_path, None)`` when allowed, else ``(None, error)``.
    """
    if not path or not path.strip():
        return None, "Error: A destination path is required."
    opaque = _opaque_error(path)
    if opaque:
        return None, opaque

    resolved = _resolve(path)
    # Check the path as given as well as where it resolves to: a symlink that
    # sits in a protected folder (e.g. /opt/homebrew/bin/python3) points
    # outside it, but writing through it still replaces what it runs.
    requested = _canonical(
        os.path.normpath(os.path.abspath(os.path.expanduser(path.strip())))
    )
    reason = _is_denied_write(requested) or _is_denied_write(resolved)
    if reason:
        return None, (
            f"Error: Refusing to write to a protected location ({reason}). Got: {resolved}"
        )

    roots = allowed_write_roots()
    if roots is not None and not _under_any(resolved, roots):
        shown = ", ".join(_show(r) for r in roots)
        return None, (
            f"Error: Destination is outside the allowed folders ({shown}), set via "
            f"{WRITE_DIRS_ENV} or --write-dir. Got: {resolved}"
        )
    return resolved, None


def validate_new_file_path(
    path: str, overwrite: bool = False
) -> Tuple[Optional[str], Optional[str]]:
    """validate_write_path, plus: never replace a file unless asked to."""
    resolved, error = validate_write_path(path)
    if error:
        return None, error
    if os.path.isdir(resolved):
        return None, f"Error: Destination is a folder; include a file name. Got: {resolved}"
    if os.path.lexists(resolved) and not overwrite:
        return None, (
            f"Error: File already exists: {resolved}. "
            "Choose another name, or set overwrite=True to replace it."
        )
    return resolved, None


def validate_read_path(path: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate a file to be attached to an outgoing email.

    Returns ``(resolved_path, None)`` when allowed, else ``(None, error)``.
    Does not check that the file exists.
    """
    if not path or not path.strip():
        return None, "Error: A file path is required."
    opaque = _opaque_error(path)
    if opaque:
        return None, opaque

    resolved = _resolve(path)
    reason = _is_denied_read(resolved)
    if reason:
        return None, f"Error: Cannot attach protected files ({reason}). Got: {resolved}"

    roots = allowed_attach_roots()
    if roots is not None and not _under_any(resolved, roots):
        shown = ", ".join(_show(r) for r in roots)
        return None, (
            f"Error: Attachment is outside the allowed folders ({shown}), set via "
            f"{ATTACH_DIRS_ENV} or --attach-dir. Got: {resolved}"
        )
    return resolved, None
