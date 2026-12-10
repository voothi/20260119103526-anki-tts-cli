import argparse
from contextlib import contextmanager
import base64
import copy
import ctypes
from ctypes import wintypes
import glob
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid

# --- Paths & Setup ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")

MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_GTTS_RESPONSE_BYTES = 12 * 1024 * 1024
MAX_GTTS_WORKERS = 2
DEFAULT_GTTS_TIMEOUT_SEC = 5.0
DEFAULT_PIPER_TIMEOUT_SEC = 30.0
MAX_GTTS_TIMEOUT_SEC = 60.0
MAX_ENGINE_TIMEOUT_SEC = MAX_GTTS_TIMEOUT_SEC
MUTEX_WAIT_MS = 5000
STDERR_DIAG_LIMIT = 4096

_GTTS_WORKER_LOCK = threading.Lock()
_GTTS_ACTIVE_WORKERS = 0

# --- Redaction & Validation ---

_SECRET_PATTERN = re.compile(
    r"(?i)(bearer\s+)\S+|((?:api[_-]?key|secret[_-]?token|token|secret|password)\s*[=:]\s*)\S+"
)
_POSIX_PATH_ROOTS = r"/(?:home|Users|tmp|var|etc|opt|usr|mnt|srv|private)/"
_PATH_END_BOUND = r'(?=$|[\s\'",;)\]:]|\.(?:$|[\s\'",;)\]]))'
_PATH_EXT_STOP = r"\.[A-Za-z0-9]{1,8}" + _PATH_END_BOUND
_PATH_DIR_GUARD = rf"(?!{_PATH_EXT_STOP}|(?i:\bhttps?/)|\s[/\\])"
_WIN_DIR = rf'(?:(?:{_PATH_DIR_GUARD}[^/\\:*?"<>|\r\n\'",;])+[/\\])*'
_WIN_FILE = rf'(?:[^\s/\\:*?"<>|\r\n\'",;)]+(?: [^\s/\\:*?"<>|\r\n\'",;)]+)*?{_PATH_EXT_STOP}|[^\s/\\:*?"<>|\r\n\'",;)]+)'
_POSIX_DIR = rf'(?:(?:{_PATH_DIR_GUARD}[^/\r\n\'",;:])+/)*'
_POSIX_FILE = rf'(?:[^\s/\r\n\'",;:)]+(?: [^\s/\r\n\'",;:)]+)*?{_PATH_EXT_STOP}|[^\s/\r\n\'",;:)]+)'
_PATH_PATTERN = re.compile(
    rf'(?<=[\'"])(?:[A-Za-z]:[/\\][^\'"\r\n]+|{_POSIX_PATH_ROOTS}[^\'"\r\n]+)(?=[\'"])'
    rf"|[A-Za-z]:[/\\]{_WIN_DIR}{_WIN_FILE}"
    rf"|(?<![A-Za-z0-9_:])(?:{_POSIX_PATH_ROOTS}){_POSIX_DIR}{_POSIX_FILE}"
)


def redact_text(message, user_text=""):
    text = str(message or "")
    if user_text:
        text = text.replace(user_text, "[REDACTED_TEXT]")
    text = _SECRET_PATTERN.sub(
        lambda m: (m.group(1) or m.group(2)) + "[REDACTED]",
        text,
    )
    text = _PATH_PATTERN.sub("[REDACTED_PATH]", text)
    if len(text) > STDERR_DIAG_LIMIT:
        text = text[-STDERR_DIAG_LIMIT:]
    return text


_DEFAULT_LOCAL_CONFIG = {"anki_addon_path": "../20250421115831-anki-gtts-player", "overrides": {}}
_LOCAL_CONFIG_ERROR = None


def _parse_json_object(path, label):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            parsed = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid {label}: {redact_text(exc)}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Invalid {label}: expected JSON object")
    return parsed


def load_local_config():
    if not os.path.exists(LOCAL_CONFIG_PATH):
        return copy.deepcopy(_DEFAULT_LOCAL_CONFIG)
    return _parse_json_object(LOCAL_CONFIG_PATH, "local config.json")


def _init_local_config():
    global _LOCAL_CONFIG_ERROR
    try:
        return load_local_config()
    except Exception as exc:
        _LOCAL_CONFIG_ERROR = exc
        return copy.deepcopy(_DEFAULT_LOCAL_CONFIG)


LOCAL_CONF = _init_local_config()
ANKI_ADDON_PATH = os.path.normpath(
    os.path.join(SCRIPT_DIR, str(LOCAL_CONF.get("anki_addon_path") or _DEFAULT_LOCAL_CONFIG["anki_addon_path"]))
)
VENDOR_PATH = os.path.join(ANKI_ADDON_PATH, "vendor")
DONOR_CONFIG_PATH = os.path.join(ANKI_ADDON_PATH, "config.json")

# Prefer owned addon vendor directory over ambient packages without mutating donor vendor files.
if os.path.exists(VENDOR_PATH) and VENDOR_PATH not in sys.path:
    sys.path.insert(0, VENDOR_PATH)

