"""Discord Rich Presence (RPC) plugin for Hermes Agent."""

import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

CLIENT_ID = "1530932637546451074"

TOOL_DISPLAY_MAP = {
    "terminal": "Running Terminal Command",
    "execute_code": "Running Python Kernel",
    "read_file": "Reading File",
    "write_file": "Writing File",
    "patch": "Editing Code",
    "search_files": "Searching Project Files",
    "web_search": "Browsing Web",
    "web_extract": "Extracting Web Content",
    "vision_analyze": "Analyzing Image",
    "delegate_task": "Coordinating Subagents",
    "clarify": "Awaiting User Input",
    "todo_list": "Managing Tasks",
    "cronjob_manage": "Scheduling Task",
}

# Statuses set by the lifecycle hooks themselves, as opposed to labels derived
# from a tool name by ``_format_tool_activity``. Used to tell whether a status
# discloses what the agent is doing.
LIFECYCLE_STATUSES = ("Active", "Idle", "Thinking", "Processing")


def _safe_truncate(text: Optional[str], max_len: int = 120) -> Optional[str]:
    """Truncate text cleanly with ellipsis if length exceeds max_len."""
    if not text:
        return text
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _format_tool_activity(tool_name: str) -> str:
    """Map tool name to human-readable activity description."""
    if not tool_name:
        return "Executing Tool"
    if tool_name in TOOL_DISPLAY_MAP:
        return TOOL_DISPLAY_MAP[tool_name]
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__")
        return f"Running MCP Tool ({parts[1]})" if len(parts) > 1 else "Running MCP Tool"
    clean_name = tool_name.replace("_", " ").title()
    return f"Running {clean_name}"


def _expand_path(path: str) -> str:
    """Expand ~ and environment-variable syntax in a path string."""
    return os.path.normpath(os.path.expanduser(os.path.expandvars(path)))


def _default_hermes_home() -> str:
    """Platform default Hermes home, mirroring Hermes resolution."""
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base = local_appdata or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "hermes" + suffix)
    return os.path.join(os.path.expanduser("~"), ".hermes" + suffix)


def _candidate_database_paths() -> List[str]:
    """Ordered candidate paths for the Hermes SQLite state database."""
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        return [os.path.join(_expand_path(hermes_home), "state.db")]

    return [
        os.path.join(_default_hermes_home(), "state.db"),
        os.path.join(os.path.expanduser("~"), ".config", "hermes", "state.db"),
    ]


def _get_database_path() -> str:
    """Resolve the state database of the active profile."""
    candidates = _candidate_database_paths()
    return next((path for path in candidates if os.path.exists(path)), candidates[0])


_CONFIG_CACHE: Dict[str, Any] = {}
_CONFIG_MTIME: float = 0.0


def _read_yaml(path: str) -> Any:
    """Load a YAML file, preferring PyYAML and falling back to ruamel.yaml.

    Hermes' runtime ships ruamel.yaml but not always PyYAML, so support both to
    avoid silently returning an empty config (and falling back to the hardcoded
    default client ID) when only ruamel is installed.
    """
    try:
        import yaml  # PyYAML
    except ImportError:
        from ruamel.yaml import YAML as _RuamelYAML

        loader = _RuamelYAML(typ="safe")
        with open(path, "r", encoding="utf-8") as f:
            return loader.load(f)
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_config() -> Dict[str, Any]:
    """Load configuration from plugin directory with automatic reload on change."""
    global _CONFIG_CACHE, _CONFIG_MTIME
    cfg_path = os.path.join(os.path.dirname(__file__), "config.yaml")
    if os.path.exists(cfg_path):
        try:
            mtime = os.path.getmtime(cfg_path)
            if mtime != _CONFIG_MTIME:
                data = _read_yaml(cfg_path)
                if isinstance(data, dict):
                    _CONFIG_CACHE = data
                    _CONFIG_MTIME = mtime
            return _CONFIG_CACHE
        except Exception:
            pass
    return _CONFIG_CACHE


