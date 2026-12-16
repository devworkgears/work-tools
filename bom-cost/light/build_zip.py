# 使い方:
#     python3 build_zip.py --cache <材料のフォルダ> [--out dist] [--materials-sha256 <一覧>]
#
# 材料のフォルダの直下に置く物: python-*-embed-amd64.zip（Python の embeddable 版）・openpyxl-*.whl・et_xmlfile-*.whl
# zip の中（展開して start.bat を押せば画面が開く。PC の Python 環境には何も入れない）:
#     bom-cost-light/start.bat   画面（app.py）を開く
#     bom-cost-light/app/        cost_sheet.py・header_guess.py・app.py（そのまま）
#     bom-cost-light/python/     embeddable 版を展開した物（._pth に ..\app と ..\lib を足す）
#     bom-cost-light/lib/        wheel を展開した物
#     bom-cost-light/licenses/   Python・openpyxl・et_xmlfile のライセンス

import argparse
import hashlib
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
TOP = PurePosixPath("bom-cost-light")
ZIP_NAME = "bom-cost-light-win64.zip"
APP_FILES = ("cost_sheet.py", "header_guess.py", "app.py")
EMBED_PATTERN = "python-*-embed-amd64.zip"
WHEEL_PATTERNS = {"openpyxl": "openpyxl-*.whl", "et_xmlfile": "et_xmlfile-*.whl"}
PTH_EXTRA = ("..\\app", "..\\lib")
LICENSE_PREFIXES = ("LICEN", "COPYING", "AUTHORS", "NOTICE")


# start.bat の中身。cmd.exe はコードページで読むので ASCII だけ、改行は CRLF。
def launcher() -> str:
    return "\r\n".join([
        "@echo off",
        "setlocal",
        "title bom-cost-light - close this window to quit",
        'set "HERE=%~dp0"',
        '"%HERE%python\\python.exe" -E "%HERE%app\\app.py"',
        "if errorlevel 1 pause",
        "",
    ])


# cache の直下で pattern に当たるファイルがちょうど1つであることを確かめて返す。
def find_one(cache: Path, pattern: str) -> Path:
    found = sorted(p for p in cache.glob(pattern) if p.is_file())
    if len(found) != 1:
        raise FileNotFoundError(f"{cache} に {pattern} がちょうど1つ必要（{len(found)} 個）")
    return found[0]


# sha256sum 形式の一覧と、使う材料の名前と sha256 が全部合うことを確かめる。
def verify(files: list[Path], sums_path: Path) -> None:
    sums = {}
    for line in sums_path.read_text(encoding="ascii").splitlines():
        if line.strip():
            digest, name = line.split(maxsplit=1)
            sums[name.lstrip("*")] = digest
    if sorted(p.name for p in files) != sorted(sums):
        raise ValueError(f"材料が {sums_path.name} の一覧と違う")
    for path in files:
        if hashlib.sha256(path.read_bytes()).hexdigest() != sums[path.name]:
            raise ValueError(f"{path.name} の sha256 が {sums_path.name} と合わない")


# 元の ._pth のパスの行の後ろに ..\app と ..\lib を足す。
def pth_text(original: str) -> str:
    lines = original.splitlines()
    last = max((i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")), default=-1)
    lines[last + 1:last + 1] = [p for p in PTH_EXTRA if p not in lines]
    return "\r\n".join(lines) + "\r\n"


# zip の中の名前が、絶対パス・「..」・ドライブ名を含まないことを確かめる。
def safe(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or ":" in name:
        raise ValueError(f"zip の中の名前が不正: {name}")
    return path


# zip を out_dir に作り、そのパスを返す。同じ名前の zip は置き換える。
def build(cache: Path, out_dir: Path, src: Path = ROOT, sums: Path | None = None) -> Path:
    embed = find_one(cache, EMBED_PATTERN)
    wheels = {name: find_one(cache, pattern) for name, pattern in WHEEL_PATTERNS.items()}
    if sums is not None:
        verify([embed, *wheels.values()], sums)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / ZIP_NAME
    partial = target.with_suffix(".zip.part")
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr(str(TOP / "start.bat"), launcher().encode("ascii"))
        for name in APP_FILES:
            out.writestr(str(TOP / "app" / name), (src / name).read_bytes())
        with zipfile.ZipFile(embed) as z:
            pths = [n for n in z.namelist() if n.endswith("._pth")]
            if len(pths) != 1 or "LICENSE.txt" not in z.namelist():
                raise ValueError(f"{embed.name} に ._pth と LICENSE.txt が1つずつ必要")
            for info in z.infolist():
                if info.is_dir():
                    continue
                data = z.read(info)
                if info.filename == pths[0]:
                    data = pth_text(data.decode("utf-8")).encode("utf-8")
                out.writestr(str(TOP / "python" / safe(info.filename)), data)
            out.writestr(str(TOP / "licenses" / "python" / "LICENSE.txt"), z.read("LICENSE.txt"))
        for name, wheel in wheels.items():
            licenses = 0
            with zipfile.ZipFile(wheel) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    member, data = safe(info.filename), z.read(info)
                    out.writestr(str(TOP / "lib" / member), data)
                    if member.parts[0].endswith(".dist-info") and (
                            member.name.upper().startswith(LICENSE_PREFIXES) or "licenses" in member.parts[1:-1]):
                        out.writestr(str(TOP / "licenses" / name / member.name), data)
                        licenses += 1
            if not licenses:
                raise ValueError(f"{wheel.name} にライセンスのファイルが無い")
    partial.replace(target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows 向けの配る zip を作る")
    parser.add_argument("--cache", required=True, type=Path, help="embeddable 版の zip と wheel を置いたフォルダ")
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="zip を置くフォルダ（既定 dist/）")
    parser.add_argument("--materials-sha256", type=Path, help="材料の sha256 の一覧（sha256sum 形式）")
    args = parser.parse_args(argv)
    try:
        target = build(args.cache, args.out, sums=args.materials_sha256)
    except (FileNotFoundError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
