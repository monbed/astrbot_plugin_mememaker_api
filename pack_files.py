"""表情库文件处理。候选库只在独立解释器中试加载。"""

import asyncio
import importlib.util
import io
import os
import re
import shutil
import stat
import sys
import tarfile
import zipfile
from pathlib import Path, PureWindowsPath
from uuid import uuid4

MAX_DOWNLOAD = 256 * 1024**2
_MAX_TOTAL = 512 * 1024**2
_MAX_ENTRIES = 20000

# 关闭内置表情：Rust 可能只记录加载失败并返回成功，不能只判断进程退出码。
_PROBE = """
import sys
from pathlib import Path
origin = Path(sys.argv[1])
sys.path.insert(0, str(origin.parent.parent if origin.name == '__init__.py' else origin.parent))
import meme_generator as mg
if Path(mg.__file__).resolve() != origin:
    sys.exit(2)
memes = mg.get_memes()
if not memes or not all(m.info.key and m.info.params is not None for m in memes):
    sys.exit(3)
Path('registered').touch()
"""


async def probe_library(
    data_dir: Path, name: str, payload: bytes, timeout: float
) -> None:
    """使用同一 Python 和本体，仅加载一份候选副本；退出异常、无注册、超时均不放行。"""
    spec = importlib.util.find_spec("meme_generator")
    if (
        not spec
        or not spec.origin
        or not sys.executable
        or getattr(sys, "frozen", False)
    ):
        raise OSError("当前运行环境不能启动独立的表情库检查进程")
    if not valid_name(name):
        raise ValueError("无效的表情库名称")
    home = data_dir.resolve() / f".probe-{uuid4().hex}"
    home.mkdir(parents=True)
    try:
        libs = home / "libraries"
        libs.mkdir()
        (home / "config.toml").write_text(
            "[meme]\nload_builtin_memes = false\nload_external_memes = true\n",
            encoding="utf-8",
        )
        await asyncio.to_thread((libs / name).write_bytes, payload)
        # 不继承机器人凭据和 PYTHONPATH；-I -S 避免从工作目录和 site 启动脚本导入。
        env = {
            key: os.environ[key]
            for key in (
                "PATH",
                "SYSTEMROOT",
                "TEMP",
                "TMP",
                "LD_LIBRARY_PATH",
                "DYLD_LIBRARY_PATH",
            )
            if key in os.environ
        }
        env["MEME_HOME"] = str(home)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            _PROBE,
            str(Path(spec.origin).resolve()),
            cwd=home,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            code = await asyncio.wait_for(proc.wait(), timeout)
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if code == 2:
            raise OSError("试加载进程与当前本体路径不一致")
        if code or not (home / "registered").is_file():
            raise RuntimeError(f"动态库试加载失败或未注册表情（退出码 {code}）")
    finally:
        await asyncio.to_thread(shutil.rmtree, home)


def matches_binary(data: bytes, ext: str, arch: str) -> bool:
    """Check 64-bit, little-endian ELF / Mach-O / PE headers, without dlopen."""
    if len(data) < 64 or len(data) > MAX_DOWNLOAD or arch not in ("x86_64", "aarch64"):
        return False
    x64 = arch == "x86_64"
    if ext == ".so":
        return (
            data.startswith(b"\x7fELF\x02\x01")
            and data[16:18] == b"\x03\x00"
            and int.from_bytes(data[18:20], "little") == (62 if x64 else 183)
        )
    if ext == ".dylib":
        return (
            data.startswith(b"\xcf\xfa\xed\xfe")
            and int.from_bytes(data[4:8], "little") == (0x1000007 if x64 else 0x100000C)
            and int.from_bytes(data[12:16], "little") == 6
        )
    if ext == ".dll" and data.startswith(b"MZ"):
        start = int.from_bytes(data[60:64], "little")
        pe = data[start : start + 26]
        return (
            len(pe) == 26
            and pe.startswith(b"PE\x00\x00")
            and bool(pe[23] & 0x20)
            and pe[24:] == b"\x0b\x02"
            and int.from_bytes(pe[4:6], "little") == (0x8664 if x64 else 0xAA64)
        )
    return False


def check_path(path: Path) -> Path:
    """Reject redirects including broken symlinks and Windows junctions."""
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"不允许链接路径: {path.name}")
    return path


def valid_name(name: str) -> bool:
    """Validate one portable path component, including on a non-Windows host."""
    return bool(
        isinstance(name, str)
        and name
        and not name.endswith((" ", "."))
        and not re.search(r'[\x00-\x1f<>:"/\\|?*]', name)
        and not PureWindowsPath(name).is_reserved()
    )


def atomic_write(path: Path, data: bytes) -> None:
    check_path(path)
    tmp = path.with_name(f".{uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as fp:
            fp.write(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _files(data: bytes, name: str):
    """Only expose regular files, never follow links or extract archive metadata."""
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("归档超出大小限制")
    buf = io.BytesIO(data)
    is_zip = data.startswith(b"PK") or name.lower().endswith(".zip")
    total = 0
    with (
        zipfile.ZipFile(buf) if is_zip else tarfile.open(fileobj=buf, mode="r|gz")
    ) as archive:
        for idx, item in enumerate(archive.infolist() if is_zip else archive):
            if idx >= _MAX_ENTRIES:
                raise ValueError("归档条目过多")
            if is_zip:
                if item.is_dir() or stat.S_IFMT(item.external_attr >> 16) not in (
                    0,
                    stat.S_IFREG,
                ):
                    continue
                raw, size = item.orig_filename, item.file_size
            else:
                if not item.isfile() or item.issparse():
                    continue
                raw, size = item.name, item.size
            total += size
            if size < 0 or size > MAX_DOWNLOAD or total > _MAX_TOTAL:
                raise ValueError("解压后体积超限")
            parts = raw.removeprefix("./").split("/")
            if not all(map(valid_name, parts)):
                continue
            with archive.open(item) if is_zip else archive.extractfile(item) as fp:
                yield parts, fp


def library_candidates(archive_bytes: bytes, archive_name: str, lib_ext: str):
    """保留目录信息供平台筛选，候选逐个读取，不直接向正式目录解压。"""
    for parts, fp in _files(archive_bytes, archive_name):
        if Path(parts[-1]).suffix == lib_ext:
            yield parts, fp.read(MAX_DOWNLOAD + 1)


def _extract_resources_from_archive(
    archive_bytes: bytes, archive_name: str, resources_dir: Path
) -> int:
    """Copy resource data only, never arbitrary source tree entries or executable libraries."""
    seen = set()
    for parts, fp in _files(archive_bytes, archive_name):
        if len(parts) > 1 and parts[0].lower() not in ("resources", "images", "fonts"):
            parts = parts[1:]
        if parts[0].lower() == "resources":
            parts = parts[1:]
        if len(parts) < 2 or parts[0].lower() not in ("images", "fonts"):
            continue
        if Path(parts[-1]).suffix.lower() in (
            ".dll",
            ".so",
            ".dylib",
            ".exe",
            ".pyd",
            ".pending",
        ):
            continue
        dest = check_path(resources_dir)
        for part in parts:
            dest = check_path(dest / part)
        if dest in seen:
            raise ValueError("资源包中存在重名文件")
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(dest, fp.read(MAX_DOWNLOAD + 1))
        seen.add(dest)
    return len(seen)
