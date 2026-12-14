import asyncio
import importlib.metadata
import importlib.util
import io
import json
import os
import platform
import re
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import quote, unquote, urlparse

import aiohttp
from astrbot.api import logger

_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_EXPANDED_ASSET_HREF_RE = re.compile(
    r'href="(/[^"]+?/releases/download/[^"]+)"'
)
_RUSTC_VERSION_RE = re.compile(rb"rustc version (\d+\.\d+\.\d+)")
_SEMVER_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")
# PyPI meme-generator 已知发行版对应的编译 rustc 版本（用于 Windows .pyd 等剥离 .comment 段时的兜底）
_KNOWN_PYPI_RUSTC: Dict[str, str] = {
    "0.2.3": "1.93.1",
}
_LIBRARY_EXTS = (".so", ".dll", ".dylib")
_ARCHIVE_EXTS = (".zip", ".tar.gz", ".tgz")
_IGNORED_ASSET_EXTS = (".sha256", ".sha512", ".md5", ".sig", ".asc", ".txt", ".json", ".md")

_OS_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "windows": ("windows", "win64", "win32", "win", "msvc"),
    "linux": ("linux", "manylinux", "gnu", "musl"),
    "macos": ("macos", "darwin", "osx", "apple"),
    "android": ("android",),
}

_ARCH_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "x86_64": ("x86_64", "amd64", "x64", "win64"),
    "aarch64": ("aarch64", "arm64"),
}


@dataclass(frozen=True)
class HostPlatform:
    os_name: str  # "linux" | "windows" | "macos" | "android"
    arch: str     # "x86_64" | "aarch64" | ...
    lib_ext: str  # ".so" | ".dll" | ".dylib"


@dataclass
class ReleaseAsset:
    name: str
    download_url: str
    updated_at: str = ""
    is_actions_artifact: bool = False


@dataclass
class PackReleaseInfo:
    repo_key: str
    version: str
    tag: str
    source: str  # "release_api" | "release_web" | "actions" | "source_only"
    assets: List[ReleaseAsset] = field(default_factory=list)
    default_branch: str = "main"


@dataclass
class PackSyncResult:
    repo_key: str
    status: str  # "installed" | "updated" | "up_to_date" | "pending_restart" | "partial" | "failed"
    version: str = ""
    library_file: str = ""
    resource_count: int = 0
    message: str = ""


def detect_host_platform() -> HostPlatform:
    """检测当前宿主机的操作系统、CPU 架构与动态链接库扩展名。"""
    plat = sys.platform.lower()
    if plat.startswith("win"):
        os_name, lib_ext = "windows", ".dll"
    elif plat == "darwin":
        os_name, lib_ext = "macos", ".dylib"
    elif plat.startswith("linux"):
        if hasattr(sys, "getandroidapilevel") or os.environ.get("ANDROID_ROOT"):
            os_name, lib_ext = "android", ".so"
        else:
            os_name, lib_ext = "linux", ".so"
    else:
        os_name, lib_ext = plat, ".so"

    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64", "x64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64") or machine.startswith("armv8"):
        arch = "aarch64"
    else:
        arch = machine or "unknown"

    return HostPlatform(os_name=os_name, arch=arch, lib_ext=lib_ext)


def detect_binary_rustc_version(source: Union[Path, bytes]) -> Optional[str]:
    """从编译产物（.so / .dylib / .pyd / .dll）字节中提取嵌入的 rustc 版本号。

    纯只读扫描，不执行 dlopen，零崩溃风险；Linux/macOS 的 Rust 产物通常在 .comment 段
    包含 `rustc version X.Y.Z (...)`。若产物已剥离该信息（如部分 Windows DLL），返回 None。
    """
    try:
        data = source if isinstance(source, (bytes, bytearray, memoryview)) else Path(source).read_bytes()
    except OSError:
        return None
    match = _RUSTC_VERSION_RE.search(data)
    if match:
        return match.group(1).decode("ascii", errors="ignore")
    return None


def detect_local_meme_generator_rustc() -> Optional[str]:
    """在不导入 `meme_generator` 的前提下，探测已安装的本地 Rust 本体所用的 rustc 版本。

    避免提前触发 Rust LazyLock；优先扫描二进制扩展文件，Windows 等无 .comment 段的环境
    回退至 PyPI 版本映射表。
    """
    try:
        spec = importlib.util.find_spec("meme_generator")
    except Exception:
        spec = None

    if spec is not None:
        candidates: List[Path] = []
        if spec.origin and spec.origin.endswith((".so", ".pyd", ".dylib")):
            candidates.append(Path(spec.origin))
        for loc in spec.submodule_search_locations or []:
            loc_path = Path(loc)
            if loc_path.is_dir():
                for ext in ("*.so", "*.pyd", "*.dylib"):
                    candidates.extend(loc_path.glob(ext))
        for bin_path in candidates:
            ver = detect_binary_rustc_version(bin_path)
            if ver:
                return ver

    try:
        pkg_ver = importlib.metadata.version("meme-generator")
        if pkg_ver in _KNOWN_PYPI_RUSTC:
            return _KNOWN_PYPI_RUSTC[pkg_ver]
    except importlib.metadata.PackageNotFoundError:
        pass
    except Exception:
        pass
    return None


