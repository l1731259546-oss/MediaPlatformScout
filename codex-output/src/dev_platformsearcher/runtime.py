"""MediaScout installation paths. Environment overrides take precedence."""
import os
from pathlib import Path
import sys
import tomllib

PACKAGE = Path(__file__).resolve().parent
BUNDLE = PACKAGE / "resources"
DEV = not BUNDLE.exists() and (PACKAGE.parent.parent / "pyproject.toml").is_file()


def directory(key, fallback):
    return Path(os.environ.get(key) or fallback).expanduser().absolute()


def location(kind):
    if os.environ.get("MPS_HOME"):
        return directory("MPS_HOME", "") / kind
    if kind == "config":
        return directory("XDG_CONFIG_HOME", Path.home()/".config")/"mediascout"
    return directory("XDG_DATA_HOME", Path.home()/".local/share")/"mediascout"


def tasks():
    return directory("MPS_TASK_ROOT", location("data")/"tasks")


def skills():
    base = PACKAGE.parent.parent if DEV else BUNDLE
    return directory("MPS_SKILLS_DIR", base/"skills/collector")


def tools():
    return directory("MPS_TOOLS_DIR", (PACKAGE.parent.parent if DEV else location("data"))/"tools")


def extension():
    return directory("MPS_OPENCLI_EXTENSION", (tools() if DEV else BUNDLE)/"opencli-extension")


def opencli():
    return directory("MPS_OPENCLI_BIN", tools()/"node_modules/.bin"/
                     ("opencli.cmd" if sys.platform == "win32" else "opencli"))


def driver():
    return directory("MPS_BROWSER_USE_PYTHON", tools()/"browser-use/.venv"/
                     ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))


def configure():
    if DEV:
        load_project_env(PACKAGE.parent.parent/".env")
    path = location("config")/"config.toml"
    if not path.exists():
        return
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise ValueError("请先 chmod 600 配置文件")
    try:
        settings = tomllib.loads(path.read_text(encoding="utf-8-sig"))["env"]
    except (ValueError, KeyError):
        raise ValueError("请检查 config.toml 的 [env] 配置") from None
    if not isinstance(settings,dict):
        raise ValueError("config.toml 需要 [env] 表")
    for key, value in settings.items():
        if key == "MPS_HOME" or not key.startswith(("MPS_", "OPENAI_", "LANGSMITH_")):
            raise ValueError("配置文件包含不支持的变量")
        os.environ.setdefault(key, str(value))


def load_project_env(path):
    """Read trusted project defaults only. No shell evaluation or interpolation."""
    if not path.is_file():
        return
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip().removeprefix("export ").lstrip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if name != "PLAYWRIGHT_BROWSERS_PATH" and not name.startswith(("MPS_", "OPENAI_", "LANGSMITH_", "LANGCHAIN_")):
            continue
        error = f"请检查项目 .env 第 {number} 行（单行 KEY=VALUE）"
        if not sep or not name.isidentifier():
            raise ValueError(error)
        value = value.strip()
        if value.startswith(("'", '"')):
            end = value.find(value[0], 1)
            tail = value[end+1:].strip()
            if end < 0 or (tail and not tail.startswith("#")):
                raise ValueError(error)
            value = value[1:end]
        else:
            value = value.partition(" #")[0].rstrip()
        os.environ.setdefault(name, value)


def windows_desktop():
    """An interactive Windows window station is visible, including in RDP sessions."""
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL("user32", use_last_error=True)
    station = user.GetProcessWindowStation
    station.restype = wintypes.HANDLE
    flags = (wintypes.DWORD * 3)()
    size = wintypes.DWORD()
    ok = user.GetUserObjectInformationW(wintypes.HANDLE(station()), 1, ctypes.byref(flags),
                                        ctypes.sizeof(flags), ctypes.byref(size))
    return bool(ok and flags[2] & 1)


def desktop_available():
    if sys.platform == "win32":
        return windows_desktop()
    return sys.platform == "darwin" or bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


def node_package(executable):
    binary = Path(executable)
    # Local npm .bin shim or Windows global npm prefix.
    modules = binary.parent.parent if binary.parent.name == ".bin" else binary.parent/"node_modules"
    return modules/"@jackwener/opencli"


def opencli_command(executable):
    """Avoid cmd.exe reparsing browser URLs, session names and script arguments."""
    if sys.platform != "win32":
        return [str(executable)]
    import shutil
    binary = Path(executable)
    if binary.suffix.lower() == ".exe":
        return [str(binary)]
    if not binary.is_absolute():
        binary = Path(shutil.which(str(binary)) or binary)
    node = shutil.which("node.exe")
    script = node_package(binary)/"dist/src/main.js"
    if not node or not script.is_file():
        raise FileNotFoundError("请安装 Node 和 tools 下的 OpenCLI 2.2.0")
    return [node, str(script)]


def child_system_env():
    if sys.platform != "win32":
        return {}
    keys = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA",
            "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP")
    return {name:os.environ[name] for name in keys if name in os.environ}


def exclusive_port(sock):
    import socket
    if sys.platform == "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
