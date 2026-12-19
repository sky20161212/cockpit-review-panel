"""Single-user local panel instance coordination.

The panel is intentionally a loopback service.  This module keeps the small
amount of state needed to find an existing service in a DPAPI-protected file.
The URL fragment is kept in memory and is never written to an unprotected file
or included in status values.

``ctx`` is a mapping used by the main script.  It may provide ``HOME``,
``APP_VERSION``/``version``, ``ROOT``/``install_id``, ``user``, ``seal`` and
``unseal`` overrides, and an ``open_browser`` callback.  The overrides make
the module straightforward to exercise without starting a real panel.
"""

from __future__ import annotations

import contextlib
import ctypes
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import webbrowser


APP_VERSION = None
_STATE_PREFIX = "cockpit-panel-instance-v1"
_MOD_LOCK = threading.RLock()
_LOCKS: dict[str, threading.RLock] = {}
_MODES = {"read": "read-only", "readonly": "read-only", "read_only": "read-only",
          "read-only": "read-only", "ro": "read-only", "write": "write",
          "rw": "write", "readwrite": "write"}


def _get(ctx, name, default=None):
    if isinstance(ctx, dict):
        return ctx.get(name, default)
    return getattr(ctx, name, default)


def normalize_mode(mode: str | None) -> str:
    value = str(mode or "read-only").strip().lower()
    try:
        return _MODES[value]
    except KeyError:
        raise ValueError("mode must be read-only or write") from None


def _root(ctx) -> Path:
    value = (_get(ctx, "INSTANCE_HOME") or _get(ctx, "instance_home") or
             _get(ctx, "HOME") or _get(ctx, "home"))
    if value is None:
        value = Path(tempfile.gettempdir()) / "CockpitReviewPanel"
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("instance home must be an absolute path")
    path = path.resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_path(ctx, mode: str, version=None, user=None) -> Path:
    # The mode is selected from a fixed allowlist.  Never interpolate caller
    # supplied strings into a path.  A scope digest prevents a new install or
    # user from replacing an older same-mode record while it is still live.
    version, user, install = _scope(ctx, version, user)
    scope = hashlib.sha256((version + "\0" + user + "\0" + install).encode("utf-8")).hexdigest()[:20]
    return _root(ctx) / ("instance-write-" if mode == "write" else "instance-read-") / (scope + ".bin")


def _lock_for(path: Path) -> threading.RLock:
    key = str(path)
    with _MOD_LOCK:
        return _LOCKS.setdefault(key, threading.RLock())


@contextlib.contextmanager
def _file_lock(path: Path):
    """Process and thread lock around one mode's state file."""
    lock = _lock_for(path)
    with lock:
        marker = path.with_name(path.name + ".lock")
        marker.parent.mkdir(parents=True, exist_ok=True)
        # msvcrt.locking needs a byte-sized region.  Initialize the marker
        # before opening it for locking so concurrent processes never write to
        # an already-open append stream.
        if not marker.exists():
            # Exclusive creation means only one process initializes the byte.
            # A racing opener observes FileExistsError and waits for the
            # creator to finish rather than writing through its lock handle.
            try:
                with marker.open("xb") as initial:
                    initial.write(b"\0")
                    initial.flush()
            except FileExistsError:
                pass
        deadline = time.monotonic() + 1.0
        while (not marker.exists() or marker.stat().st_size < 1) and time.monotonic() < deadline:
            time.sleep(0.01)
        if not marker.exists() or marker.stat().st_size < 1:
            raise RuntimeError("instance state lock unavailable")
        with marker.open("r+b") as stream:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                except OSError as exc:
                    raise RuntimeError("instance state lock unavailable") from exc
            else:
                try:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                except (ImportError, OSError) as exc:
                    raise RuntimeError("instance state lock unavailable") from exc
            try:
                yield
            finally:
                if os.name == "nt":
                    try:
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    except (OSError, UnboundLocalError):
                        pass
                else:
                    try:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                    except (NameError, OSError):
                        pass


