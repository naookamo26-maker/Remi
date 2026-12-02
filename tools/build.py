"""Windows向けの配布物を作る(設計書 §2.5、開発ステップ9)。

    python tools/build.py

- PyInstaller の --onedir で dist/Remi/ を作り、dist/Remi-<バージョン>-win64.zip にまとめる
- exe のファイルバージョンは remi.__version__ から作る(Windowsの4桁形式 X.Y.Z.0)
- アイコン(.ico)はトレイと同じ描画処理から作る
- 定期的なタスクの設定(src/remi/scheduled_tasks.json)があれば、exe の中に埋め込む(設計書 §8.1)
- Remi 自身のライセンス(LICENSE.txt)と、同梱するライブラリのライセンス一覧(THIRD_PARTY_LICENSES.txt)を
  exe と同じ場所に置く(設計書 §2.5)
"""

from __future__ import annotations

import importlib.metadata as md
import json
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from remi import APP_NAME, __version__  # noqa: E402
from remi.system.scheduled_tasks import EMBEDDED_MODULE, TASKS_FILE, parse  # noqa: E402

BUILD = ROOT / "build"
DIST = ROOT / "dist"


def version_tuple() -> tuple[int, int, int, int]:
    major, minor, patch = (int(x) for x in __version__.split("."))
    return major, minor, patch, 0


def write_version_file(path: Path) -> None:
    v = version_tuple()
    s = ".".join(map(str, v))
    path.write_text(f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('041104B0', [
      StringStruct('CompanyName', ''),
      StringStruct('FileDescription', '{APP_NAME} - Redmine chat-style client'),
      StringStruct('FileVersion', '{s}'),
      StringStruct('InternalName', '{APP_NAME}'),
      StringStruct('OriginalFilename', '{APP_NAME}.exe'),
      StringStruct('ProductName', '{APP_NAME}'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [0x0411, 1200])])
  ]
)
""", encoding="utf-8")


def write_icon(path: Path) -> None:
    from remi.system.tray import make_icon

    img = make_icon(unread=False, dark_taskbar=False, size=256)
    img.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def write_embedded_tasks(out_dir: Path, tasks_file: Path = TASKS_FILE) -> bool:
    """定期的なタスクの設定(src/remi/scheduled_tasks.json)を、exe に埋め込むモジュールにする。

    設定は、配布フォルダに書き換えられるファイルとしては置かない(開発者だけが設定する)。
    設定がなければ埋め込まない(何も実行しない)。誤りがあれば、ビルドを止める(壊れた設定を配らない)。
    埋め込んだら True。
    """
    shutil.rmtree(out_dir, ignore_errors=True)  # 前のビルドで作ったものを使わない
    if not tasks_file.exists():
        return False
    text = tasks_file.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SystemExit(f"{tasks_file}: JSON として読めません: {e}") from e
    tasks, errors = parse(data)
    if errors:
        raise SystemExit(f"{tasks_file}: " + " / ".join(errors))
    out_dir.mkdir(parents=True)
    (out_dir / f"{EMBEDDED_MODULE}.py").write_text(
        f"# tools/build.py が作る(定期的なタスクの設定)。編集しない\nDATA = {text!r}\n", encoding="utf-8")
    print(f"scheduled tasks embedded: {len(tasks)}")
    return True


LICENSE_FILE = re.compile(r"^(LICEN[CS]E|COPYING|NOTICE)", re.IGNORECASE)
SOURCE_URL_KEYS = ("source", "source code", "repository", "code", "homepage", "home")


def runtime_requirements() -> list[str]:
    """pyproject.toml の dependencies(実行に必要なライブラリ)。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["project"]["dependencies"])


def collect_distributions(requirements: list[str]) -> list[md.Distribution]:
    """requirements と、その依存をたどったライブラリ(このビルド環境に入っているもの)を、名前の順に返す。

    環境マーカー(sys_platform など)はビルドする環境で評価し、extra の依存は含めない。
    入っていないライブラリがあれば、ビルドを止める(一覧に漏れがある配布物を作らない)。
    """
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    found: dict[str, md.Distribution] = {}
    missing: list[str] = []
    pending = list(requirements)
    while pending:
        req = Requirement(pending.pop())
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        key = canonicalize_name(req.name)
        if key in found or key in missing:
            continue
        try:
            dist = md.distribution(req.name)
        except md.PackageNotFoundError:
            missing.append(key)
            continue
        found[key] = dist
        pending.extend(dist.requires or [])
    if missing:
        raise SystemExit("ライセンス一覧: 入っていないライブラリがあります: " + ", ".join(sorted(missing)))
    return [found[k] for k in sorted(found)]


def license_texts(dist: md.Distribution) -> list[tuple[str, str]]:
    """ライブラリの .dist-info にあるライセンス文((ファイル名, 本文) の一覧)。"""
    names: list[str] = []
    for f in dist.files or []:
        if len(f.parts) >= 2 and f.parts[0].endswith(".dist-info") and LICENSE_FILE.match(f.name):
            names.append("/".join(f.parts[1:]))
    for v in dist.metadata.get_all("License-File") or []:  # files の記録がないときの予備
        for name in (f"licenses/{v}", v):
            if name not in names and dist.read_text(name) is not None:
                names.append(name)
                break
    texts = []
    for name in sorted(set(names)):
        text = dist.read_text(name)
        if text and text.strip():
            texts.append((name, text.strip()))
    return texts


