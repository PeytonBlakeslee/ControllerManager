"""Builds both downloads in dist/: a .sdkmod file, and a ZIP to extract into sdk_mods.

They have the same contents, and the same source always gives the same bytes.
"""
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD = next(path for path in (ROOT / "mod").iterdir() if path.is_dir())


def contents():
    files = [path for path in MOD.rglob("*") if path.is_file() and "__pycache__" not in path.parts]
    for path in files:
        if path.suffix not in {".py", ".toml", ".md"}:
            raise SystemExit(f"Unexpected file in the mod: {path}")
    found = {path.relative_to(MOD).as_posix(): path for path in files}
    found |= {name: ROOT / name for name in ("LICENSE", "THIRD_PARTY_NOTICES.md")}
    return {name: found[name].read_bytes().replace(b"\r\n", b"\n") for name in sorted(found)}


def mod_version(files):
    """The version, after checking that the code, user guide and changelog agree on it."""
    source = files.get("pyproject.toml", files["__init__.py"]).decode()
    version = re.search(r'^(?:__version__|version) = "(.+)"$', source, re.M).group(1)
    for name, text in (("user guide", files["README.md"].decode()),
                       ("changelog", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))):
        if version not in text:
            raise SystemExit(f"The {name} does not mention version {version}")
    return version


def write(output, files):
    output.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(f"{MOD.name}/{name}", (2020, 1, 1, 0, 0, 0))
            info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
            archive.writestr(info, data)
    print(f"{output} ({output.stat().st_size:,} bytes)")


def main():
    files = contents()
    for name, data in files.items():
        if name.endswith(".py"):
            compile(data, name, "exec")
    version = mod_version(files)
    for name in (f"{MOD.name}.sdkmod", f"{MOD.name}-v{version}.zip"):
        write(ROOT / "dist" / name, files)


if __name__ == "__main__":
    main()