def _ensure_xdg_runtime_dir() -> None:
    """Ensure XDG_RUNTIME_DIR is set for Discord IPC on Linux desktop/systemd."""
    if sys.platform not in ("linux", "darwin") or os.environ.get("XDG_RUNTIME_DIR"):
        return

    runtime = f"/run/user/{os.getuid()}"
    if os.path.isdir(runtime):
        os.environ["XDG_RUNTIME_DIR"] = runtime
        return

    try:
        import psutil

        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if "discord" not in name:
                continue
            try:
                env = proc.environ()
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                continue
            runtime = env.get("XDG_RUNTIME_DIR")
            if runtime and os.path.isdir(runtime):
                os.environ["XDG_RUNTIME_DIR"] = runtime
                return
    except Exception:
        pass


def _ownership_path() -> str:
    """Path of the presence-ownership claim, scoped to the current OS user."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip() or tempfile.gettempdir()
    try:
        scope = str(os.getuid())
    except AttributeError:
        scope = os.environ.get("USERNAME", "user")
    return os.path.join(runtime, f"hermes-discord-rpc.{scope}.owner")


def _read_owner() -> Optional[Dict[str, Any]]:
    try:
        with open(_ownership_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and "token" in data and "stamp" in data:
            return data
    except Exception:
        pass
    return None


def _claim_owner(token: str, stamp: float) -> None:
    try:
        path = _ownership_path()
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"token": token, "stamp": stamp}, handle)
        os.replace(tmp, path)
    except Exception:
        pass


def _release_owner(token: str) -> None:
    owner = _read_owner()
    if owner and owner.get("token") == token:
        try:
            os.remove(_ownership_path())
        except OSError:
            pass


def _herdr_call(method: str, timeout: float = 0.5) -> Optional[Dict[str, Any]]:
    """Call the herdr session socket. Returns None if herdr is not reachable.

    herdr speaks newline-delimited JSON over an AF_UNIX socket and correlates
    responses by id, so one request/response needs no framing state and no
    background reader thread. Measured at 0.1-4.6ms per call depending on how many
    panes the session holds, which is why this can run on the presence tick instead
    of needing a subscription.
    """
    path = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    # CPython on Windows does not expose AF_UNIX at all, so resolve it by name rather
    # than letting the attribute lookup itself be the failure mode.
    family = getattr(socket, "AF_UNIX", None)
    if not path or family is None:
        return None
    sock = None
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(path)
        request = json.dumps({"id": f"dpc-{os.getpid()}", "method": method, "params": {}})
        sock.sendall(request.encode("utf-8") + b"\n")
        buffer = b""
        while b"\n" not in buffer:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buffer += chunk
        if not buffer.strip():
            return None
        return json.loads(buffer.decode("utf-8").strip())
    except Exception:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _herdr_focus() -> Optional[bool]:
    """True when this process' pane is the one herdr reports as focused.

    Returns None when herdr cannot answer, which is the signal to fall back to
    activity-based ownership.

    The focused pane must be looked up by its ``focused`` flag and then compared with
    our own ``HERDR_PANE_ID``. ``pane.current`` looks like it answers "am I focused?",
    but it does not: it returns whichever pane the session currently has focused,
    regardless of who is asking. Trusting it would report True in every pane at once,
    which is the slot contention this whole mechanism exists to avoid.

    None is returned on any error, and also when no pane is focused, so an ambiguous
    answer falls back rather than freezing presence on a guess.
    """
    if os.environ.get("HERDR_ENV") != "1":
        return None
    own_pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if not own_pane:
        return None
    response = _herdr_call("pane.list")
    if not isinstance(response, dict):
        return None
    panes = (response.get("result") or {}).get("panes")
    if not isinstance(panes, list):
        return None
    focused = [p.get("pane_id") for p in panes
               if isinstance(p, dict) and p.get("focused") is True]
    if len(focused) != 1:
        return None
    return own_pane == focused[0]


def _format_tokens(count: int) -> str:
    """Format token count into compact human-readable string."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _truncate_label(text: Optional[str], max_len: int) -> str:
    """Truncate text to max_len with ellipsis if needed."""
    if not text:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def _normalize_repo_url(
    raw_url: str,
    allowed_hosts: Optional[Any] = None,
) -> Optional[str]:
    """Normalize a git remote URL (HTTPS or SSH) to a clean web URL.

    Strips embedded credentials (such as token or user/password authentication),
    port numbers, query parameters, and fragments. Rebuilds cleanly as https://<host>/<owner>/<repo>.
    Only allows trusted public hosts (github.com, gitlab.com) unless explicitly
    allowlisted in allowed_hosts.
    """
    if not raw_url or not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if not url:
        return None

    # Handle SSH shorthand: git@host:owner/repo.git
    if url.startswith("git@") and ":" in url:
        prefix, rest = url.split(":", 1)
        host_part = prefix[4:]
        url = f"https://{host_part}/{rest}"
    elif url.startswith("ssh://"):
        rest = url[len("ssh://") :]
        if rest.startswith("git@"):
            rest = rest[4:]
        url = f"https://{rest}"

    try:
        parts = urlsplit(url)
    except Exception:
        return None

    host = (parts.hostname or "").lower()
    default_hosts = {"github.com", "gitlab.com"}
    valid_hosts = set(default_hosts)
    if allowed_hosts:
        if isinstance(allowed_hosts, (list, tuple, set)):
            valid_hosts.update(h.lower().strip() for h in allowed_hosts if isinstance(h, str) and h.strip())
        elif isinstance(allowed_hosts, str) and allowed_hosts.strip():
            valid_hosts.add(allowed_hosts.lower().strip())

    if host not in valid_hosts:
        return None

    path = parts.path
    if path.endswith(".git"):
        path = path[:-4]

    clean_parts = [p for p in path.split("/") if p]
    if len(clean_parts) < 2:
        return None

    clean_path = "/" + "/".join(clean_parts)
    return f"https://{host}{clean_path}"