def _codec(ctx):
    seal = _get(ctx, "seal")
    unseal = _get(ctx, "unseal")
    private = _get(ctx, "PRIV") or _get(ctx, "privacy")
    if isinstance(private, dict):
        seal = seal or private.get("seal")
        unseal = unseal or private.get("unseal")
    elif private is not None:
        seal = seal or getattr(private, "seal", None)
        unseal = unseal or getattr(private, "unseal", None)
    if seal is None or unseal is None:
        try:
            from . import privacy
        except ImportError:
            # ``instance.py`` is also loaded as a standalone test module.
            import privacy  # type: ignore
        seal = seal or privacy.seal
        unseal = unseal or privacy.unseal
    return seal, unseal


def _scope(ctx, version=None, user=None):
    if version is None:
        version = _get(ctx, "APP_VERSION") or _get(ctx, "version")
    if version is None:
        try:
            from . import runtime
            version = runtime.APP_VERSION
        except ImportError:
            version = "unknown"
    version = str(version)
    user = str(user or _get(ctx, "user") or getpass.getuser())
    install = _get(ctx, "install_id") or _get(ctx, "INSTALL_ID") or _get(ctx, "ROOT")
    install = Path(install).resolve() if install is not None else Path(__file__).resolve().parents[1]
    # Resolve the path, then compare the value rather than relying on a path
    # being safe to concatenate.  The encrypted state keeps these fields private.
    return version, user, str(install)


def _now(ctx, value=None) -> float:
    candidate = value if value is not None else _get(ctx, "now")
    return float(candidate() if callable(candidate) else candidate) if candidate is not None else time.time()


def _pid_live(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) maps to TerminateProcess on some Windows Python
        # builds.  Query the process handle instead and never send a signal.
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
            if not handle:
                return False
            code = ctypes.c_uint32()
            try:
                return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError):
            return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    return True


def _endpoint(value):
    """Return a canonical loopback origin, or ``None`` for an absent endpoint."""
    if value is None:
        return None
    if isinstance(value, dict):
        host, port = value.get("host"), value.get("port")
        if host is None or port is None:
            raise ValueError("endpoint requires host and port")
        value = f"http://{host}:{port}"
    elif isinstance(value, (tuple, list)) and len(value) == 2:
        value = f"http://{value[0]}:{value[1]}"
    if not isinstance(value, str):
        raise ValueError("endpoint must be a loopback URL")
    parsed = urlsplit(value)
    if parsed.scheme != "http" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("endpoint must be a plain HTTP loopback URL")
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1") or parsed.path not in ("", "/"):
        raise ValueError("endpoint must be a loopback URL")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if not port or not 1 <= port <= 65535:
        raise ValueError("endpoint port is invalid")
    host = "127.0.0.1" if parsed.hostname in ("localhost", "127.0.0.1") else "[::1]"
    return f"http://{host}:{port}"


def _endpoint_live(ctx, endpoint) -> bool:
    checker = _get(ctx, "endpoint_live") or _get(ctx, "is_endpoint_live")
    if checker is not None:
        return bool(checker(endpoint))
    if endpoint is None:
        return False
    parsed = urlsplit(endpoint)
    try:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=0.15):
            return True
    except OSError:
        return False


def _encode(ctx, state: dict) -> bytes:
    seal, _ = _codec(ctx)
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    result = seal(raw)
    if not isinstance(result, (bytes, bytearray)):
        raise TypeError("seal must return bytes")
    result = bytes(result)
    prefix = _seal_prefix(ctx)
    if prefix and not result.startswith(prefix):
        raise ValueError("sealed instance state has an unexpected prefix")
    return result


def _decode(ctx, data: bytes) -> dict:
    _, unseal = _codec(ctx)
    prefix = _seal_prefix(ctx)
    if prefix and not data.startswith(prefix):
        raise ValueError("instance state is not sealed")
    raw = unseal(data)
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("instance state is not an object")
    return value