try:
    from gtts import gTTS, gTTSError
except ImportError:
    gTTS = None
    gTTSError = Exception

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:
    requests = None
    HTTPAdapter = object

try:
    import pyperclip
except ImportError:
    pyperclip = None


def validate_engine_timeout(raw, key_name, max_sec=MAX_ENGINE_TIMEOUT_SEC):
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"Invalid {key_name}: expected positive finite number")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {key_name}: expected positive finite number") from exc
    if not (math.isfinite(value) and 0 < value <= max_sec):
        raise ValueError(f"Invalid {key_name}: must be in (0, {max_sec:g}]")
    return value


def validate_gtts_timeout(conf):
    if "gtts_timeout_sec" not in conf:
        return DEFAULT_GTTS_TIMEOUT_SEC
    return validate_engine_timeout(conf["gtts_timeout_sec"], "gtts_timeout_sec", max_sec=MAX_GTTS_TIMEOUT_SEC)


def validate_piper_timeout(conf):
    if "piper_timeout_sec" not in conf:
        return DEFAULT_PIPER_TIMEOUT_SEC
    return validate_engine_timeout(conf["piper_timeout_sec"], "piper_timeout_sec", max_sec=MAX_ENGINE_TIMEOUT_SEC)


def _short_lang(lang):
    return re.split(r"[-_]", str(lang or "").strip(), maxsplit=1)[0]


def _safe_unlink(path):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


# --- Cross-Process Synchronization (Windows Named Mutex / POSIX Fallback) ---

def _mutex_name(scope_key):
    digest = hashlib.sha256(scope_key.encode("utf-8")).hexdigest()[:24]
    return f"Local\\KardenwortTts_{digest}"


def _configure_win32_mutex_api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


@contextmanager
def _named_mutex(scope_key, timeout_ms=MUTEX_WAIT_MS):
    """Process-shared bounded mutual exclusion without persistent lock files in cache directories."""
    if os.name == "nt":
        kernel = _configure_win32_mutex_api()
        handle = kernel.CreateMutexW(None, False, _mutex_name(scope_key))
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        acquired = False
        try:
            wait_rc = kernel.WaitForSingleObject(handle, int(timeout_ms))
            if wait_rc == 0x00000000:
                acquired = True
            elif wait_rc == 0x00000080:
                # WAIT_ABANDONED: previous owner terminated while holding mutex; recover cleanly.
                acquired = True
                print("Warning: recovered abandoned TTS synchronization mutex.", file=sys.stderr)
            elif wait_rc == 0x00000102:
                raise TimeoutError("Timed out waiting for TTS synchronization mutex")
            else:
                raise ctypes.WinError(ctypes.get_last_error())
            yield
        finally:
            if acquired:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
        return

    import fcntl
    digest = hashlib.sha256(scope_key.encode("utf-8")).hexdigest()[:24]
    lock_path = os.path.join(tempfile.gettempdir(), f"kardenwort_tts_{digest}.mutex")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for TTS synchronization mutex")
                threading.Event().wait(0.01)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _media_lock_key(path):
    return "media:" + os.path.normcase(os.path.abspath(path))


def _state_lock_key(cache_dir, state_name):
    return "state:" + os.path.normcase(os.path.abspath(cache_dir)) + ":" + state_name


# --- Core Config & Cache Helpers ---

def _merge_config_overrides(conf, overrides):
    if overrides is None:
        return conf
    if not isinstance(overrides, dict):
        raise RuntimeError("Invalid local config.json: 'overrides' must be a JSON object")
    for key, value in overrides.items():
        if key != "comments":
            conf[key] = value
    return conf


def load_config():
    if _LOCAL_CONFIG_ERROR is not None:
        raise _LOCAL_CONFIG_ERROR
    conf = {}
    if os.path.exists(DONOR_CONFIG_PATH):
        conf = _parse_json_object(DONOR_CONFIG_PATH, "donor config.json")
    return _merge_config_overrides(conf, LOCAL_CONF.get("overrides", {}))


def sanitize_filename(text):
    text = re.sub(r'[<>:"/\\|?*]', "", text)
    return text.strip().lower()


def get_cache_dir(conf):
    if not conf.get("persistent_cache_enabled", False):
        return None
    custom_path = str(conf.get("persistent_cache_path") or "").strip()
    cache_dir = custom_path if custom_path else os.path.join(ANKI_ADDON_PATH, "user_cache")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Persistent cache directory is unavailable: {redact_text(exc)}") from exc
    if not os.path.isdir(cache_dir):
        raise RuntimeError("Persistent cache path is not a directory")
    return cache_dir