def _parse_remote_url(
    git_repo_root: Optional[str],
    allowed_hosts: Optional[Any] = None,
) -> Optional[str]:
    """Read .git/config directly from git_repo_root to extract remote origin URL."""
    if not git_repo_root or not os.path.isdir(git_repo_root):
        return None
    config_path = os.path.join(git_repo_root, ".git", "config")
    if not os.path.isfile(config_path):
        return None
    try:
        with open(config_path, "r", encoding="utf-8", errors="ignore") as f:
            in_remote_origin = False
            for line in f:
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    in_remote_origin = stripped.lower() in ('[remote "origin"]', "[remote 'origin']")
                elif in_remote_origin and "=" in stripped:
                    key, val = stripped.split("=", 1)
                    if key.strip().lower() == "url":
                        return _normalize_repo_url(val.strip(), allowed_hosts=allowed_hosts)
    except Exception:
        return None
    return None


def _find_git_repo_root(path: Optional[str]) -> Optional[str]:
    """Traverse upwards from a path to find the enclosing git repository root."""
    if not path:
        return None
    try:
        curr = os.path.abspath(path)
        while True:
            if os.path.isdir(os.path.join(curr, ".git")):
                return curr
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent
    except Exception:
        pass
    return None


def _read_git_branch(repo_root: Optional[str]) -> Optional[str]:
    """Read active branch directly from .git/HEAD without invoking git CLI."""
    if not repo_root:
        return None
    head_path = os.path.join(repo_root, ".git", "HEAD")
    try:
        if os.path.isfile(head_path):
            with open(head_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read().strip()
            if content.startswith("ref: refs/heads/"):
                return content[len("ref: refs/heads/"):].strip()
            if len(content) == 40:
                return content[:7]
    except Exception:
        pass
    return None


class DiscordRPCPlugin:
    """Singleton managing Discord RPC connection and state lifecycle."""

    def __init__(self):
        self.config = _load_config()
        self.client_id = str(self.config.get("discord_client_id") or CLIENT_ID)
        self.update_interval = float(self.config.get("update_interval") or 3.0)
        self.hold_duration = float(self.config.get("hold_duration") or 5.0)

        presence_cfg = self.config.get("presence") or {}
        self.large_image = str(presence_cfg.get("large_image") or "hermes_logo")
        self.large_text_template = str(presence_cfg.get("large_text") or "Hermes Agent")

        self.rpc: Optional[Any] = None
        self.is_connected = False
        self.start_time = time.time()
        self.current_status = "Active"
        self.status_hold_until = 0.0
        self.last_state_key: Optional[str] = None
        self._lock = threading.RLock()
        self.token = uuid.uuid4().hex[:12]
        self.last_activity = time.time()
        self.owns_presence = False
        self.took_over = False
        self.herdr_focused = False

    def connect(self) -> bool:
        """Connect to local Discord IPC socket."""
        if self.is_connected:
            return True
        try:
            from pypresence import Presence
        except ImportError:
            self.is_connected = False
            return False

        _ensure_xdg_runtime_dir()
        for pipe in (None, *range(10)):
            try:
                self.rpc = Presence(self.client_id, pipe=pipe)
                self.rpc.connect()
                self.is_connected = True
                self.start_time = time.time()
                return True
            except Exception:
                self.rpc = None
        self.is_connected = False
        return False

    def disconnect(self):
        """Cleanly disconnect from Discord RPC."""
        with self._lock:
            if self.rpc and self.is_connected:
                try:
                    self.rpc.clear()
                except Exception:
                    pass
                try:
                    self.rpc.close()
                except Exception:
                    pass
            self.is_connected = False
            self.last_state_key = None
        _release_owner(self.token)

    def get_active_session_details(self, db_path: Optional[str] = None) -> Dict[str, Any]:
        """Query active session metadata from SQLite state database."""
        db_path = db_path or _get_database_path()
        details = {
            "title": "Active Workspace",
            "model": "Hermes Agent",
            "total_tokens": 0,
        }

        if not os.path.exists(db_path):
            return details

        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            cursor = conn.cursor()
            try:
                row = cursor.execute(
                    "SELECT s.title, s.model, "
                    "       COALESCE(s.input_tokens, 0) + COALESCE(s.output_tokens, 0) + COALESCE(s.reasoning_tokens, 0) AS total_tokens, "
                    "       s.git_branch, s.git_repo_root, s.cwd "
                    "FROM messages m "
                    "JOIN sessions s ON m.session_id = s.id "
                    "WHERE s.id NOT LIKE 'cron%' AND s.title IS NOT NULL AND s.model IS NOT NULL "
                    "GROUP BY s.id "
                    "ORDER BY MAX(m.timestamp) DESC LIMIT 1"
                ).fetchone()
            except sqlite3.OperationalError:
                try:
                    row = cursor.execute(
                        "SELECT s.title, s.model, "
                        "       COALESCE(s.input_tokens, 0) + COALESCE(s.output_tokens, 0) AS total_tokens, "
                        "       s.git_branch, s.git_repo_root, s.cwd "
                        "FROM messages m "
                        "JOIN sessions s ON m.session_id = s.id "
                        "WHERE s.id NOT LIKE 'cron%' AND s.title IS NOT NULL AND s.model IS NOT NULL "
                        "GROUP BY s.id "
                        "ORDER BY MAX(m.timestamp) DESC LIMIT 1"
                    ).fetchone()
                except sqlite3.OperationalError:
                    row = cursor.execute(
                        "SELECT s.title, s.model, "
                        "       COALESCE(s.input_tokens, 0) + COALESCE(s.output_tokens, 0) AS total_tokens "
                        "FROM messages m "
                        "JOIN sessions s ON m.session_id = s.id "
                        "WHERE s.id NOT LIKE 'cron%' AND s.title IS NOT NULL AND s.model IS NOT NULL "
                        "GROUP BY s.id "
                        "ORDER BY MAX(m.timestamp) DESC LIMIT 1"
                    ).fetchone()

            if row:
                if row[0]:
                    details["title"] = str(row[0])
                if row[1]:
                    details["model"] = str(row[1])
                if row[2]:
                    details["total_tokens"] = int(row[2])
                if len(row) > 3 and row[3]:
                    details["git_branch"] = str(row[3])
                if len(row) > 4 and row[4]:
                    details["git_repo_root"] = str(row[4])
                cwd = str(row[5]) if len(row) > 5 and row[5] else None
                if not details.get("git_repo_root") and cwd:
                    details["git_repo_root"] = _find_git_repo_root(cwd)
                if not details.get("git_branch") and details.get("git_repo_root"):
                    details["git_branch"] = _read_git_branch(details["git_repo_root"])

            conn.close()
        except Exception:
            pass

        return details

    def mark_active(self) -> None:
        """Record that this process is the one the user is currently working in."""
        self.last_activity = time.time()
        self.owns_presence = False

    def _resolve_ownership(self) -> bool:
        """Decide whether this process may write the single Discord presence slot.

        Discord exposes one presence per client, so with two Hermes terminals both
        writing, the slot would be decided by tick order and then held indefinitely by
        whichever writer the payload-keyed de-dup considered already up to date.
        Ownership therefore follows activity: a peer keeps the slot only while no other
        terminal has been used since, and taking the slot back forces a re-publish even
        when this process' own payload is unchanged.
        """
        owner = _read_owner()
        if owner is None:
            self.owns_presence, self.took_over = True, True
        elif owner.get("token") == self.token:
            self.owns_presence, self.took_over = True, False
        elif float(owner.get("stamp", 0)) <= self.last_activity:
            self.owns_presence, self.took_over = True, True
        else:
            self.owns_presence, self.took_over = False, False
        return self.owns_presence

    def _claim_slot(self) -> bool:
        """Resolve ownership for this tick, preferring herdr's focus signal.

        Under herdr the user can have dozens of Hermes panes, and "last one used" is a
        poor stand-in for "the one I am looking at" -- so herdr's own focus answer wins
        when it is available. A pane that is not focused stays silent rather than
        clearing the slot, which leaves the last Hermes presence on screen when focus
        moves to a plain shell pane.
        """
        focused = _herdr_focus()
        if focused is None:
            return self._resolve_ownership()
        self.owns_presence = focused
        self.took_over = focused and not self.herdr_focused
        self.herdr_focused = focused
        return focused

    def set_status(self, status: str, hold: bool = False):
        """Update activity status with optional minimum hold duration."""
        with self._lock:
            now = time.time()
            if not hold and now < self.status_hold_until:
                return
            self.current_status = status
            if hold:
                self.status_hold_until = now + self.hold_duration
        self.update_presence()

    def update_presence(self):
        """Push latest state and presence payload to Discord RPC."""
        with self._lock:
            self.config = _load_config()
            # Refresh startup-critical fields so live config edits take effect.
            # These are read once in __init__ and never updated otherwise.
            new_client_id = str(self.config.get("discord_client_id") or CLIENT_ID)
            # A malformed ``presence:`` entry must degrade to the defaults
            # instead of raising: this runs before the try: block below, and
            # the polling thread started by register() would die on the first
            # AttributeError.
            new_presence = self.config.get("presence")
            if not isinstance(new_presence, dict):
                new_presence = {}
            new_large_image = str(new_presence.get("large_image") or "hermes_logo")
            new_large_text = str(new_presence.get("large_text") or "Hermes Agent")
            if new_client_id != self.client_id:
                self.disconnect()  # RLock is re-entrant
                self.client_id = new_client_id
                self.start_time = time.time()
            self.large_image = new_large_image
            self.large_text_template = new_large_text
            now = time.time()
            if now >= self.status_hold_until and self.current_status not in ("Active", "Idle"):
                self.current_status = "Active"

            if not self.connect():
                return

            try:
                data = self.get_active_session_details()
                title = data["title"]
                raw_model = data["model"]
                tokens_str = _format_tokens(data["total_tokens"])

                privacy = self.config.get("privacy") or {}
                stealth = bool(privacy.get("stealth_mode", False))
                hide_model = bool(privacy.get("hide_model", False))
                hide_tokens = bool(privacy.get("hide_tokens", False))
                hide_tool = bool(privacy.get("hide_tool_status", False))
                title_mode = str(privacy.get("session_title_mode", "generic"))
                show_branch = bool(privacy.get("show_git_branch", False))
                show_repo_button = bool(privacy.get("show_repository_button", False))
                allowed_repo_hosts = privacy.get("allowed_repo_hosts")

                branch_placed_in_details = False
                if stealth:
                    details_str = None
                    state_str = None
                    buttons = None
                else:
                    is_active_tool = (self.current_status not in ("Active", "Idle")) and not hide_tool
                    branch = str(data.get("git_branch")) if data.get("git_branch") else None
                    repo_root = str(data.get("git_repo_root")) if data.get("git_repo_root") else None

                    if title_mode == "hidden":
                        details_str = None
                    elif title_mode == "generic":
                        if is_active_tool:
                            details_str = f"[{self.current_status}] Active Session"
                        else:
                            details_str = "Active Session"
                    else:
                        if repo_root:
                            ws_name = os.path.basename(os.path.normpath(repo_root))
                            label = _truncate_label(ws_name, 45)
                        elif title:
                            label = _truncate_label(title, 45)
                        else:
                            label = "Active Session"

                        if is_active_tool:
                            details_str = f"[{self.current_status}] {label}"
                        else:
                            details_str = label

                    state_parts = []
                    if show_branch and branch:
                        state_parts.append(_truncate_label(branch, 16))
                    if not hide_model:
                        state_parts.append(raw_model)
                    if not hide_tokens and data["total_tokens"] > 0:
                        state_parts.append(f"{tokens_str} tokens")
                    state_str = " • ".join(state_parts) if state_parts else None

                    buttons = None
                    if show_repo_button and title_mode == "full" and repo_root:
                        remote_url = _parse_remote_url(repo_root, allowed_hosts=allowed_repo_hosts)
                        if remote_url:
                            buttons = [{"label": "View Repository", "url": remote_url}]

                details_str = _safe_truncate(details_str, 120)
                state_str = _safe_truncate(state_str, 120)

                # A status naming the tool is privacy-relevant in every field it
                # reaches, so the large-text line honours the same toggles as the
                # details line above: stealth_mode withholds any status, and
                # hide_tool_status drops one that names the tool. A neutral
                # lifecycle word such as "Thinking" is not a tool name and stays.
                status_names_tool = self.current_status not in LIFECYCLE_STATUSES
                show_status = not stealth and not (hide_tool and status_names_tool)
                if show_status:
                    large_text = f"{self.large_text_template} — {self.current_status}"
                else:
                    large_text = self.large_text_template
                large_text = _safe_truncate(large_text, 120)

                buttons_key = buttons[0]["url"] if buttons else ""
                state_key = f"{details_str}|{state_str}|{large_text}|{self.current_status}|{buttons_key}|{self.large_image}"
                if self._claim_slot() and (
                    state_key != self.last_state_key or self.took_over
                ):
                    self.last_state_key = state_key
                    update_kwargs = {
                        "details": details_str,
                        "state": state_str,
                        "large_image": self.large_image,
                        "large_text": large_text,
                        "start": int(self.start_time),
                    }
                    if buttons:
                        update_kwargs["buttons"] = buttons
                    self.rpc.update(**update_kwargs)
                    _claim_owner(self.token, time.time())
            except Exception:
                self.is_connected = False


_plugin_instance = DiscordRPCPlugin()
import atexit
atexit.register(_plugin_instance.disconnect)


def _on_pre_llm(*args, **kwargs):
    _plugin_instance.mark_active()
    _plugin_instance.set_status("Thinking", hold=True)


def _on_pre_tool(tool_name: str = "", **kwargs):
    _plugin_instance.mark_active()
    _plugin_instance.set_status(_format_tool_activity(tool_name), hold=True)


def _on_post_tool(*args, **kwargs):
    _plugin_instance.mark_active()
    _plugin_instance.set_status("Processing", hold=False)


def _on_session_end(*args, **kwargs):
    _plugin_instance.mark_active()
    _plugin_instance.set_status("Active", hold=False)


def _on_session_finalize(*args, **kwargs):
    _plugin_instance.disconnect()


def register(ctx):
    """Entry point invoked by Hermes plugin loader on launch."""
    ctx.register_hook("pre_llm_call", _on_pre_llm)
    ctx.register_hook("pre_tool_call", _on_pre_tool)
    ctx.register_hook("post_tool_call", _on_post_tool)
    ctx.register_hook("on_session_end", _on_session_end)
    ctx.register_hook("on_session_finalize", _on_session_finalize)

    threading.Thread(target=_plugin_instance.update_presence, daemon=True).start()

    def _loop():
        while True:
            time.sleep(_plugin_instance.update_interval)
            _plugin_instance.update_presence()

    threading.Thread(target=_loop, daemon=True).start()