def _seal_prefix(ctx):
    value = _get(ctx, "SEAL_PREFIX") or _get(ctx, "seal_prefix")
    if value is not None:
        return bytes(value)
    private = _get(ctx, "PRIV") or _get(ctx, "privacy")
    if isinstance(private, dict) and private.get("PREFIX") is not None:
        return bytes(private["PREFIX"])
    if private is not None and getattr(private, "PREFIX", None) is not None:
        return bytes(private.PREFIX)
    try:
        from . import privacy
    except ImportError:
        try:
            import privacy  # type: ignore
        except ImportError:
            return b""
    return bytes(getattr(privacy, "PREFIX", b""))


def _read(ctx, path: Path) -> dict | None:
    try:
        return _decode(ctx, path.read_bytes())
    except Exception:
        return None


def _write(ctx, path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + hashlib.sha256(os.urandom(16)).hexdigest()[:12] + ".tmp")
    try:
        with tmp.open("xb") as stream:
            stream.write(_encode(ctx, state))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


class Lease(dict):
    """A non-secret description of the acquired instance.

    The token is deliberately held in a private attribute.  ``repr`` and the
    mapping payload therefore cannot accidentally place it in logs or status
    JSON.
    """

    def __init__(self, *, state_path, state, secret, owner, reused):
        self._secret = secret
        self._state_path = state_path
        self._state = state
        super().__init__(
            mode=state.get("mode"), endpoint=state.get("endpoint"), pid=state.get("pid"),
            version=state.get("version"), reused=bool(reused), owner=bool(owner),
            status=state.get("status", "active"),
        )

    @property
    def secret(self):
        return self._secret

    @property
    def url(self):
        return _url(self["endpoint"], self._secret)

    def __repr__(self):  # pragma: no cover - defensive logging behavior
        return f"Lease({dict.__repr__(self)})"


def _url(endpoint, secret):
    if not endpoint or not secret:
        return None
    # The token lives in a URL fragment, which is not sent in HTTP requests.
    return endpoint.rstrip("/") + "/#" + secret


def _valid(ctx, state, mode, now, *, own_pid=False, version=None, user=None):
    if not isinstance(state, dict) or state.get("schema") != 1:
        return False
    version, user, install = _scope(ctx, version, user)
    if (state.get("version"), state.get("user"), state.get("install"), state.get("mode")) != (
        version, user, install, mode
    ):
        return False
    if not _pid_live(state.get("pid")):
        return False
    try:
        if float(state.get("expires", 0)) <= now:
            return False
    except (TypeError, ValueError):
        return False
    if state.get("status") == "starting":
        return bool(own_pid and state.get("pid") == os.getpid())
    endpoint = _endpoint(state.get("endpoint"))
    return bool(endpoint and isinstance(state.get("secret"), str) and
                re.fullmatch(r"[A-Za-z0-9_-]{20,256}", state["secret"]) and
                _endpoint_live(ctx, endpoint))


def _lease_from(ctx, path, state, *, owner=False, reused=False):
    secret = state.get("secret") if isinstance(state.get("secret"), str) else None
    return Lease(state_path=path, state=state, secret=secret, owner=owner, reused=reused)


def reuse(ctx, mode="read-only", *, version=None, user=None, now=None, open_browser=False):
    """Return a live same-scope lease, or ``None``.

    A read-only lookup never adopts a write lease.  Expired, dead, malformed,
    or unreachable records are removed while holding the mode lock.
    """
    mode = normalize_mode(mode)
    path = _state_path(ctx, mode, version, user)
    current = _now(ctx, now)
    with _file_lock(path):
        state = _read(ctx, path)
        if not _valid(ctx, state, mode, current, version=version, user=user):
            if state is not None:
                _safe_unlink(path)
            return None
        lease = _lease_from(ctx, path, state, reused=True)
    if open_browser:
        opener = _get(ctx, "open_browser") or webbrowser.open
        url = lease.url
        if url:
            opener(url)
    return lease