def license_name(dist: md.Distribution) -> str:
    m = dist.metadata
    if m.get("License-Expression"):
        return m["License-Expression"]
    classifiers = [c.split("::")[-1].strip() for c in m.get_all("Classifier") or []
                   if c.startswith("License ::")]
    if classifiers:
        return " / ".join(classifiers)
    text = (m.get("License") or "").strip()
    return text if text and "\n" not in text and len(text) <= 80 else "(see license text)"


def source_url(dist: md.Distribution) -> str:
    """入手先(Project-URL の Source・Homepage など。なければ Home-page)。"""
    urls = {}
    for entry in dist.metadata.get_all("Project-URL") or []:
        label, _, url = entry.partition(",")
        urls[label.strip().lower()] = url.strip()
    for key in SOURCE_URL_KEYS:
        if urls.get(key):
            return urls[key]
    return dist.metadata.get("Home-page") or f"https://pypi.org/project/{dist.metadata['Name']}/"


def python_license() -> str | None:
    """exe に同梱する Python 本体のライセンス文(見つからなければ None)。"""
    for p in (Path(sysconfig.get_path("stdlib")) / "LICENSE.txt", Path(sys.base_prefix) / "LICENSE.txt"):
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace").strip()
    return None


def write_third_party_licenses(path: Path, requirements: list[str] | None = None) -> list[str]:
    """同梱するライブラリのライセンス一覧を書く。ライセンス文が見つからなかったライブラリの名前を返す。"""
    dists = collect_distributions(runtime_requirements() if requirements is None else requirements)
    rule = "=" * 78
    head = [
        f"Third-party software included in {APP_NAME} {__version__}",
        "",
        f"{APP_NAME} is distributed with the following software. Each is licensed under its own",
        "license, reproduced below. The source code of each is available at the URL shown.",
        "",
    ]
    body: list[str] = []
    no_text: list[str] = []
    py = python_license()
    head.append(f"  Python {sys.version.split()[0]}  (PSF-2.0)  https://www.python.org/")
    if py:
        body += [rule, f"Python {sys.version.split()[0]}", "License: PSF-2.0",
                 "Source: https://www.python.org/", rule, "", py, ""]
    else:
        no_text.append("Python")
    for d in dists:
        name, version = d.metadata["Name"], d.version
        lic, url = license_name(d), source_url(d)
        head.append(f"  {name} {version}  ({lic})  {url}")
        body += [rule, f"{name} {version}", f"License: {lic}", f"Source: {url}", rule, ""]
        texts = license_texts(d)
        if not texts:
            no_text.append(name)
            full = (d.metadata.get("License") or "").strip()
            body += [full if "\n" in full else "(No license file was found in the package. See the source URL.)", ""]
        for fname, text in texts:
            if len(texts) > 1:
                body += [f"--- {fname} ---", ""]
            body += [text, ""]
    path.write_text("\n".join(head + [""] + body), encoding="utf-8", newline="\r\n")
    return no_text


def write_licenses(out: Path) -> None:
    """Remi 自身のライセンスと、同梱するライブラリのライセンス一覧を、配布フォルダに置く。"""
    shutil.copy(ROOT / "LICENSE", out / "LICENSE.txt")
    no_text = write_third_party_licenses(out / "THIRD_PARTY_LICENSES.txt")
    if no_text:
        print("warning: ライセンス文が見つからないライブラリ(入手先のURLだけを書いた): " + ", ".join(no_text))


def main() -> None:
    collect_distributions(runtime_requirements())  # ライセンス一覧を作れるか、時間のかかるビルドの前に確かめる
    BUILD.mkdir(exist_ok=True)
    version_file = BUILD / "version_info.txt"
    icon = BUILD / "remi.ico"
    write_version_file(version_file)
    write_icon(icon)
    src = ROOT / "src" / "remi"
    sep = ";" if sys.platform == "win32" else ":"
    generated = BUILD / "generated"
    embedded = write_embedded_tasks(generated)
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
        "--name", APP_NAME,
        "--icon", str(icon),
        "--version-file", str(version_file),
        "--runtime-hook", str(ROOT / "packaging" / "hook_truststore.py"),
        "--add-data", f"{src / 'web'}{sep}remi/web",
        "--add-data", f"{src / 'i18n' / '*.json'}{sep}remi/i18n",
        "--add-data", f"{src / 'link_schemes.json'}{sep}remi",
        "--collect-submodules", "remi",
        "--collect-data", "pygments",
        "--paths", str(ROOT / "src"),
        *(["--paths", str(generated), "--hidden-import", EMBEDDED_MODULE] if embedded else []),
        "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"), "--specpath", str(BUILD),
        str(ROOT / "packaging" / "entry.py"),
    ]
    subprocess.run(cmd, check=True, cwd=ROOT)
    out = DIST / APP_NAME
    # 更新用のバッチ(SVN・Gitで管理している配置先で、終了・更新・再起動に使う)を、exeと同じ場所に置く
    shutil.copy(ROOT / "packaging" / "Remi-update.bat", out / "Remi-update.bat")
    write_licenses(out)
    archive = DIST / f"{APP_NAME}-{__version__}-win64.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for f in out.rglob("*"):
            z.write(f, Path(APP_NAME) / f.relative_to(out))
    print(archive)


if __name__ == "__main__":
    main()