def parse_github_repo(raw: str) -> Tuple[str, str]:
    """将各种形式的 GitHub 仓库输入解析为 `(owner, repo)`。

    支持：
    - `https://github.com/anyliew/jj-emoji`
    - `https://github.com/anyliew/jj-emoji.git`
    - `https://github.com/anyliew/jj-emoji/releases`
    - `https://ghfast.top/https://github.com/anyliew/jj-emoji`
    - `github.com/anyliew/jj-emoji`
    - `anyliew/jj-emoji`
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError("仓库地址不能为空")

    # 剥离可能前置的镜像加速代理，例如 https://ghfast.top/https://github.com/owner/repo
    embedded_gh = re.search(r"https?://github\.com/(.+)", text, re.I)
    if embedded_gh:
        path = embedded_gh.group(1)
    elif text.lower().startswith("github.com/"):
        path = text[len("github.com/"):]
    elif "://" in text:
        parsed = urlparse(text)
        if parsed.netloc.lower() not in ("github.com", "www.github.com"):
            raise ValueError(f"暂仅支持 GitHub 仓库地址: {raw}")
        path = parsed.path.lstrip("/")
    else:
        path = text.lstrip("/")

    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"无法从 '{raw}' 解析出 owner/repo，请使用如 https://github.com/owner/repo 的格式")

    owner = parts[0].strip()
    repo = parts[1].strip()
    if repo.endswith(".git"):
        repo = repo[:-4]

    if not owner or not repo or owner in (".", "..") or repo in (".", ".."):
        raise ValueError(f"非法的仓库路径: {raw}")
    if not (_REPO_SEGMENT_RE.match(owner) and _REPO_SEGMENT_RE.match(repo)):
        raise ValueError(f"仓库名称包含非法字符: {owner}/{repo}")
    return owner, repo


def resolve_meme_home(
    custom_path: str = "",
    *,
    default_dir: Optional[Path] = None,
    apply_env: bool = True,
) -> Path:
    """解析 `$MEME_HOME` 路径。

    优先级：用户配置 `custom_path` > 系统环境变量 `MEME_HOME` > `default_dir`（如 plugin_data/meme_home）
    > `~/.meme_generator`。当 `apply_env=True` 时同步写入 `os.environ["MEME_HOME"]`，确保本地
    Rust 本体与本插件始终指向同一目录。
    """
    custom = (custom_path or "").strip()
    if custom:
        home = Path(custom).expanduser().resolve()
        if apply_env:
            os.environ["MEME_HOME"] = str(home)
        return home
    env_home = os.environ.get("MEME_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    if default_dir is not None:
        home = Path(default_dir).expanduser().resolve()
        if apply_env:
            os.environ["MEME_HOME"] = str(home)
        return home
    return Path.home() / ".meme_generator"


def ensure_config_toml(meme_home: Path, enable_external: bool = True) -> bool:
    """确保 `$MEME_HOME/config.toml` 已开启 `load_external_memes = true`。

    采用保留原文件注释与其他段落的增量更新方式，并在落盘前用 `tomllib` 校验语法合法性。
    返回值表示是否对文件做了写入修改。
    """
    meme_home.mkdir(parents=True, exist_ok=True)
    config_path = meme_home / "config.toml"

    existing_text = ""
    if config_path.exists():
        try:
            existing_text = config_path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(f"读取 {config_path} 失败，将重新生成最小配置: {e}")

    if existing_text.strip():
        try:
            parsed = tomllib.loads(existing_text)
            current_val = parsed.get("meme", {}).get("load_external_memes")
            if current_val is enable_external:
                return False
        except tomllib.TOMLDecodeError as e:
            logger.warning(f"现有 {config_path} TOML 语法无效（{e}），将追加有效 [meme] 配置。")

    bool_literal = "true" if enable_external else "false"
    if not existing_text.strip():
        new_text = (
            "[meme]\n"
            "load_builtin_memes = true\n"
            f"load_external_memes = {bool_literal}\n"
        )
    else:
        lines = existing_text.splitlines()
        section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
        key_re = re.compile(r"^(\s*load_external_memes\s*=\s*)([^#\r\n]*)(.*)$")

        meme_section_idx = None
        next_section_idx = len(lines)
        for idx, line in enumerate(lines):
            m = section_re.match(line)
            if not m:
                continue
            sec_name = m.group(1).strip()
            if meme_section_idx is None:
                if sec_name == "meme":
                    meme_section_idx = idx
            else:
                next_section_idx = idx
                break

        if meme_section_idx is not None:
            replaced = False
            for idx in range(meme_section_idx + 1, next_section_idx):
                km = key_re.match(lines[idx])
                if km:
                    trailing = km.group(3)
                    lines[idx] = f"{km.group(1)}{bool_literal}" + (f" {trailing}" if trailing else "")
                    replaced = True
                    break
            if not replaced:
                lines.insert(meme_section_idx + 1, f"load_external_memes = {bool_literal}")
            new_text = "\n".join(lines) + "\n"
        else:
            sep = "" if existing_text.endswith("\n") else "\n"
            new_text = (
                f"{existing_text}{sep}\n"
                "[meme]\n"
                "load_builtin_memes = true\n"
                f"load_external_memes = {bool_literal}\n"
            )

    # 写盘前验证 TOML 语法，防止破坏原配置
    tomllib.loads(new_text)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=str(meme_home), suffix=".toml.tmp", delete=False
    ) as tmp:
        tmp.write(new_text)
        tmp_path = tmp.name
    os.replace(tmp_path, config_path)
    logger.info(f"已自动更新 {config_path}：load_external_memes = {bool_literal}")
    return True


def _tokenize_name(name: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t]


def _asset_matches_os(tokens: List[str], name_lower: str, os_name: str) -> bool:
    if os_name == "linux" and "android" in tokens:
        return False
    if os_name == "android":
        return "android" in tokens
    return any(kw in tokens or kw in name_lower for kw in _OS_KEYWORDS.get(os_name, (os_name,)))


def _asset_matches_arch(tokens: List[str], name_lower: str, arch: str) -> bool:
    kws = _ARCH_KEYWORDS.get(arch, (arch,))
    if any(kw in tokens for kw in kws):
        return True
    # 兼容 x86_64 连写（tokenize 会拆成 x86 和 64）
    if arch == "x86_64" and ("x86_64" in name_lower or "x86-64" in name_lower):
        return True
    if arch == "aarch64" and ("aarch64" in name_lower or "arm64" in name_lower):
        return True
    return False


def rank_library_assets(
    assets: List[ReleaseAsset],
    host: HostPlatform,
    preferred_rust_tag: str = "auto",
    host_rustc: Optional[str] = None,
) -> List[ReleaseAsset]:
    """从 Release / Actions 产物列表中筛选适配当前系统与架构的动态库，按匹配优先级从高到低排序。

    当已知本地 `meme_generator` 的精确 rustc 版本（如 1.93.1）且配置为 `auto` / 空 / 旧默认值 `stable` 时，
    始终优先选择精确匹配 `host_rustc` 的产物，避免 Rust 无稳定 ABI 导致加载 `stable` 新编译器产物时发生段错误。
    """
    pref = (preferred_rust_tag or "").strip().lower()
    rustc_target = (host_rustc or "").strip().lower()
    explicit_version_pref = bool(pref and _SEMVER_RE.match(pref))
    candidates: List[Tuple[int, ReleaseAsset]] = []

    for asset in assets:
        name_lower = asset.name.lower()
        if any(name_lower.endswith(ext) for ext in _IGNORED_ASSET_EXTS):
            continue
        # 跳过纯资源包与源码包
        if any(tag in name_lower for tag in ("source", "resources", "assets", "fonts")):
            if not name_lower.endswith(host.lib_ext):
                continue

        is_direct_lib = name_lower.endswith(host.lib_ext)
        is_archive = any(name_lower.endswith(ext) for ext in _ARCHIVE_EXTS)
        # Actions artifact 名称通常不带扩展名（下载回来是 zip）
        is_actions = asset.is_actions_artifact
        if not (is_direct_lib or is_archive or is_actions):
            continue

        tokens = _tokenize_name(asset.name)
        if not _asset_matches_os(tokens, name_lower, host.os_name):
            continue
        if not _asset_matches_arch(tokens, name_lower, host.arch):
            continue

        score = 100
        if is_direct_lib:
            score += 30
        if explicit_version_pref and (pref in name_lower):
            score += 50
        elif rustc_target and (rustc_target in name_lower):
            score += 40
        elif pref and pref != "auto" and (pref in name_lower):
            score += 15
        elif "stable" in name_lower:
            score += 10
        # 若宿主机是标准 linux，排除 musl 与 glibc 冲突（优先 glibc/无标记）
        if host.os_name == "linux" and "musl" in tokens:
            score -= 5
        candidates.append((score, asset))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in candidates]


def select_best_library_asset(
    assets: List[ReleaseAsset],
    host: HostPlatform,
    preferred_rust_tag: str = "auto",
    host_rustc: Optional[str] = None,
) -> Optional[ReleaseAsset]:
    """返回优先级最高的适配动态库产物。"""
    ranked = rank_library_assets(
        assets, host, preferred_rust_tag=preferred_rust_tag, host_rustc=host_rustc
    )
    return ranked[0] if ranked else None


def select_resource_asset(assets: List[ReleaseAsset]) -> Optional[ReleaseAsset]:
    """若 Release 单独上传了资源压缩包（如 resources.zip），优先识别并返回它。"""
    for asset in assets:
        name_lower = asset.name.lower()
        if any(name_lower.endswith(ext) for ext in _ARCHIVE_EXTS):
            if any(kw in name_lower for kw in ("resource", "assets", "images")):
                return asset
    return None


def _safe_extract_path(base_dir: Path, rel_parts: List[str]) -> Optional[Path]:
    """防止 Zip Slip / 路径穿越：仅允许落在 base_dir 之内的相对路径。"""
    if not rel_parts:
        return None
    clean_parts = [p for p in rel_parts if p and p not in (".", "..")]
    if len(clean_parts) != len(rel_parts):
        return None
    target = (base_dir / Path(*clean_parts)).resolve()
    base_resolved = base_dir.resolve()
    if target == base_resolved or not target.is_relative_to(base_resolved):
        return None
    return target


def _extract_library_from_archive(
    archive_bytes: bytes, archive_name: str, lib_ext: str
) -> Optional[Tuple[str, bytes]]:
    """从 zip / tar.gz 压缩包中提取匹配的动态链接库 `(文件名, 字节)`。"""
    lower = archive_name.lower()
    if lower.endswith(".zip") or archive_bytes[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                fname = Path(info.filename).name
                if fname.lower().endswith(lib_ext):
                    return fname, zf.read(info)
    elif lower.endswith((".tar.gz", ".tgz")):
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                fname = Path(member.name).name
                if fname.lower().endswith(lib_ext):
                    f = tf.extractfile(member)
                    if f is not None:
                        return fname, f.read()
    return None


def _extract_resources_from_archive(archive_bytes: bytes, archive_name: str, resources_dir: Path) -> int:
    """从仓库源码包或资源压缩包中提取 `resources/` 下的图片/字体到 `$MEME_HOME/resources/`。"""
    resources_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0

    def _resolve_rel_parts(member_path: str) -> Optional[List[str]]:
        parts = [p for p in member_path.replace("\\", "/").split("/") if p]
        if not parts:
            return None
        # 优先匹配任意层级的 `resources/...`（例如 repo-v0.0.6/resources/images/foo/0.png）
        for idx, seg in enumerate(parts):
            if seg.lower() == "resources" and idx + 1 < len(parts):
                return parts[idx + 1 :]
        # 若本身是独立资源包（顶层直接是 images/... 或 fonts/...）
        if parts[0].lower() in ("images", "fonts"):
            return parts
        if len(parts) >= 2 and parts[1].lower() in ("images", "fonts"):
            return parts[1:]
        return None

    lower = archive_name.lower()
    if lower.endswith(".zip") or archive_bytes[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = _resolve_rel_parts(info.filename)
                if not rel:
                    continue
                target = _safe_extract_path(resources_dir, rel)
                if target is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
                extracted += 1
    elif lower.endswith((".tar.gz", ".tgz")):
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                rel = _resolve_rel_parts(member.name)
                if not rel:
                    continue
                target = _safe_extract_path(resources_dir, rel)
                if target is None:
                    continue
                f = tf.extractfile(member)
                if f is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f.read())
                extracted += 1

    return extracted


class ExternalPackManager:
    """管理第三方 meme-generator-rs 表情包仓库的下载、资源同步、config.toml 配置与启动更新检测。"""

    def __init__(
        self,
        data_dir: Path,
        meme_home: Path,
        *,
        github_proxy: str = "",
        github_token: str = "",
        preferred_rust_tag: str = "auto",
        auto_update_config: bool = True,
        host_rustc: Optional[str] = None,
        verify_rustc_abi: bool = True,
        timeout: int = 60,
    ):
        self.data_dir = Path(data_dir)
        self.meme_home = Path(meme_home)
        self.libraries_dir = self.meme_home / "libraries"
        self.incompatible_dir = self.meme_home / "libraries_incompatible"
        self.resources_dir = self.meme_home / "resources"
        self.state_path = self.data_dir / "external_packs_state.json"

        self.github_proxy = (github_proxy or "").strip()
        if self.github_proxy and not self.github_proxy.endswith("/"):
            self.github_proxy += "/"
        self.github_token = (github_token or "").strip()
        self.preferred_rust_tag = (preferred_rust_tag or "auto").strip()
        self.auto_update_config = auto_update_config
        self.host_rustc: Optional[str] = (host_rustc or "").strip() or None
        self.verify_rustc_abi = bool(verify_rustc_abi)
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None
        self.host = detect_host_platform()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _apply_proxy(self, url: str) -> str:
        """仅对 github.com 文件下载应用可选加速代理，不改写 api.github.com。"""
        if self.github_proxy and url.startswith(("https://github.com/", "https://raw.githubusercontent.com/")):
            return f"{self.github_proxy}{url}"
        return url

    def _github_api_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "astrbot_plugin_mememaker_api",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        return headers

    def load_state(self) -> Dict[str, Dict[str, Any]]:
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning(f"读取第三方表情库状态文件失败（将重建）: {e}")
            return {}

    def save_state(self, state: Dict[str, Dict[str, Any]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(self.data_dir), suffix=".json.tmp", delete=False
        ) as tmp:
            json.dump(state, tmp, ensure_ascii=False, indent=2)
            tmp_path = tmp.name
        os.replace(tmp_path, self.state_path)

    def apply_pending_updates(self) -> int:
        """在 meme_generator 首次加载前，把此前因 Windows DLL 占用而暂存的 `.pending` 文件落位。"""
        if not self.libraries_dir.exists():
            return 0
        applied = 0
        for pending in self.libraries_dir.glob("*.pending"):
            target = pending.with_name(pending.name[: -len(".pending")])
            try:
                os.replace(pending, target)
                applied += 1
                logger.info(f"已应用待生效的动态库更新: {target.name}")
            except OSError as e:
                logger.warning(f"应用待生效动态库 {pending.name} 失败: {e}")
        return applied

    def quarantine_incompatible_libraries(self) -> List[Tuple[str, str]]:
        """在本地 `meme_generator` 加载前隔离与本体 rustc 版本不一致的动态库，防止进程段错误崩溃。

        返回被隔离的 `(文件名, 检测到的 rustc 版本)` 列表。
        """
        if not self.verify_rustc_abi or not self.host_rustc or not self.libraries_dir.exists():
            return []
        quarantined: List[Tuple[str, str]] = []
        for entry in list(self.libraries_dir.iterdir()):
            if not entry.is_file() or entry.suffix.lower() not in _LIBRARY_EXTS:
                continue
            lib_rustc = detect_binary_rustc_version(entry)
            if lib_rustc and lib_rustc != self.host_rustc:
                self.incompatible_dir.mkdir(parents=True, exist_ok=True)
                dest = self.incompatible_dir / entry.name
                try:
                    os.replace(entry, dest)
                    quarantined.append((entry.name, lib_rustc))
                    logger.error(
                        f"[ABI 保护] 已将动态库 {entry.name}（rustc {lib_rustc}）移至 {dest}："
                        f"与本地 meme-generator 本体（rustc {self.host_rustc}）ABI 不兼容，"
                        "直接加载会导致 Python 进程段错误崩溃。"
                    )
                except OSError as e:
                    logger.error(f"[ABI 保护] 隔离不兼容动态库 {entry.name} 失败: {e}")
        return quarantined

    # ------------------------------------------------------------------ Release / Actions 查询

    async def _fetch_release_via_api(self, owner: str, repo: str) -> Tuple[Optional[PackReleaseInfo], int]:
        session = await self._get_session()
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        try:
            async with session.get(url, headers=self._github_api_headers()) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    tag = str(data.get("tag_name") or "").strip()
                    assets = [
                        ReleaseAsset(
                            name=str(a.get("name") or ""),
                            download_url=str(a.get("browser_download_url") or ""),
                            updated_at=str(a.get("updated_at") or ""),
                        )
                        for a in (data.get("assets") or [])
                        if a.get("name") and a.get("browser_download_url")
                    ]
                    if tag:
                        return PackReleaseInfo(
                            repo_key=f"{owner}/{repo}",
                            version=tag,
                            tag=tag,
                            source="release_api",
                            assets=assets,
                        ), 200
                return None, resp.status
        except Exception as e:
            logger.debug(f"GitHub API 查询 {owner}/{repo} 失败: {e}")
            return None, 0

    async def _fetch_release_via_web(self, owner: str, repo: str) -> Optional[PackReleaseInfo]:
        """无 Token / API 限流时的降级查询：通过 GitHub Web 重定向与 expanded_assets 获取最新版本与产物列表。"""
        session = await self._get_session()
        headers = {"User-Agent": "Mozilla/5.0"}
        latest_url = self._apply_proxy(f"https://github.com/{owner}/{repo}/releases/latest")
        try:
            async with session.get(latest_url, headers=headers, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                final_url = str(resp.url)
                if "/releases/tag/" not in final_url:
                    return None
                tag = unquote(final_url.split("/releases/tag/", 1)[1].split("?", 1)[0].strip("/"))
                if not tag:
                    return None

            expanded_url = self._apply_proxy(
                f"https://github.com/{owner}/{repo}/releases/expanded_assets/{quote(tag, safe='')}"
            )
            assets: List[ReleaseAsset] = []
            async with session.get(expanded_url, headers=headers) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    seen = set()
                    for href in _EXPANDED_ASSET_HREF_RE.findall(html):
                        if href in seen:
                            continue
                        seen.add(href)
                        fname = unquote(href.rsplit("/", 1)[-1])
                        assets.append(
                            ReleaseAsset(
                                name=fname,
                                download_url=f"https://github.com{href}",
                            )
                        )
            return PackReleaseInfo(
                repo_key=f"{owner}/{repo}",
                version=tag,
                tag=tag,
                source="release_web",
                assets=assets,
            )
        except Exception as e:
            logger.debug(f"GitHub Web 查询 {owner}/{repo} 失败: {e}")
            return None

    async def _fetch_actions_artifacts(self, owner: str, repo: str) -> Optional[PackReleaseInfo]:
        """针对未发布 Release、仅通过 GitHub Actions 构建动态库的仓库（如 meme-generator-contrib-rs）。"""
        session = await self._get_session()
        default_branch = "main"
        try:
            async with session.get(
                f"https://api.github.com/repos/{owner}/{repo}",
                headers=self._github_api_headers(),
            ) as repo_resp:
                if repo_resp.status == 200:
                    repo_data = await repo_resp.json()
                    default_branch = str(repo_data.get("default_branch") or "main")
        except Exception:
            pass

        assets: List[ReleaseAsset] = []
        version = f"branch:{default_branch}"
        try:
            async with session.get(
                f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts?per_page=30",
                headers=self._github_api_headers(),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    seen_names = set()
                    for art in data.get("artifacts") or []:
                        if art.get("expired"):
                            continue
                        name = str(art.get("name") or "")
                        dl_url = str(art.get("archive_download_url") or "")
                        if not name or not dl_url or name in seen_names:
                            continue
                        seen_names.add(name)
                        run_sha = str((art.get("workflow_run") or {}).get("head_sha") or "")
                        art_id = str(art.get("id") or "")
                        if version.startswith("branch:") and (run_sha or art_id):
                            version = f"actions:{run_sha[:12] or art_id}"
                        assets.append(
                            ReleaseAsset(
                                name=name,
                                download_url=dl_url,
                                updated_at=str(art.get("updated_at") or ""),
                                is_actions_artifact=True,
                            )
                        )
        except Exception as e:
            logger.debug(f"查询 {owner}/{repo} Actions artifacts 失败: {e}")

        return PackReleaseInfo(
            repo_key=f"{owner}/{repo}",
            version=version,
            tag="",
            source="actions" if assets else "source_only",
            assets=assets,
            default_branch=default_branch,
        )

    async def fetch_latest_info(self, owner: str, repo: str) -> PackReleaseInfo:
        """获取仓库最新版本与可用产物（优先 Release API → Web 降级 → Actions Artifacts）。"""
        info, status = await self._fetch_release_via_api(owner, repo)
        if info is not None:
            return info
        if status != 404:
            web_info = await self._fetch_release_via_web(owner, repo)
            if web_info is not None:
                return web_info
        actions_info = await self._fetch_actions_artifacts(owner, repo)
        if actions_info is not None:
            return actions_info
        return PackReleaseInfo(
            repo_key=f"{owner}/{repo}",
            version="branch:main",
            tag="",
            source="source_only",
            assets=[],
            default_branch="main",
        )

    # ------------------------------------------------------------------ 下载与落盘

    async def _download_bytes(self, url: str, *, use_api_auth: bool = False) -> bytes:
        session = await self._get_session()
        if use_api_auth:
            headers = self._github_api_headers()
            final_url = url
        else:
            headers = {"User-Agent": "Mozilla/5.0"}
            final_url = self._apply_proxy(url)
        async with session.get(final_url, headers=headers, allow_redirects=True) as resp:
            resp.raise_for_status()
            return await resp.read()

    async def _download_library_asset(
        self, owner: str, repo: str, asset: ReleaseAsset, default_branch: str
    ) -> Tuple[str, bytes]:
        if asset.is_actions_artifact:
            if self.github_token:
                raw_bytes = await self._download_bytes(asset.download_url, use_api_auth=True)
            else:
                # 无 Token 时尝试通过 nightly.link 拉取公开仓库的 Actions 构建产物
                raw_bytes = None
                for wf in ("build.yml", "release.yml", "ci.yml"):
                    nl_url = (
                        f"https://nightly.link/{owner}/{repo}/workflows/"
                        f"{wf}/{default_branch}/{quote(asset.name, safe='')}.zip"
                    )
                    try:
                        raw_bytes = await self._download_bytes(nl_url, use_api_auth=False)
                        break
                    except Exception:
                        continue
                if raw_bytes is None:
                    raise RuntimeError(
                        f"仓库 {owner}/{repo} 仅在 GitHub Actions 提供动态库产物，"
                        "请在插件配置 `external_packs.github_token` 中填写 GitHub Token 后重试。"
                    )
        else:
            raw_bytes = await self._download_bytes(asset.download_url, use_api_auth=False)

        if asset.name.lower().endswith(self.host.lib_ext) and not asset.is_actions_artifact:
            return Path(asset.name).name, raw_bytes

        extracted = await asyncio.to_thread(
            _extract_library_from_archive, raw_bytes, asset.name, self.host.lib_ext
        )
        if not extracted:
            raise RuntimeError(f"产物 {asset.name} 中未找到 {self.host.lib_ext} 动态库文件")
        return extracted

    def _write_library_file(
        self, filename: str, lib_bytes: bytes, old_filename: Optional[str] = None
    ) -> Tuple[str, bool]:
        """写入动态库文件到 `$MEME_HOME/libraries/`；若 Windows 占用则写入 `.pending`。

        返回 `(最终文件名, 是否暂存待重启落位)`。
        """
        self.libraries_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name
        target_path = self.libraries_dir / safe_name

        with tempfile.NamedTemporaryFile(
            dir=str(self.libraries_dir), suffix=".lib.tmp", delete=False
        ) as tmp:
            tmp.write(lib_bytes)
            tmp_path = tmp.name

        pending = False
        try:
            os.replace(tmp_path, target_path)
        except PermissionError:
            # Windows 下已 dlopen 的 DLL 无法原地替换：暂存为 .pending，下次启动加载前自动替换
            pending_path = self.libraries_dir / f"{safe_name}.pending"
            os.replace(tmp_path, pending_path)
            pending = True
            logger.warning(
                f"动态库 {safe_name} 正在被当前进程占用，已暂存为 {pending_path.name}，重启 AstrBot 后自动生效。"
            )
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

        if old_filename and old_filename != safe_name:
            old_path = self.libraries_dir / Path(old_filename).name
            if old_path.exists():
                try:
                    old_path.unlink()
                except OSError as e:
                    logger.debug(f"清理旧版本动态库 {old_path.name} 失败: {e}")

        return safe_name, pending

    async def _sync_resources(self, owner: str, repo: str, info: PackReleaseInfo) -> int:
        res_asset = select_resource_asset(info.assets)
        if res_asset is not None:
            archive_bytes = await self._download_bytes(res_asset.download_url)
            return await asyncio.to_thread(
                _extract_resources_from_archive, archive_bytes, res_asset.name, self.resources_dir
            )

        candidate_urls: List[Tuple[str, str]] = []
        if info.tag:
            candidate_urls.append(
                (f"{repo}-{info.tag}.zip", f"https://github.com/{owner}/{repo}/archive/refs/tags/{quote(info.tag, safe='')}.zip")
            )
        candidate_urls.append(
            (f"{repo}-{info.default_branch}.zip", f"https://github.com/{owner}/{repo}/archive/refs/heads/{info.default_branch}.zip")
        )
        if info.default_branch != "master":
            candidate_urls.append(
                (f"{repo}-master.zip", f"https://github.com/{owner}/{repo}/archive/refs/heads/master.zip")
            )

        last_err: Optional[Exception] = None
        for archive_name, url in candidate_urls:
            try:
                archive_bytes = await self._download_bytes(url)
                return await asyncio.to_thread(
                    _extract_resources_from_archive, archive_bytes, archive_name, self.resources_dir
                )
            except Exception as e:
                last_err = e
                continue
        if last_err is not None:
            logger.warning(f"下载 {owner}/{repo} 表情资源包失败: {last_err}")
        return 0

    # ------------------------------------------------------------------ 公开操作接口

    async def sync_repo(
        self, raw_repo: str, *, force: bool = False, check_updates: bool = True
    ) -> PackSyncResult:
        """安装或检测更新单个第三方表情包仓库。"""
        try:
            owner, repo = parse_github_repo(raw_repo)
        except ValueError as e:
            return PackSyncResult(repo_key=str(raw_repo), status="failed", message=str(e))

        repo_key = f"{owner}/{repo}"
        state = self.load_state()
        prev = state.get(repo_key) or {}
        prev_lib = prev.get("library_file", "")
        prev_lib_path = self.libraries_dir / prev_lib if prev_lib else None
        lib_exists = bool(prev_lib_path and prev_lib_path.exists())
        # 若现有本地动态库与当前本体 rustc ABI 不匹配，视为失效必须重新下载匹配版本
        existing_abi_ok = True
        if lib_exists and self.verify_rustc_abi and self.host_rustc and prev_lib_path is not None:
            existing_rustc = await asyncio.to_thread(detect_binary_rustc_version, prev_lib_path)
            if existing_rustc and existing_rustc != self.host_rustc:
                logger.warning(
                    f"检测到已安装的 {prev_lib}（rustc {existing_rustc}）与本体（rustc {self.host_rustc}）不匹配，将尝试切换至兼容产物。"
                )
                existing_abi_ok = False

        if prev and lib_exists and existing_abi_ok and not force and not check_updates:
            return PackSyncResult(
                repo_key=repo_key,
                status="up_to_date",
                version=prev.get("version", ""),
                library_file=prev_lib,
                message="已安装（已跳过更新检测）",
            )

        try:
            info = await self.fetch_latest_info(owner, repo)
            ranked_assets = rank_library_assets(
                info.assets,
                self.host,
                preferred_rust_tag=self.preferred_rust_tag,
                host_rustc=self.host_rustc,
            )
            lib_asset = ranked_assets[0] if ranked_assets else None

            # 版本对比：已安装、文件存在、ABI 兼容、版本与产物均未变化则跳过下载
            if (
                prev
                and lib_exists
                and existing_abi_ok
                and not force
                and prev.get("version") == info.version
                and (lib_asset is None or prev.get("asset_name") == lib_asset.name)
                and (lib_asset is None or not lib_asset.updated_at or prev.get("asset_updated_at") == lib_asset.updated_at)
            ):
                if self.auto_update_config:
                    await asyncio.to_thread(ensure_config_toml, self.meme_home, True)
                return PackSyncResult(
                    repo_key=repo_key,
                    status="up_to_date",
                    version=info.version,
                    library_file=prev_lib,
                    message=f"已是最新版本（{info.version}）",
                )

            # 1. 下载并安装动态库（.so / .dll / .dylib），按优先级依次尝试并通过 rustc ABI 校验
            saved_lib_name = prev_lib if existing_abi_ok else ""
            pending_restart = False
            lib_error = ""
            chosen_asset: Optional[ReleaseAsset] = None
            detected_lib_rustc: Optional[str] = None
            abi_mismatch_errors: List[str] = []

            if ranked_assets:
                for candidate in ranked_assets:
                    try:
                        raw_lib_name, lib_bytes = await self._download_library_asset(
                            owner, repo, candidate, info.default_branch
                        )
                    except Exception as e:
                        lib_error = str(e)
                        logger.warning(f"下载 {repo_key} 动态库 {candidate.name} 失败: {e}")
                        continue

                    cand_rustc = await asyncio.to_thread(detect_binary_rustc_version, lib_bytes)
                    if (
                        self.verify_rustc_abi
                        and self.host_rustc
                        and cand_rustc
                        and cand_rustc != self.host_rustc
                    ):
                        mismatch_msg = (
                            f"{candidate.name} 编译自 rustc {cand_rustc}，"
                            f"与本地本体 rustc {self.host_rustc} 不兼容（已拦截以防段错误）"
                        )
                        abi_mismatch_errors.append(mismatch_msg)
                        logger.warning(f"[ABI 保护] {repo_key}: {mismatch_msg}")
                        continue

                    saved_lib_name, pending_restart = await asyncio.to_thread(
                        self._write_library_file, raw_lib_name, lib_bytes, prev_lib or None
                    )
                    chosen_asset = candidate
                    detected_lib_rustc = cand_rustc
                    lib_error = ""
                    break

                if chosen_asset is None and abi_mismatch_errors:
                    lib_error = "；".join(abi_mismatch_errors)
                    # 若先前残留了不兼容旧库，将其隔离避免崩溃
                    if prev_lib_path is not None and prev_lib_path.exists() and not existing_abi_ok:
                        await asyncio.to_thread(self.quarantine_incompatible_libraries)
            else:
                lib_error = (
                    f"未在 {repo_key} 中找到适配当前平台"
                    f"（{self.host.os_name}/{self.host.arch}, {self.host.lib_ext}）的动态库产物"
                )
                logger.warning(lib_error)

            # 2. 下载并提取表情资源（resources/images、resources/fonts）
            resource_count = await self._sync_resources(owner, repo, info)

            # 3. 自动开启 $MEME_HOME/config.toml 的 load_external_memes = true
            if self.auto_update_config and (saved_lib_name or lib_exists):
                await asyncio.to_thread(ensure_config_toml, self.meme_home, True)

            if lib_error and not saved_lib_name:
                return PackSyncResult(
                    repo_key=repo_key,
                    status="partial" if resource_count > 0 else "failed",
                    version=info.version,
                    resource_count=resource_count,
                    message=f"{lib_error}" + (f"（已同步 {resource_count} 个资源文件）" if resource_count else ""),
                )

            # 4. 持久化状态
            effective_asset = chosen_asset or lib_asset
            state[repo_key] = {
                "repo_url": f"https://github.com/{repo_key}",
                "version": info.version,
                "source": info.source,
                "asset_name": effective_asset.name if effective_asset else prev.get("asset_name", ""),
                "asset_updated_at": effective_asset.updated_at if effective_asset else prev.get("asset_updated_at", ""),
                "library_file": saved_lib_name,
                "rustc_version": detected_lib_rustc or prev.get("rustc_version", ""),
                "resource_count": resource_count,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self.save_state(state)

            if pending_restart:
                status = "pending_restart"
                msg = f"已暂存更新 {info.version}（{saved_lib_name}，同步 {resource_count} 个资源），重启 AstrBot 后生效"
            elif prev:
                status = "updated"
                msg = f"已更新至 {info.version}（{saved_lib_name}，同步 {resource_count} 个资源）"
            else:
                status = "installed"
                msg = f"已安装 {info.version}（{saved_lib_name}，同步 {resource_count} 个资源）"

            logger.info(f"第三方表情库 {repo_key}: {msg}")
            return PackSyncResult(
                repo_key=repo_key,
                status=status,
                version=info.version,
                library_file=saved_lib_name,
                resource_count=resource_count,
                message=msg,
            )

        except Exception as e:
            logger.error(f"同步第三方表情库 {repo_key} 失败: {e}", exc_info=True)
            return PackSyncResult(
                repo_key=repo_key,
                status="failed",
                message=f"同步失败: {e}",
            )

    async def sync_all(
        self, repo_list: List[str], *, force: bool = False, check_updates: bool = True
    ) -> List[PackSyncResult]:
        """同步所有已配置的第三方表情包仓库，并清理已从配置中移除的托管动态库。"""
        await asyncio.to_thread(self.apply_pending_updates)

        normalized_keys: List[Tuple[str, str]] = []
        seen = set()
        for raw in repo_list or []:
            raw_str = str(raw or "").strip()
            if not raw_str:
                continue
            try:
                owner, repo = parse_github_repo(raw_str)
                key = f"{owner}/{repo}"
                if key not in seen:
                    seen.add(key)
                    normalized_keys.append((key, raw_str))
            except ValueError as e:
                logger.warning(f"跳过无效的第三方表情库地址 '{raw_str}': {e}")

        # 若用户从配置中移除了之前托管的仓库，清理其对应的托管动态库文件（不动用户手动放的库）
        state = self.load_state()
        removed_keys = [k for k in list(state.keys()) if k not in seen]
        for old_key in removed_keys:
            self.remove_pack(old_key)

        results: List[PackSyncResult] = []
        for _, raw_str in normalized_keys:
            res = await self.sync_repo(raw_str, force=force, check_updates=check_updates)
            results.append(res)

        # 兜底扫描：隔离任何与本地本体 rustc 不匹配的残留或手动放入的动态库，确保不引发段错误
        await asyncio.to_thread(self.quarantine_incompatible_libraries)

        # 若配置了外部仓库或 libraries 目录已有动态库，确保 config.toml 已启用外部加载
        if self.auto_update_config and (
            normalized_keys
            or (
                self.libraries_dir.exists()
                and any(
                    p.suffix.lower() in _LIBRARY_EXTS
                    for p in self.libraries_dir.iterdir()
                    if p.is_file()
                )
            )
        ):
            try:
                await asyncio.to_thread(ensure_config_toml, self.meme_home, True)
            except Exception as e:
                logger.warning(f"自动更新 config.toml 失败: {e}")

        return results

    def remove_pack(self, raw_repo: str) -> Tuple[bool, str]:
        """移除指定仓库的托管状态与动态库文件。"""
        try:
            owner, repo = parse_github_repo(raw_repo)
            repo_key = f"{owner}/{repo}"
        except ValueError:
            repo_key = str(raw_repo or "").strip()

        state = self.load_state()
        entry = state.pop(repo_key, None)
        if entry is None:
            return False, f"未找到已安装的第三方表情库: {repo_key}"

        lib_file = entry.get("library_file", "")
        if lib_file:
            for candidate in (
                self.libraries_dir / Path(lib_file).name,
                self.libraries_dir / f"{Path(lib_file).name}.pending",
            ):
                if candidate.exists():
                    try:
                        candidate.unlink()
                    except OSError as e:
                        logger.warning(f"删除动态库 {candidate.name} 失败（可能正被占用）: {e}")

        self.save_state(state)
        logger.info(f"已移除第三方表情库托管记录与动态库: {repo_key}")
        return True, f"已移除 {repo_key}" + (f"（动态库: {lib_file}）" if lib_file else "")