def _atomic_write_json(target_path, payload):
    parent = os.path.dirname(os.path.abspath(target_path))
    stage = os.path.join(parent, f".{os.path.basename(target_path)}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(stage, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(stage, target_path)
    finally:
        _safe_unlink(stage)


def transact_cycle_state(cache_dir, state_name, updater):
    """Serialize complete load -> modify -> atomic-save transaction across cooperating CLI processes."""
    if not cache_dir:
        return updater({})
    state_file = os.path.join(cache_dir, f"{state_name}_state.json")
    with _named_mutex(_state_lock_key(cache_dir, state_name)):
        state = {}
        if os.path.exists(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as fh:
                    parsed = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Corrupt cycle state file: {state_name}_state.json") from exc
            if not isinstance(parsed, dict):
                raise RuntimeError(f"Invalid cycle state structure: {state_name}_state.json")
            state = parsed
        result = updater(state)
        _atomic_write_json(state_file, state)
        return result


def _private_stage_path(output_path, suffix):
    parent = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(parent, exist_ok=True)
    return os.path.join(parent, f".tts_stage_{os.getpid()}_{uuid.uuid4().hex}{suffix}")


def _copy_atomic(src_path, dst_path):
    parent = os.path.dirname(os.path.abspath(dst_path))
    os.makedirs(parent, exist_ok=True)
    stage = os.path.join(parent, f".tts_copy_{os.getpid()}_{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(src_path, stage)
        os.replace(stage, dst_path)
    finally:
        _safe_unlink(stage)


def _publish_media_file(stage_path, target_path, output_copy=None):
    """Atomically publish validated staged media and optionally copy to caller output under per-key mutex."""
    if not os.path.exists(stage_path):
        raise RuntimeError("Staged audio file missing")
    size = os.path.getsize(stage_path)
    if size <= 0 or size > MAX_AUDIO_BYTES:
        raise RuntimeError("Staged audio file is empty or exceeds byte limit")
    with _named_mutex(_media_lock_key(target_path)):
        os.replace(stage_path, target_path)
        if output_copy and os.path.abspath(output_copy) != os.path.abspath(target_path):
            _copy_atomic(target_path, output_copy)


def _publish_media_bytes(data, target_path, suffix, output_copy=None):
    """Parent-only publication from validated memory bytes through private staging."""
    if not data or len(data) > MAX_AUDIO_BYTES:
        raise RuntimeError("Synthesized audio is empty or exceeds byte limit")
    stage_path = _private_stage_path(target_path, suffix)
    try:
        with open(stage_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        _publish_media_file(stage_path, target_path, output_copy=output_copy)
    finally:
        _safe_unlink(stage_path)


def _try_consume_cached_media(target_path, output_copy=None):
    """Safely check and copy an existing cached media file under per-media-key mutex."""
    with _named_mutex(_media_lock_key(target_path)):
        if not os.path.exists(target_path):
            return False
        size = os.path.getsize(target_path)
        if size <= 0 or size > MAX_AUDIO_BYTES:
            return False
        if output_copy and os.path.abspath(output_copy) != os.path.abspath(target_path):
            _copy_atomic(target_path, output_copy)
        return True


# --- Audio Dictionary Lookup ---

_UNSAFE_DICT_TOKENS = ("/", "\\", "..", "\x00")


def _is_safe_dict_segment(value):
    text = str(value or "").strip()
    if not text or text in (".", ".."):
        return False
    if any(tok in text for tok in _UNSAFE_DICT_TOKENS):
        return False
    return not os.path.isabs(text) and not re.match(r"^[A-Za-z]:", text)


def validate_audio_dictionary_cycle_limit(conf):
    if "audio_dictionary_cycle_limit" not in conf:
        return 2
    raw = conf["audio_dictionary_cycle_limit"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError("Invalid audio_dictionary_cycle_limit: expected positive integer")
    return raw


def _resolve_audio_dict_folder(lang, lang_map):
    if not isinstance(lang_map, dict):
        raise ValueError("Invalid audio_dictionary_lang_map: expected JSON object")
    if not _is_safe_dict_segment(lang):
        raise ValueError("Invalid audio dictionary language parameter")
    default_short = _short_lang(lang)
    target_folder = lang_map.get(lang, lang_map.get(default_short, default_short))
    if not _is_safe_dict_segment(target_folder):
        raise ValueError("Invalid audio dictionary folder mapping")
    return target_folder


def _is_within_root(path, root_resolved):
    try:
        return Path(path).resolve().is_relative_to(root_resolved)
    except (OSError, ValueError):
        return False


def _is_valid_audio_dict_candidate(path, root_resolved, exclusions):
    if not _is_within_root(path, root_resolved):
        return False
    if exclusions and any(ex in path for ex in exclusions):
        return False
    return os.path.exists(path) and os.path.getsize(path) > 0


def _collect_audio_dict_candidates(root_path, target_folder, text, exclusions):
    root_resolved = Path(root_path).resolve()
    filename = f"{sanitize_filename(text)}.mp3"
    # Escape every literal glob component while retaining only the wildcard speaker directory.
    search_pattern = os.path.join(
        glob.escape(root_path),
        glob.escape(target_folder),
        "*",
        glob.escape(filename),
    )
    candidates = sorted(glob.glob(search_pattern))
    return [p for p in candidates if _is_valid_audio_dict_candidate(p, root_resolved, exclusions)]


def _select_audio_dict_candidate(valid_candidates, text, lang, conf, cycle_limit):
    cache_dir = get_cache_dir(conf)
    effective_count = min(len(valid_candidates), cycle_limit)
    if not conf.get("audio_dictionary_cycle_enabled", False) or effective_count <= 1:
        return valid_candidates[0]
    key = f"{text}|{lang}"

    def _advance(state):
        current_idx = state.get(key, 0)
        if type(current_idx) is not int or not (0 <= current_idx < effective_count):
            current_idx = 0
        state[key] = (current_idx + 1) % effective_count
        return current_idx

    selected_idx = transact_cycle_state(cache_dir, "audio_cycle", _advance)
    selected_file = valid_candidates[selected_idx]
    print(f"Audio Dictionary: Playing file {selected_idx + 1}/{effective_count}: {selected_file}")
    return selected_file


def find_in_audio_dictionary(text, lang, conf):
    if not conf.get("audio_dictionary_enabled", False):
        return None
    target_folder = _resolve_audio_dict_folder(lang, conf.get("audio_dictionary_lang_map", {}))
    cycle_limit = validate_audio_dictionary_cycle_limit(conf)
    root_path = str(conf.get("audio_dictionary_path") or "").strip()
    if not root_path or not os.path.exists(root_path):
        return None
    valid_candidates = _collect_audio_dict_candidates(
        root_path, target_folder, text, conf.get("audio_dictionary_exclusions", []),
    )
    if not valid_candidates:
        return None
    return _select_audio_dict_candidate(valid_candidates, text, lang, conf, cycle_limit)


# --- Piper TTS ---

def _start_stderr_drain(pipe, max_bytes=65536):
    chunks = []

    def _drain():
        if pipe is None:
            return
        total = 0
        try:
            while True:
                try:
                    chunk = pipe.read(4096)
                except OSError:
                    break
                if not chunk:
                    break
                if total < max_bytes:
                    keep = chunk[: max_bytes - total]
                    chunks.append(keep)
                    total += len(keep)
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return thread, chunks


def _configure_win32_process_api():
    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel.Process32FirstW.restype = wintypes.BOOL
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel.Process32NextW.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel, PROCESSENTRY32W


def _snapshot_children_by_parent(kernel, entry_cls):
    snap = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return {}
    children_by_parent = {}
    try:
        entry = entry_cls()
        entry.dwSize = ctypes.sizeof(entry_cls)
        if kernel.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                children_by_parent.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
                if not kernel.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel.CloseHandle(snap)
    return children_by_parent


def _collect_descendant_pids(children_by_parent, root_pid):
    descendants = []
    stack = list(children_by_parent.get(int(root_pid), ()))
    seen = {int(root_pid)}
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        descendants.append(pid)
        stack.extend(children_by_parent.get(pid, ()))
    return descendants


def _terminate_pid_with_deadline(kernel, pid, deadline):
    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
    handle = kernel.OpenProcess(0x00000001 | 0x00100000, False, pid)
    if not handle:
        return
    try:
        kernel.TerminateProcess(handle, 1)
        kernel.WaitForSingleObject(handle, remaining_ms)
    finally:
        kernel.CloseHandle(handle)


def _terminate_windows_process_tree(root_pid, deadline_seconds=5.0):
    kernel, entry_cls = _configure_win32_process_api()
    children_by_parent = _snapshot_children_by_parent(kernel, entry_cls)
    descendants = _collect_descendant_pids(children_by_parent, root_pid)
    deadline = time.monotonic() + max(0.0, float(deadline_seconds))
    for pid in [*reversed(descendants), int(root_pid)]:
        _terminate_pid_with_deadline(kernel, pid, deadline)


def _piper_popen_kwargs():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def _terminate_posix_process_group(pid):
    killpg = getattr(os, "killpg", None)
    if not callable(killpg):
        return
    try:
        killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _kill_platform_tree(pid):
    if not pid:
        return
    if os.name == "nt":
        try:
            _terminate_windows_process_tree(pid)
        except OSError:
            pass
    else:
        _terminate_posix_process_group(pid)


def _kill_proc_tree(proc):
    _kill_platform_tree(getattr(proc, "pid", None))
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _reap_subprocess(proc, drain_thread):
    try:
        if proc is not None and proc.poll() is None:
            _kill_proc_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if drain_thread is not None:
            drain_thread.join(timeout=1.0)


def run_piper_tts(text, lang, output_path, conf, output_copy=None):
    timeout_sec = validate_piper_timeout(conf)
    python_exe = conf.get("piper_python_path")
    script_path = conf.get("piper_script_path")

    if not all([python_exe, script_path]):
        print("Piper TTS: Python executable or script path not configured.", file=sys.stderr)
        return False

    if not Path(python_exe).exists() or not Path(script_path).exists():
        print("Piper TTS: Configured Python or script path does not exist.", file=sys.stderr)
        return False

    lang_code = _short_lang(lang)
    stage_path = _private_stage_path(output_path, ".wav")
    command = [
        python_exe,
        script_path,
        "--lang",
        lang_code,
        f"--text={text}",
        "--output-file",
        stage_path,
    ]
    proc = None
    drain_thread = None
    drain_joined = False
    reaped = False

    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            **_piper_popen_kwargs(),
        )
        drain_thread, stderr_chunks = _start_stderr_drain(proc.stderr)
        try:
            returncode = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            _reap_subprocess(proc, drain_thread)
            reaped = True
            drain_joined = True
            print(f"Piper TTS Error: process timed out after {timeout_sec} seconds", file=sys.stderr)
            return False
        drain_thread.join(timeout=1.0)
        drain_joined = True
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        if returncode == 0 and os.path.exists(stage_path) and 0 < os.path.getsize(stage_path) <= MAX_AUDIO_BYTES:
            _publish_media_file(stage_path, output_path, output_copy=output_copy)
            return True
        print(f"Piper TTS Error: {redact_text(stderr_text, text)}", file=sys.stderr)
        return False
    except Exception as exc:
        print(f"Failed to run Piper TTS process: {redact_text(exc, text)}", file=sys.stderr)
        return False
    finally:
        try:
            if not reaped:
                _reap_subprocess(proc, None if drain_joined else drain_thread)
        finally:
            _safe_unlink(stage_path)


# --- Request-Local Bounded gTTS Streaming Transport (No Global Monkeypatches) ---

class _IPv4HTTPAdapter(HTTPAdapter):
    """Request-local IPv4 adapter; never mutates global urllib3 or socket settings."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["source_address"] = ("0.0.0.0", 0)
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        proxy_kwargs["source_address"] = ("0.0.0.0", 0)
        return super().proxy_manager_for(proxy, **proxy_kwargs)


class _CappedBytesIO(io.BytesIO):
    """Memory-only sink capped at MAX_AUDIO_BYTES with cancellation and deadline enforcement."""

    def __init__(self, max_bytes=MAX_AUDIO_BYTES, deadline=None, cancel_event=None):
        super().__init__()
        self._max_bytes = max_bytes
        self._deadline = deadline
        self._cancel_event = cancel_event

    def write(self, data):
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise TimeoutError("gTTS synthesis cancelled")
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise TimeoutError("gTTS synthesis exceeded monotonic deadline")
        chunk = bytes(data)
        if self.tell() + len(chunk) > self._max_bytes:
            raise MemoryError("gTTS output exceeded byte cap")
        return super().write(chunk)


def _set_raw_socket_timeout(resp, remaining):
    fp = getattr(resp.raw, "_fp", None)
    inner = getattr(fp, "fp", None)
    raw = getattr(inner, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        sock.settimeout(max(0.001, remaining))


def _decode_gtts_line(line, out):
    decoded_line = line.decode("utf-8", errors="replace")
    if "jQ1olc" not in decoded_line:
        return
    match = re.search(r'jQ1olc","\[\\"([A-Za-z0-9+/=]+)\\"]', decoded_line)
    if not match:
        raise gTTSError("No audio stream in gTTS response")
    audio = base64.b64decode(match.group(1).encode("ascii"))
    if len(out) + len(audio) > MAX_AUDIO_BYTES:
        raise MemoryError("gTTS decoded output exceeded byte cap")
    out.extend(audio)


def _read_bounded_gtts_response(resp, deadline, cancel_event, out, resp_bytes):
    buf = bytearray()
    read1 = getattr(resp.raw, "read1", None)
    while True:
        if cancel_event.is_set():
            raise TimeoutError("gTTS synthesis cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("gTTS synthesis exceeded monotonic deadline")
        _set_raw_socket_timeout(resp, remaining)
        chunk = read1(16384, decode_content=True) if callable(read1) else resp.raw.read(16384, decode_content=True)
        if not chunk:
            break
        if cancel_event.is_set() or time.monotonic() >= deadline:
            raise TimeoutError("gTTS synthesis exceeded monotonic deadline")
        resp_bytes += len(chunk)
        if resp_bytes > MAX_GTTS_RESPONSE_BYTES:
            raise MemoryError("gTTS response exceeded byte cap")
        buf.extend(chunk)
        while b"\n" in buf:
            nl = buf.index(b"\n")
            line = bytes(buf[:nl])
            del buf[: nl + 1]
            _decode_gtts_line(line, out)
    if buf and not cancel_event.is_set():
        _decode_gtts_line(bytes(buf), out)
    return resp_bytes


def _set_active_ref(active_refs, refs_lock, key, value):
    with refs_lock:
        if value is None:
            active_refs.pop(key, None)
        else:
            active_refs[key] = value


def _save_gtts_to_bytes(tts):
    stage = _private_stage_path(os.path.join(tempfile.gettempdir(), "gtts_stub.mp3"), ".mp3")
    try:
        tts.save(stage)
        with open(stage, "rb") as fh:
            return fh.read(MAX_AUDIO_BYTES + 1)
    finally:
        _safe_unlink(stage)


def _stream_gtts_fallback(tts, deadline, cancel_event):
    if hasattr(tts, "write_to_fp"):
        sink = _CappedBytesIO(MAX_AUDIO_BYTES, deadline=deadline, cancel_event=cancel_event)
        tts.write_to_fp(sink)
        data = sink.getvalue()
    else:
        data = _save_gtts_to_bytes(tts)
    if cancel_event.is_set() or time.monotonic() >= deadline:
        raise TimeoutError("gTTS synthesis exceeded monotonic deadline")
    if not data:
        raise RuntimeError("gTTS fallback produced empty audio bytes")
    if len(data) > MAX_AUDIO_BYTES:
        raise MemoryError("gTTS output exceeded byte cap")
    return data


def _stream_gtts_memory(text, lang, deadline, cancel_event, active_refs, refs_lock=None):
    lock = refs_lock if refs_lock is not None else threading.Lock()
    tts = gTTS(text=text, lang=lang, lang_check=False, slow=False)
    if hasattr(tts, "_prepare_requests") and requests is not None:
        reqs = tts._prepare_requests()
        out = bytearray()
        resp_bytes = 0
        proxies = urllib.request.getproxies()
        with requests.Session() as sess:
            _set_active_ref(active_refs, lock, "session", sess)
            try:
                adapter = _IPv4HTTPAdapter()
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
                for pr in reqs:
                    if cancel_event.is_set():
                        raise TimeoutError("gTTS synthesis cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("gTTS synthesis exceeded monotonic deadline")
                    bounded = max(0.001, remaining)
                    resp = sess.send(
                        pr,
                        stream=True,
                        proxies=proxies,
                        verify=True,
                        timeout=(bounded, bounded),
                    )
                    _set_active_ref(active_refs, lock, "response", resp)
                    try:
                        resp.raise_for_status()
                        resp_bytes = _read_bounded_gtts_response(resp, deadline, cancel_event, out, resp_bytes)
                    finally:
                        _set_active_ref(active_refs, lock, "response", None)
                        resp.close()
            finally:
                _set_active_ref(active_refs, lock, "session", None)
        if not out:
            raise RuntimeError("gTTS produced empty audio")
        return bytes(out)

    return _stream_gtts_fallback(tts, deadline, cancel_event)


def _acquire_gtts_worker_slot():
    global _GTTS_ACTIVE_WORKERS
    with _GTTS_WORKER_LOCK:
        if _GTTS_ACTIVE_WORKERS >= MAX_GTTS_WORKERS:
            return None
        _GTTS_ACTIVE_WORKERS += 1
        return {"released": False}


def _release_gtts_worker_slot(slot_state=None):
    global _GTTS_ACTIVE_WORKERS
    with _GTTS_WORKER_LOCK:
        if slot_state is not None:
            if slot_state.get("released"):
                return
            slot_state["released"] = True
        _GTTS_ACTIVE_WORKERS = max(0, _GTTS_ACTIVE_WORKERS - 1)


def _close_response_socket(resp):
    fp = getattr(getattr(resp, "raw", None), "_fp", None)
    inner = getattr(fp, "fp", None)
    raw = getattr(inner, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        try:
            sock.close()
        except Exception:
            pass


def _abort_active_refs(active_refs, refs_lock):
    with refs_lock:
        resp = active_refs.pop("response", None)
        sess = active_refs.pop("session", None)
    if resp is not None:
        _close_response_socket(resp)
        try:
            resp.close()
        except Exception:
            pass
    if sess is not None:
        try:
            sess.close()
        except Exception:
            pass


def _run_gtts_worker(text, lang, deadline, cancel_event, active_refs, refs_lock, state_lock, result, done_event, slot_state):
    try:
        data = _stream_gtts_memory(text, lang, deadline, cancel_event, active_refs, refs_lock)
        with state_lock:
            if not result["fenced"] and not cancel_event.is_set():
                result["data"] = data
    except Exception as exc:
        with state_lock:
            if not result["fenced"]:
                result["error"] = exc
    finally:
        done_event.set()
        _release_gtts_worker_slot(slot_state)


def _start_gtts_worker_thread(args, slot_state):
    thread = threading.Thread(target=_run_gtts_worker, args=args, daemon=True)
    try:
        thread.start()
    except BaseException:
        _release_gtts_worker_slot(slot_state)
        raise
    return thread


def _fence_timed_out_gtts_worker(state_lock, result, cancel_event, active_refs, refs_lock, thread, timeout_sec):
    with state_lock:
        result["fenced"] = True
        result["data"] = None
    cancel_event.set()
    _abort_active_refs(active_refs, refs_lock)
    thread.join(timeout=0.15)
    raise TimeoutError(f"gTTS timed out after {timeout_sec} seconds.")


def _unwrap_gtts_worker_result(state_lock, result):
    with state_lock:
        error = result["error"]
        data = result["data"]
    if error is not None:
        raise error
    if not data:
        raise RuntimeError("gTTS produced empty audio")
    return data


def _synthesize_gtts_bytes_bounded(text, lang, timeout_sec):
    slot_state = _acquire_gtts_worker_slot()
    if not slot_state:
        raise RuntimeError("gTTS worker ceiling reached.")
    deadline = time.monotonic() + timeout_sec
    cancel_event = threading.Event()
    done_event = threading.Event()
    state_lock = threading.Lock()
    refs_lock = threading.Lock()
    result = {"fenced": False, "data": None, "error": None}
    active_refs = {}
    worker_args = (text, lang, deadline, cancel_event, active_refs, refs_lock, state_lock, result, done_event, slot_state)
    thread = _start_gtts_worker_thread(worker_args, slot_state)
    finished = done_event.wait(timeout=max(0.0, deadline - time.monotonic()))
    if not finished:
        _fence_timed_out_gtts_worker(state_lock, result, cancel_event, active_refs, refs_lock, thread, timeout_sec)
    thread.join(timeout=0.05)
    return _unwrap_gtts_worker_result(state_lock, result)


def run_gtts_with_timeout(text, lang, output_path, conf, output_copy=None):
    timeout_sec = validate_gtts_timeout(conf)
    if gTTS is None:
        print("gTTS module not available.", file=sys.stderr)
        return False

    try:
        data = _synthesize_gtts_bytes_bounded(text, lang, timeout_sec)
    except TimeoutError as exc:
        print(str(exc), file=sys.stderr)
        return False
    except Exception as exc:
        print(f"gTTS error: {redact_text(exc, text)}", file=sys.stderr)
        return False

    try:
        _publish_media_bytes(data, output_path, ".mp3", output_copy=output_copy)
        return True
    except Exception as exc:
        print(f"gTTS publication error: {redact_text(exc, text)}", file=sys.stderr)
        return False


# --- Host Playback & Resolution Pipeline ---

def play_audio(file_path):
    """Plays audio file using ffplay."""
    ffplay = shutil.which("ffplay")
    if not ffplay:
        raise RuntimeError("ffplay not found in PATH. Cannot dispatch host playback.")
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.run(
        [ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", file_path],
        stdin=subprocess.DEVNULL,
        creationflags=creation_flags,
        check=True,
    )


def resolve_and_get_audio(item_text, lang, conf, output_copy=None):
    # --- 1. Audio Dictionary Lookup ---
    found_file = find_in_audio_dictionary(item_text, lang, conf)
    if found_file:
        print(f"Found in Audio Dictionary: {found_file}")
        if output_copy and os.path.abspath(output_copy) != os.path.abspath(found_file):
            _copy_atomic(found_file, output_copy)
        return found_file

    # --- 2. Determine Cache/Temp Path ---
    cache_dir = get_cache_dir(conf)
    hash_str = hashlib.md5(f"{item_text}_{lang}".encode("utf-8")).hexdigest()
    if cache_dir:
        base_filename = os.path.join(cache_dir, f"tts_{hash_str}")
    else:
        base_filename = os.path.join(tempfile.gettempdir(), f"tts_{hash_str}")

    # --- 3. TTS Logic ---
    gtts_cache_enabled = conf.get("gtts_cache_enabled", True)
    piper_cache_enabled = conf.get("piper_cache_enabled", False)
    enable_gtts = conf.get("gtts_enabled", True)
    enable_piper = conf.get("piper_enabled", True)
    default_engine = conf.get("tts_engine", "gTTS")
    cycle_tts = conf.get("tts_cycle_enabled", False)

    if enable_gtts:
        validate_gtts_timeout(conf)
    if enable_piper:
        validate_piper_timeout(conf)

    current_engine = default_engine
    if cycle_tts and enable_gtts and enable_piper:
        key = f"{item_text}|{lang}"

        def _toggle_engine(state):
            selected = state.get(key, default_engine)
            state[key] = "Piper" if selected == "gTTS" else "gTTS"
            return selected

        current_engine = transact_cycle_state(cache_dir, "tts_cycle", _toggle_engine)
        print(f"TTS Cycle: Selected {current_engine}")

    engines_to_try = []
    if current_engine == "Piper":
        if enable_piper:
            engines_to_try.append("Piper")
        if enable_gtts:
            engines_to_try.append("gTTS")
    else:
        if enable_gtts:
            engines_to_try.append("gTTS")
        if enable_piper:
            engines_to_try.append("Piper")

    for engine in engines_to_try:
        if engine == "Piper":
            target_file = _ephemeral_or_target(base_filename, ".wav", cache_dir, piper_cache_enabled, output_copy)
            result = _resolve_engine_audio(
                "Piper",
                run_piper_tts,
                item_text,
                lang,
                target_file,
                piper_cache_enabled,
                cache_dir is None and not piper_cache_enabled and bool(output_copy),
                conf,
                output_copy,
            )
            if result:
                return result
        elif engine == "gTTS":
            target_file = _ephemeral_or_target(base_filename, ".mp3", cache_dir, gtts_cache_enabled, output_copy)
            result = _resolve_engine_audio(
                "gTTS",
                run_gtts_with_timeout,
                item_text,
                lang,
                target_file,
                gtts_cache_enabled,
                cache_dir is None and not gtts_cache_enabled and bool(output_copy),
                conf,
                output_copy,
            )
            if result:
                return result

    return None


def _ephemeral_or_target(base_filename, ext, cache_dir, cache_enabled, output_copy):
    if cache_dir is None and not cache_enabled and output_copy:
        return f"{base_filename}.{os.getpid()}.{uuid.uuid4().hex}{ext}"
    return f"{base_filename}{ext}"


def _resolve_engine_audio(engine, synth, item_text, lang, target_file, cache_enabled, ephemeral, conf, output_copy):
    if cache_enabled and _try_consume_cached_media(target_file, output_copy=output_copy):
        print(f"Found cached {engine} file.")
        return target_file
    print("Generating Piper TTS..." if engine == "Piper" else "Generating gTTS...")
    try:
        if synth(item_text, lang, target_file, conf, output_copy=output_copy):
            return output_copy if ephemeral else target_file
        return None
    finally:
        if ephemeral:
            _safe_unlink(target_file)


def synthesize_stateless(text, lang, conf, args):
    """Canonical media port; legacy playback/cache policy remains separate."""
    if args.play or not args.output or "|||" in text:
        raise ValueError("Stateless synthesis requires --no-play, --output and one segment")
    engine = conf.get("tts_engine", "gTTS")
    synthesize = {"gTTS": stateless_gtts, "Piper": stateless_piper}.get(engine)
    if synthesize is None:
        raise ValueError("Unknown configured TTS engine")
    synthesize(text, lang, conf, args.output)


def stateless_gtts(text, lang, conf, output):
    if not conf.get("gtts_enabled", True) or gTTS is None:
        raise RuntimeError("Configured gTTS engine is unavailable")
    timeout_sec = validate_gtts_timeout(conf)
    data = _synthesize_gtts_bytes_bounded(text, lang, timeout_sec)
    _publish_media_bytes(data, output, ".mp3")


def stateless_piper(text, lang, conf, output):
    if not conf.get("piper_enabled", True):
        raise RuntimeError("Configured Piper engine is disabled")
    if not run_piper_tts(text, lang, output, conf):
        raise RuntimeError("Configured Piper synthesis failed")


def _build_parser():
    parser = argparse.ArgumentParser(description="Anki TTS CLI for GoldenDict")
    parser.add_argument("text", nargs="?", help="Text to speak")
    parser.add_argument("lang", help="Language code (e.g. en, de, ru)")
    parser.add_argument("--play", action="store_true", default=True, help="Play the audio (default)")
    parser.add_argument("--no-play", action="store_false", dest="play", help="Do not play audio")
    parser.add_argument("--output", help="Output file path (optional)")
    parser.add_argument("--stateless", action="store_true", help="Synthesize only the configured engine; no cache, dictionary, cycling or fallback")
    parser.add_argument("--clipboard", action="store_true", help="Use text from clipboard")
    return parser


def _run_main(args, parser):
    text = args.text
    if args.clipboard:
        if pyperclip is None:
            print("Error: pyperclip module not found. Cannot read clipboard.", file=sys.stderr)
            sys.exit(1)
        text = pyperclip.paste()

    if not text:
        print("Error: No text provided.", file=sys.stderr)
        parser.print_help()
        sys.exit(1)

    lang = args.lang
    conf = load_config()

    if args.stateless:
        synthesize_stateless(text, lang, conf, args)
        return

    if "|||" in text:
        if args.output:
            raise ValueError("Cannot combine --output with multi-segment '|||' input")
        tokens = [t.strip() for t in text.split("|||") if t.strip()]
        if not tokens:
            print("Error: No valid tokens after splitting delimiter.", file=sys.stderr)
            sys.exit(1)
        for token in tokens:
            audio_file = resolve_and_get_audio(token, lang, conf, output_copy=args.output)
            if not audio_file:
                raise RuntimeError("Failed to find or generate a host audio segment")
            if args.play:
                play_audio(audio_file)
        return

    final_file = resolve_and_get_audio(text, lang, conf, output_copy=args.output)
    if final_file:
        if args.play:
            play_audio(final_file)
    else:
        print("Failed to find or generate audio.", file=sys.stderr)
        sys.exit(1)


def main():
    parser = _build_parser()
    args = parser.parse_args()
    try:
        _run_main(args, parser)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"Error: {redact_text(exc, getattr(args, 'text', '') or '')}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
