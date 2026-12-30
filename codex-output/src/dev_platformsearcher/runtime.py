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
    path = location("config")/"config.toml"
    if not path.exists():
        return
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise ValueError("请先 chmod 600 配置文件")
    try:
        settings = tomllib.loads(path.read_text(encoding="utf-8"))["env"]
    except (ValueError, KeyError):
        raise ValueError("请检查 config.toml 的 [env] 配置") from None
    if not isinstance(settings,dict):
        raise ValueError("config.toml 需要 [env] 表")
    for key, value in settings.items():
        if key == "MPS_HOME" or not key.startswith(("MPS_", "OPENAI_", "LANGSMITH_")):
            raise ValueError("配置文件包含不支持的变量")
        os.environ.setdefault(key, str(value))