def acquire(ctx, mode="read-only", *, version=None, user=None, endpoint=None, secret=None,
            ttl=3600, now=None, open_browser=False):
    """Atomically acquire one instance slot for the requested mode.

    If the slot already contains a live same-scope service, the returned lease
    has ``reused=True``.  A caller that created a server before this call should
    close that server when it receives a reused lease.
    """
    mode = normalize_mode(mode)
    path = _state_path(ctx, mode, version, user)
    current = _now(ctx, now)
    endpoint = _endpoint(endpoint)
    if secret is not None and (not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", secret)):
        raise ValueError("secret has an invalid format")
    try:
        ttl_value = float(ttl)
    except (TypeError, ValueError):
        raise ValueError("ttl must be a positive number") from None
    if ttl_value <= 0 or ttl_value > 86400:
        raise ValueError("ttl must be between 1 and 86400 seconds")
    version, actual_user, install = _scope(ctx, version, user)
    with _file_lock(path):
        state = _read(ctx, path)
        if _valid(ctx, state, mode, current, version=version, user=user):
            lease = _lease_from(ctx, path, state, reused=True)
        elif isinstance(state, dict) and state.get("status") == "starting" and _valid(
            ctx, state, mode, current, own_pid=True, version=version, user=user
        ):
            # The explicitly launched child adopts its own reservation.
            token = secret or __import__("secrets").token_urlsafe(32)
            state.update(secret=token, endpoint=endpoint, status="active", expires=current + ttl_value)
            _write(ctx, path, state)
            lease = _lease_from(ctx, path, state, owner=True)
        else:
            if state is not None:
                _safe_unlink(path)
            token = secret or __import__("secrets").token_urlsafe(32)
            state = dict(schema=1, status="active" if endpoint else "starting", version=version,
                         user=actual_user, install=install, mode=mode, pid=os.getpid(),
                         endpoint=endpoint, secret=token, created=current, expires=current + ttl_value)
            _write(ctx, path, state)
            lease = _lease_from(ctx, path, state, owner=True)
    if open_browser and lease.get("endpoint"):
        opener = _get(ctx, "open_browser") or webbrowser.open
        opener(lease.url)
    return lease


@contextlib.contextmanager
def guard(ctx, mode="read-only", **kwargs):
    """Acquire a mode slot and remove it on exit when this process owns it."""
    lease = acquire(ctx, mode, **kwargs)
    try:
        yield lease
    finally:
        cleanup(ctx, lease)


def publish(ctx, lease, endpoint=None, *, secret=None, now=None, ttl=None, open_browser=False):
    """Publish a private URL for an owned lease and optionally open a browser."""
    if not isinstance(lease, Lease):
        raise TypeError("publish expects a Lease returned by acquire")
    endpoint = _endpoint(endpoint if endpoint is not None else lease.get("endpoint"))
    if endpoint is None:
        raise ValueError("an endpoint is required before publishing a URL")
    token = secret or lease.secret
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", token):
        raise ValueError("secret has an invalid format")
    path = lease._state_path
    current = _now(ctx, now)
    with _file_lock(path):
        state = _read(ctx, path)
        if not isinstance(state, dict) or state.get("pid") != os.getpid() or state.get("mode") != lease.get("mode"):
            raise RuntimeError("instance lease is no longer owned")
        version, user, install = _scope(ctx)
        if (state.get("version"), state.get("user"), state.get("install")) != (version, user, install):
            raise RuntimeError("instance lease scope changed")
        expires = state.get("expires", current + 3600)
        if ttl is not None:
            ttl_value = float(ttl)
            if ttl_value <= 0 or ttl_value > 86400:
                raise ValueError("ttl must be between 1 and 86400 seconds")
            expires = current + ttl_value
        state.update(status="active", endpoint=endpoint, secret=token, expires=expires)
        _write(ctx, path, state)
        lease.update(endpoint=endpoint, status="active")
        lease._secret = token
    url = _url(endpoint, token)
    if open_browser:
        opener = _get(ctx, "open_browser") or webbrowser.open
        opener(url)
    return url


publish_private_local_url = publish


def cleanup(ctx, lease=None) -> bool:
    """Remove an owned state record without touching another process's lease."""
    if lease is not None and not isinstance(lease, Lease):
        raise TypeError("cleanup expects a Lease returned by acquire")
    mode = normalize_mode(lease.get("mode") if lease is not None else _get(ctx, "mode", "read-only"))
    path = lease._state_path if lease is not None else _state_path(ctx, mode)
    with _file_lock(path):
        state = _read(ctx, path)
        if not isinstance(state, dict) or state.get("pid") != os.getpid():
            return False
        if lease is not None and lease.secret and state.get("secret") != lease.secret:
            return False
        _safe_unlink(path)
        return True


def _absolute_file(value, label):
    if not value:
        raise ValueError(f"{label} is required")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute")
    return path.resolve()


def _launch_command(ctx):
    explicit_launcher = _get(ctx, "launcher") or _get(ctx, "official_launcher")
    launcher_from_env = not explicit_launcher and bool(os.environ.get("COCKPIT_REVIEW_LAUNCHER"))
    launcher = explicit_launcher or os.environ.get("COCKPIT_REVIEW_LAUNCHER")
    verify = _get(ctx, "verify_launcher") or _get(ctx, "launcher_verified")
    if launcher:
        path = _absolute_file(launcher, "launcher")
        if path.suffix.lower() != ".exe":
            raise ValueError("launcher must be an executable")
        if not path.is_file():
            raise ValueError("launcher does not exist")
        if not launcher_from_env and verify is not True and not callable(verify):
            raise ValueError("launcher verification is required")
        if callable(verify) and not verify(path):
            raise ValueError("launcher verification failed")
        if verify is False:
            raise ValueError("launcher verification failed")
        return [str(path), "--allow-write"]
    python = _absolute_file(_get(ctx, "python") or sys.executable, "python")
    if not python.is_file():
        raise ValueError("python does not exist")
    script_value = _get(ctx, "script") or _get(ctx, "source_script")
    script = _absolute_file(script_value or Path(__file__).resolve().parents[1] / "cockpit-review-panel.py", "script")
    if not script.is_file():
        raise ValueError("script does not exist")
    return [str(python), str(script), "serve", "--allow-write"]


def launch_write(ctx):
    """Open or launch the explicitly write-enabled official panel.

    The command is passed as an argv list with shell execution disabled.  A
    short-lived encrypted reservation prevents two button clicks from spawning
    two write processes before the child has published its endpoint.
    """
    existing = reuse(ctx, "write", open_browser=True)
    if existing is not None:
        return {"status": "reused", "reused": True, "mode": "write", "pid": existing.get("pid"),
                "endpoint": existing.get("endpoint")}
    path = _state_path(ctx, "write")
    now = _now(ctx)
    version, user, install = _scope(ctx)
    with _file_lock(path):
        current = _read(ctx, path)
        if _valid(ctx, current, "write", now) or (
            isinstance(current, dict) and current.get("status") == "starting" and _pid_live(current.get("pid"))
        ):
            lease = _lease_from(ctx, path, current, reused=True)
            return {"status": "starting" if current.get("status") == "starting" else "reused",
                    "reused": True, "mode": "write", "pid": current.get("pid"),
                    "endpoint": current.get("endpoint")}
        command = _launch_command(ctx)
        cwd_value = _get(ctx, "cwd") or _get(ctx, "ROOT")
        cwd = str(_absolute_file(cwd_value, "cwd")) if cwd_value else None
        process = subprocess.Popen(command, cwd=cwd, shell=False,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return {"status": "launched", "launched": True, "reused": False, "mode": "write",
            "pid": int(process.pid)}


__all__ = ["Lease", "acquire", "cleanup", "guard", "launch_write", "normalize_mode",
           "publish", "publish_private_local_url", "reuse"]
