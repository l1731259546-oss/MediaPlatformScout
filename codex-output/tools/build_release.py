"""Run with uv and git on PATH. Stage an allowlisted NewWay wheel only."""
from pathlib import Path
import hashlib
import json
import platform
import shutil
import subprocess
import tempfile
import tomllib
import zipfile

root = Path(__file__).resolve().parents[1]
out = root/"dist"
tmp = root.parent/".scratch/tmp/package"
pkg = Path("src/dev_platformsearcher")


def git(*args):
    return subprocess.check_output(["git",*args],cwd=root,encoding="utf-8").strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build():
    if git("branch","--show-current") != "NewWay":
        raise SystemExit("只从 NewWay 构建")
    tmp.mkdir(parents=True,exist_ok=True)
    out.mkdir(exist_ok=True)
    version = tomllib.loads((root/"pyproject.toml").read_text(encoding="utf-8-sig"))["project"]["version"]
    wheel = out/f"dev_platformsearcher-{version}-py3-none-any.whl"
    with tempfile.TemporaryDirectory(dir=tmp) as folder:
        stage = Path(folder)
        bundle = stage/pkg/"resources"
        bundle.mkdir(parents=True)
        (bundle/"VERSION").write_text(version+"\n")
        for path in [root/"pyproject.toml",root/"README.md",*(root/rel for rel in sorted(set(git("ls-files",pkg.as_posix()).splitlines()) |
                {(pkg/(m+".py")).as_posix() for m in ("demo","quota","runtime","launcher","diagnostics","browser_operations","browser_collection","result_bundle")}) if rel.endswith(".py"))]:
            shutil.copyfile(path,stage/path.relative_to(root))
        for rel in git("ls-files","skills/collector").splitlines():
            if not rel.endswith(".md"):
                raise ValueError(rel)
            (bundle/rel).parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(root/rel,bundle/rel)
        bridge = "opencli-extension"
        for rel in ["manifest.json","idle.html","popup.html","popup.js","dist/background.js",
                    *(f"icons/icon-{i}.png" for i in (16,32,48,128))]:
            dest = bundle/bridge/rel
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(root/"tools"/bridge/rel,dest)
        subprocess.run(["uv","build","--wheel","--out-dir",str(out)],cwd=stage,check=True)
        with zipfile.ZipFile(wheel) as z:
            paths = set(z.namelist())
            for p in bundle.rglob("*"):
                if p.is_file() and p.relative_to(stage/"src").as_posix() not in paths:
                    raise ValueError(p.name)
    subprocess.run(["uv","export","--locked","--no-dev","--no-emit-project","--output-file",
                    "dist/requirements.txt"],cwd=root,stdout=subprocess.DEVNULL,check=True)
    files = [wheel,out/"requirements.txt"]
    for path in (root/"pyproject.toml",root/"uv.lock",root/"tools/install_release.py",
                 root/"tests/package_check.py",root/"tests/web_frontend.py"):
        files.append(out/path.name)
        shutil.copyfile(path,out/path.name)
    for name in ("package.json","package-lock.json","browser-use-linux.lock","config.example.toml"):
        files.append(out/name)
        shutil.copyfile(root/"tools"/name,out/name)
    with zipfile.ZipFile(wheel) as archive:
        resources = {name:hashlib.sha256(archive.read(name)).hexdigest()
                     for name in archive.namelist() if not name.endswith("/") and ("/resources/" in name or name.endswith(".py"))}
    metadata = json.loads((root/"tools/opencli-extension/manifest.json").read_text(encoding="utf-8-sig"))
    manifest = dict(resources=resources,version=version,branch="NewWay",commit=git("rev-parse","HEAD"),
                    dirty=bool(git("status","--porcelain")),system=platform.platform(),
                    uv_lock=digest(root/"uv.lock"),ledger=1,opencli="2.2.0",browser_use="1.0.12",
                    bridge=metadata["version"],node=">=20.18.1",playwright="1.66.1",
                    sha256={f.name:digest(f) for f in files})
    (out/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    print(wheel)


if __name__ == "__main__":
    build()
