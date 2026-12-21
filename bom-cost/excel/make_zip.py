"""品番から Excel の版を、Windows で展開して start.bat を押すだけで動く zip にする（PC の Python 環境には何も入れない）。

使い方:
    python3 excel/make_zip.py --cache <材料のフォルダ> [--out excel/dist]
        [--version <版>] [--commit <sha>] [--materials-sha256 materials.sha256]

材料（embeddable 版の Python・openpyxl と et_xmlfile の wheel）と、その確かめ・._pth の足し方・ソースのコメントの除き方は
本体（build_dist.py・strip_comments.py）と同じ物を使う。

zip の中:
    bom-cost-excel/start.bat     品番検索の画面を開く。--version を渡すとウィンドウの title に版を出す
    bom-cost-excel/excel.bat     品番の一覧のファイルを落とすと、構成と原価の Excel を出す（部品表は start.bat の画面で取り込んだ物）
    bom-cost-excel/VERSION.txt   --version を渡したときだけ（版と commit の sha）
    bom-cost-excel/python/       embeddable 版を展開したもの（._pth に ..\\app と ..\\lib を足す）
    bom-cost-excel/app/bomexcel/ .py・.js・.css はコメントと docstring を落とした物
    bom-cost-excel/lib/          wheel を展開したもの
    bom-cost-excel/licenses/     Python・openpyxl・et_xmlfile のライセンス
    （DB は start.bat が bom-cost-excel/data/bom-cost.sqlite に作る）
"""

import argparse
import sys
import zipfile
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

import build_dist as base  # noqa: E402
from strip_comments import strip  # noqa: E402

APP_DIR = HERE / "bomexcel"
TOP = "bom-cost-excel"
ZIP_NAME = "bom-cost-excel-win64.zip"
LAUNCHER_NAME = "start.bat"
SHEET_LAUNCHER_NAME = "excel.bat"


def launcher(version: str | None = None) -> str:
    """start.bat の中身。cmd.exe はコードページで読むので ASCII だけにする。改行は CRLF。"""
    title = TOP if version is None else f"{TOP} {version}"
    return "\r\n".join([
        "@echo off",
        "setlocal",
        f"title {title} - close this window to quit",
        'set "HERE=%~dp0"',
        'cd /d "%HERE%"',
        'if not exist "%HERE%data" mkdir "%HERE%data"',
        '"%HERE%python\\python.exe" -E -m bomexcel.app --db "%HERE%data\\bom-cost.sqlite" --minimize',
        "if errorlevel 1 pause",
        "",
    ])


def sheet_launcher() -> str:
    """excel.bat の中身: 品番の一覧のファイルを落とすと、構成と原価の Excel を出して開く。ASCII だけ・CRLF。
    if の括弧の中の echo に「)」を書くと括弧が閉じるので、案内の文に括弧を使わない。"""
    return "\r\n".join([
        "@echo off",
        "setlocal",
        'set "HERE=%~dp0"',
        'if "%~1"=="" (',
        "  echo Drop a list of product codes - txt, csv or xlsx - onto this file.",
        "  pause",
        "  exit /b 1",
        ")",
        '"%HERE%python\\python.exe" -E -m bomexcel.sheet --db "%HERE%data\\bom-cost.sqlite" "%~1"',
        "if errorlevel 1 pause",
        "",
    ])


def build(cache: Path, out_dir: Path, app_dir: Path = APP_DIR, version: str | None = None,
          commit: str | None = None, materials_sha256: Path | None = None) -> Path:
    """zip を out_dir に作ってそのパスを返す。同じ名前の zip は置き換える。アプリのソースはコメントを落として入れる。"""
    if version is not None and not base.VERSION_RE.match(version):
        raise ValueError(f"版の形が不正: {version!r}")
    if commit is not None and (version is None or not base.COMMIT_RE.match(commit)):
        raise ValueError(f"commit は --version と一緒に、16進の sha で渡す: {commit!r}")
    embed = base.find_one(cache, base.EMBED_PATTERN)
    wheels = {name: base.find_one(cache, pattern) for name, pattern in base.WHEEL_PATTERNS.items()}
    if materials_sha256 is not None:
        base.verify_materials([embed, *wheels.values()], materials_sha256)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / ZIP_NAME
    partial = target.with_suffix(".zip.part")
    top = PurePosixPath(TOP)
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr(str(top / LAUNCHER_NAME), launcher(version).encode("ascii"))
        out.writestr(str(top / SHEET_LAUNCHER_NAME), sheet_launcher().encode("ascii"))
        if version is not None:
            out.writestr(str(top / "VERSION.txt"), base.version_text(version, commit).encode("ascii"))

        with zipfile.ZipFile(embed) as z:
            pths = [n for n in z.namelist() if n.endswith("._pth")]
            if len(pths) != 1:
                raise ValueError(f"{embed.name} に ._pth がちょうど1つ必要（{len(pths)} 個）")
            if "LICENSE.txt" not in z.namelist():
                raise ValueError(f"{embed.name} に LICENSE.txt が無い")
            for info in z.infolist():
                if info.is_dir():
                    continue
                member = base._safe_member(info.filename)
                data = z.read(info)
                if info.filename == pths[0]:
                    data = base.pth_text(data.decode("utf-8")).encode("utf-8")
                out.writestr(str(top / "python" / member), data)
            out.writestr(str(top / "licenses" / "python" / "LICENSE.txt"), z.read("LICENSE.txt"))

        for name, wheel in wheels.items():
            licenses = 0
            with zipfile.ZipFile(wheel) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    member = base._safe_member(info.filename)
                    data = z.read(info)
                    out.writestr(str(top / "lib" / member), data)
                    if member.parts[0].endswith(".dist-info") and base._is_license(member):
                        out.writestr(str(top / "licenses" / name / member.name), data)
                        licenses += 1
            if not licenses:
                raise ValueError(f"{wheel.name} にライセンスのファイルが無い")

        for path in sorted(app_dir.rglob("*")):
            rel = path.relative_to(app_dir)
            if not path.is_file() or base.SKIP_DIRS.intersection(rel.parts) or path.suffix in base.SKIP_SUFFIXES:
                continue
            out.writestr(str(top / "app" / app_dir.name / PurePosixPath(*rel.parts)), strip(path.name, path.read_bytes()))
    partial.replace(target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 excel/make_zip.py", description="品番から Excel の版の、Windows 向けの配る zip を作る")
    parser.add_argument("--cache", required=True, type=Path, help="embeddable 版の zip と wheel を置いたフォルダ")
    parser.add_argument("--out", type=Path, default=HERE / "dist", help="zip を置くフォルダ（既定 excel/dist/）")
    parser.add_argument("--version", help="版（例 bom-cost-excel-v0.1.0）。VERSION.txt と start.bat の title に出す")
    parser.add_argument("--commit", help="版の commit の sha（VERSION.txt に書く・--version と一緒に）")
    parser.add_argument("--materials-sha256", type=Path, help="材料の全桁の sha256 の一覧（例 materials.sha256）")
    args = parser.parse_args(argv)
    try:
        target = build(args.cache, args.out, version=args.version, commit=args.commit,
                       materials_sha256=args.materials_sha256)
    except (FileNotFoundError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
