import asyncio
import hashlib
import importlib.util
import json
import os
import platform
import re
import sys
import tarfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse
from uuid import uuid4

import aiohttp
from astrbot.api import logger

from .pack_files import (
    MAX_DOWNLOAD,
    _extract_resources_from_archive,
    atomic_write,
    check_path,
    library_candidates,
    matches_binary,
    probe_library,
    valid_name,
)

_PACK_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
    aiohttp.ClientError,
    tarfile.TarError,
    zipfile.BadZipFile,
)
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_EXPANDED_ASSET_HREF_RE = re.compile(r'href="(/[^"]+?/releases/download/[^"]+)"')
_RUSTC_VERSION_RE = re.compile(rb"rustc version ([0-9]+\.[0-9]+\.[0-9]+)(?=[\s\x00]|$)")
_SEMVER_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_LIBRARY_EXTS = (".so", ".dll", ".dylib")
_ARCHIVE_EXTS = (".zip", ".tar.gz", ".tgz")
_IGNORED_ASSET_EXTS = (
    ".sha256",
    ".sha512",
    ".md5",
    ".sig",
    ".asc",
    ".txt",
    ".json",
    ".md",
)

_OS_KEYWORDS: dict[str, tuple[str, ...]] = {
    "windows": ("windows", "win64", "win32", "win", "msvc"),
    "linux": ("linux", "manylinux", "gnu", "musl"),
    "macos": ("macos", "darwin", "osx", "apple"),
    "android": ("android",),
}

_ARCH_KEYWORDS: dict[str, tuple[str, ...]] = {
    "x86_64": ("x86_64", "amd64", "x64", "win64"),
    "aarch64": ("aarch64", "arm64"),
}


@dataclass(frozen=True)
class HostPlatform:
    os_name: str  # "linux" | "windows" | "macos" | "android"
    arch: str  # "x86_64" | "aarch64" | ...
    lib_ext: str  # ".so" | ".dll" | ".dylib"


@dataclass
class ReleaseAsset:
    name: str
    download_url: str
    updated_at: str = ""
    is_actions_artifact: bool = False


@dataclass
class PackReleaseInfo:
    version: str
    tag: str
    source: str  # "release_api" | "release_web" | "actions" | "source_only"
    assets: list[ReleaseAsset] = field(default_factory=list)
    default_branch: str = ""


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
    elif plat.startswith(("linux", "android")):
        if (
            plat.startswith("android")
            or hasattr(sys, "getandroidapilevel")
            or os.environ.get("ANDROID_ROOT")
        ):
            os_name, lib_ext = "android", ".so"
        else:
            os_name, lib_ext = "linux", ".so"
    else:
        os_name, lib_ext = plat, ".so"

    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64", "x64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        arch = machine or "unknown"

    return HostPlatform(os_name=os_name, arch=arch, lib_ext=lib_ext)


def detect_binary_rustc_version(source: Path | bytes) -> str | None:
    """从编译产物（.so / .dylib / .pyd / .dll）字节中提取嵌入的 rustc 版本号。

    纯只读扫描，不执行 dlopen，零崩溃风险；Linux/macOS 的 Rust 产物通常在 .comment 段
    包含 `rustc version X.Y.Z (...)`。若产物已剥离该信息（如部分 Windows DLL），返回 None。
    """
    try:
        data = (
            source
            if isinstance(source, (bytes, bytearray, memoryview))
            else Path(source).read_bytes()
        )
    except OSError:
        return None
    versions = set(_RUSTC_VERSION_RE.findall(data))
    if len(versions) == 1:
        return versions.pop().decode("ascii")
    return None


def detect_local_meme_generator_rustc() -> str | None:
    """在不导入 `meme_generator` 的前提下，探测已安装的本地 Rust 本体所用的 rustc 版本。

    只接受当前安装的二进制证据；不同平台或重打包的同版本 wheel 可能由不同工具链构建。
    """
    try:
        spec = importlib.util.find_spec("meme_generator")
    except (ImportError, ValueError, OSError):
        spec = None

    if spec is not None:
        candidates: list[Path] = []
        if spec.origin and spec.origin.endswith((".so", ".pyd", ".dylib")):
            candidates.append(Path(spec.origin))
        for loc in spec.submodule_search_locations or []:
            loc_path = Path(loc)
            if loc_path.is_dir():
                for ext in ("*.so", "*.pyd", "*.dylib"):
                    candidates.extend(loc_path.glob(ext))
        versions = {detect_binary_rustc_version(path) for path in candidates}
        if len(versions) == 1:
            return versions.pop()
    return None


def parse_github_repo(raw: str) -> tuple[str, str]:
    """将各种形式的 GitHub 仓库输入解析为 `(owner, repo)`。

    支持：
    - `https://github.com/anyliew/jj-emoji`
    - `https://github.com/anyliew/jj-emoji.git`
    - `https://github.com/anyliew/jj-emoji/releases`
    - `https://ghfast.top/https://github.com/anyliew/jj-emoji`
    - `github.com/anyliew/jj-emoji`
    - `anyliew/jj-emoji`
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError("仓库地址不能为空")

    # 剥离可能前置的镜像加速代理，例如 https://ghfast.top/https://github.com/owner/repo
    embedded_gh = re.fullmatch(
        r"(?:https?://[\w.:-]+/)?https?://(?:www\.)?github\.com/(.+)",
        text,
        re.IGNORECASE,
    )
    if embedded_gh:
        path = embedded_gh.group(1)
    elif text.lower().startswith("github.com/"):
        path = text[len("github.com/") :]
    elif "://" in text:
        raise ValueError("暂仅支持 GitHub 仓库地址")
    else:
        path = text

    parts = path.removesuffix("/").split("/")
    if len(parts) != 2 and parts[2:] not in (["releases"], ["releases", "latest"]):
        raise ValueError("请使用 https://github.com/owner/repo 或 owner/repo 格式")

    owner = parts[0].strip()
    repo = parts[1].strip()
    repo = repo.removesuffix(".git")

    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner):
        raise ValueError("非法的仓库所有者")
    if len(repo) > 100 or not repo.strip(".") or not _REPO_SEGMENT_RE.fullmatch(repo):
        raise ValueError("非法的仓库名称")
    return owner, repo


def _external_enabled(home: Path) -> bool | None:
    """与本体一致：缺省不加载外部库。不能读取配置时不能假定已关闭。"""
    try:
        text = check_path(home / "config.toml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    try:
        meme = tomllib.loads(text).get("meme", {})
    except tomllib.TOMLDecodeError:
        logger.warning("本体配置无法解析，保留原文件并检查外部库")
        return None
    return meme.get("load_external_memes") is True if isinstance(meme, dict) else None


def ensure_config_toml(meme_home: Path) -> bool:
    """确保 `$MEME_HOME/config.toml` 已开启 `load_external_memes = true`。

    采用保留原文件注释与其他段落的增量更新方式，并在落盘前用 `tomllib` 校验语法合法性。
    返回值表示是否对文件做了写入修改。
    """
    meme_home.mkdir(parents=True, exist_ok=True)
    config_path = check_path(meme_home / "config.toml")

    existing_text = ""
    if config_path.exists():
        existing_text = config_path.read_text(encoding="utf-8")

    parsed = tomllib.loads(existing_text)
    if parsed.get("meme", {}).get("load_external_memes") is True:
        return False

    lines = existing_text.splitlines()
    start = next(
        (
            i + 1
            for i, line in enumerate(lines)
            if re.fullmatch(r"\s*\[\s*meme\s*\]\s*(?:#.*)?", line)
        ),
        None,
    )
    if start is None:
        lines.extend(
            ["[meme]", "load_builtin_memes = true", "load_external_memes = true"]
        )
    elif "load_external_memes" not in parsed.get("meme", {}):
        lines.insert(start, "load_external_memes = true")
    else:
        for i in range(start, len(lines)):
            if lines[i].lstrip().startswith("["):
                break
            lines[i], count = re.subn(
                r"^(\s*load_external_memes\s*=\s*)false\b", r"\g<1>true", lines[i]
            )
            if count:
                break
    new_text = "\n".join(lines) + "\n"

    # 写盘前验证 TOML 语法，防止破坏原配置
    if tomllib.loads(new_text).get("meme", {}).get("load_external_memes") is not True:
        raise ValueError("无法安全修改现有的 TOML 配置")
    atomic_write(config_path, new_text.encode("utf-8"))
    logger.info("已在插件自管目录开启外部表情加载")
    return True


def _tokenize_name(name: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t]


def _platforms(tokens: list[str]) -> set[str]:
    found = {
        os_key
        for os_key, keywords in _OS_KEYWORDS.items()
        if set(tokens).intersection(keywords)
    }
    if found.intersection({"windows", "android"}) and "linux" not in tokens:
        found.discard("linux")  # windows-gnu / linux-android
    return found


def _architectures(tokens: list[str], name_lower: str) -> set[str]:
    found = {
        key
        for key, keywords in _ARCH_KEYWORDS.items()
        if set(tokens).intersection(keywords)
    }
    if re.search(r"(?<![a-z0-9])x86[_-]64(?![a-z0-9])", name_lower):
        found.add("x86_64")
    return found


def rank_library_assets(
    assets: list[ReleaseAsset],
    host: HostPlatform,
    host_rustc: str | None = None,
) -> list[ReleaseAsset]:
    """优先选择匹配本体工具链的产物。文件名只用于排序，最终仍须核对二进制。"""
    rustc_target = (host_rustc or "").strip().lower()
    candidates = []

    for asset in assets:
        name_lower = asset.name.lower()
        if any(name_lower.endswith(ext) for ext in _IGNORED_ASSET_EXTS):
            continue
        # 跳过纯资源包与源码包
        if not name_lower.endswith(host.lib_ext) and set(
            _tokenize_name(name_lower)
        ).intersection({"source", "resources", "assets", "fonts"}):
            continue

        is_direct_lib = name_lower.endswith(host.lib_ext)
        is_archive = any(name_lower.endswith(ext) for ext in _ARCHIVE_EXTS)
        # Actions artifact 名称通常不带扩展名（下载回来是 zip）
        is_actions = asset.is_actions_artifact
        if not (is_direct_lib or is_archive or is_actions):
            continue

        tokens = _tokenize_name(asset.name)
        systems = _platforms(tokens)
        arches = _architectures(tokens, name_lower)
        if (systems and host.os_name not in systems) or (
            arches and host.arch not in arches
        ):
            continue
        if is_direct_lib and not is_actions and systems != {host.os_name}:
            continue

        versions = _SEMVER_RE.findall(name_lower)
        score = (
            systems == {host.os_name} and arches == {host.arch},
            rustc_target in versions,
            is_direct_lib,
            "stable" in tokens,
        )
        if host.os_name == "linux":
            musl = platform.libc_ver()[0].lower() == "musl" or "musl" in getattr(
                sys.implementation, "_multiarch", ""
            )
            if ("musl" in tokens and not musl) or (
                musl and {"gnu", "glibc", "manylinux"}.intersection(tokens)
            ):
                continue
        candidates.append((score, asset))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in candidates]


def select_resource_asset(assets: list[ReleaseAsset]) -> ReleaseAsset | None:
    """若 Release 单独上传了资源压缩包（如 resources.zip），优先识别并返回它。"""
    for asset in assets:
        name_lower = asset.name.lower()
        if name_lower.endswith(_ARCHIVE_EXTS) and any(
            kw in name_lower for kw in ("resource", "assets", "images")
        ):
            return asset
    return None


class ExternalPackManager:
    """管理第三方 meme-generator-rs 表情包仓库的下载、资源同步、config.toml 配置与启动更新检测。"""

    def __init__(
        self,
        data_dir: Path,
        meme_home: Path,
        *,
        github_proxy: str = "",
        github_token: str = "",
        managed_home: bool = True,
        host_rustc: str | None = None,
        timeout: int = 60,
        download_timeout: int = 300,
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
        self.managed_home = managed_home
        self.host_rustc: str | None = (host_rustc or "").strip() or None
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._download_timeout = aiohttp.ClientTimeout(total=download_timeout)
        self._session: aiohttp.ClientSession | None = None
        self.host = detect_host_platform()
        self._sync_lock = asyncio.Lock()
        self._verified: set[tuple[str, str]] = set()

    async def get_host_rustc(self) -> str | None:
        """仅在有外部库或管理员主动查询时读取本体二进制。"""
        if self.host_rustc is None:
            self.host_rustc = await asyncio.to_thread(detect_local_meme_generator_rustc)
        return self.host_rustc

    def _compatible(self, version: str | None) -> bool:
        return bool(
            _SEMVER_RE.fullmatch(self.host_rustc or "") and version == self.host_rustc
        )

    def _isolate(self, entry: Path, reason: str) -> None:
        # 隔离失败必须向上传播，调用者不能继续触发本体的 LazyLock。
        check_path(self.incompatible_dir).mkdir(parents=True, exist_ok=True)
        dest = self.incompatible_dir / entry.name
        if dest.exists():
            dest = dest.with_name(f"{uuid4().hex}-{entry.name}")
        os.replace(entry, dest)
        logger.warning("已隔离 %s：%s", entry.name, reason)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _apply_proxy(self, url: str) -> str:
        """仅对 github.com 文件下载应用可选加速代理，不改写 api.github.com。"""
        if self.github_proxy and url.startswith(
            ("https://github.com/", "https://raw.githubusercontent.com/")
        ):
            return f"{self.github_proxy}{url}"
        return url

    def _github_api_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "astrbot_plugin_mememaker_api",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        return headers

    def load_state(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(check_path(self.state_path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise TypeError("第三方表情库状态文件格式错误")
        result = {}
        for key, entry in data.items():
            canonical = "/".join(parse_github_repo(key)).casefold()
            if (
                canonical != key.casefold()
                or canonical in result
                or not isinstance(entry, dict)
            ):
                raise ValueError("第三方表情库状态记录无效或重复")
            if (
                entry.get("repo_url")
                and "/".join(parse_github_repo(entry["repo_url"])).casefold()
                != canonical
            ):
                raise ValueError("第三方表情库记录与仓库不符")
            if entry.get("library_file"):
                self._library_path(entry["library_file"])
            result[canonical] = entry
        return result

    def save_state(self, state: dict[str, dict[str, Any]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(
            self.state_path, json.dumps(state, ensure_ascii=False, indent=2).encode()
        )

    def _library_path(self, name: str) -> Path:
        if not valid_name(name) or Path(name).suffix.lower() not in _LIBRARY_EXTS:
            raise ValueError("非法动态库文件名")
        return check_path(check_path(self.libraries_dir) / name)

    def _check_owner(self, state: dict, key: str, path: Path) -> None:
        if any(
            other != key
            and row.get("library_file", "").casefold() == path.name.casefold()
            for other, row in state.items()
        ):
            raise ValueError("动态库文件与其他仓库重名，拒绝覆盖或移除")
        entry = state.get(key, {})
        if entry.get("home") and entry["home"] != str(self.meme_home.resolve()):
            raise ValueError("托管目录已变更，拒绝修改其他目录的动态库")
        if path.exists() and path.name != entry.get("library_file"):
            raise ValueError("同名动态库未经托管，拒绝覆盖")
        for item, digest_key in (
            (path, "sha256"),
            (check_path(path.with_name(path.name + ".pending")), "pending_sha256"),
        ):
            if not item.exists():
                continue
            if not entry or not item.is_file():
                raise ValueError("动态库路径已被占用")
            if entry.get(digest_key):
                with item.open("rb") as fp:
                    if (
                        hashlib.file_digest(fp, "sha256").hexdigest()
                        != entry[digest_key]
                    ):
                        raise ValueError("托管动态库已被外部修改，拒绝覆盖或删除")

    def _matches_host(self, name: str, data: bytes) -> bool:
        return (
            valid_name(name)
            and Path(name).suffix == self.host.lib_ext
            and matches_binary(data, self.host.lib_ext, self.host.arch)
            and self._compatible(detect_binary_rustc_version(data))
        )

    async def _verify(self, name: str, data: bytes, expected: str | None = None) -> str:
        """下载、暂存和在用文件走相同的静态检查及试加载。缓存仅在一次同步内有效。"""
        digest = (await asyncio.to_thread(hashlib.sha256, data)).hexdigest()
        if expected and digest != expected:
            raise ValueError("托管动态库的内容已改变")
        if (name, digest) not in self._verified:
            if not await asyncio.to_thread(self._matches_host, name, data):
                raise ValueError("动态库格式、架构或 rustc 版本不匹配或不可确认")
            await probe_library(self.data_dir, name, data, self._timeout.total)
            self._verified.add((name, digest))
        return digest

    @staticmethod
    def _read_library(path: Path) -> bytes:
        with check_path(path).open("rb") as fp:
            return fp.read(MAX_DOWNLOAD + 1)

    async def _apply_pending(self, key, state, target, pending):
        """只处理有记录的暂存库。失败时不触碰现用库，下一次同步可以重新下载。"""
        entry = state[key]
        data = await asyncio.to_thread(self._read_library, pending)
        try:
            digest = await self._verify(target.name, data, entry["pending_sha256"])
        except (ValueError, RuntimeError, TimeoutError) as exc:
            self._isolate(pending, str(exc) or "试加载超时")
            entry.pop("pending_sha256")
            entry["version"] = ""
            await asyncio.to_thread(self.save_state, state)
            raise
        updated = {**entry, "sha256": digest}
        updated.pop("pending_sha256")
        await asyncio.to_thread(self._publish, key, entry, updated, data)
        return PackSyncResult(
            key, "updated", updated["version"], target.name, message="已应用暂存更新"
        )

    async def _guard_active(self):
        """只在本体确实要加载外部库时检查。Rust 会尝试所有三种扩展名。"""
        if not check_path(self.libraries_dir).exists():
            return set()
        paths = [
            p
            for p in self.libraries_dir.iterdir()
            if p.suffix in _LIBRARY_EXTS and check_path(p).is_file()
        ]
        if not paths:
            return set()
        isolated = set()
        state = await asyncio.to_thread(self.load_state)
        owners = {v.get("library_file"): key for key, v in state.items()}
        for path in paths:
            owner = owners.get(path.name)
            data = await asyncio.to_thread(self._read_library, path)
            try:
                await self._verify(
                    path.name, data, state[owner].get("sha256") if owner else None
                )
            except (ValueError, RuntimeError, TimeoutError) as exc:
                if not self.managed_home:
                    if not owner:
                        raise ValueError(
                            f"自定义目录的 {path.name} 未通过试加载，请手动检查或关闭外部加载"
                        ) from exc
                    await asyncio.to_thread(self._check_owner, state, owner, path)
                self._isolate(path, str(exc) or "试加载超时")
                isolated.add(path.name)
        return isolated

    # ------------------------------------------------------------------ Release / Actions 查询

    async def _fetch_release_via_api(
        self, owner: str, repo: str
    ) -> tuple[PackReleaseInfo | None, int]:
        session = await self._get_session()
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        try:
            async with session.get(
                url, headers=self._github_api_headers(), allow_redirects=False
            ) as resp:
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
                        if a.get("name")
                        and str(a.get("browser_download_url"))
                        .casefold()
                        .startswith(
                            f"https://github.com/{owner}/{repo}/releases/download/".casefold()
                        )
                    ]
                    if tag:
                        return PackReleaseInfo(
                            version=tag,
                            tag=tag,
                            source="release_api",
                            assets=assets,
                        ), 200
                return None, resp.status
        except _PACK_ERRORS as e:
            logger.debug(f"GitHub API 查询 {owner}/{repo} 失败: {type(e).__name__}")
            return None, 0

    async def _fetch_release_via_web(
        self, owner: str, repo: str
    ) -> PackReleaseInfo | None:
        """无 Token / API 限流时的降级查询：通过 GitHub Web 重定向与 expanded_assets 获取最新版本与产物列表。"""
        session = await self._get_session()
        headers = {"User-Agent": "Mozilla/5.0"}
        latest_url = self._apply_proxy(
            f"https://github.com/{owner}/{repo}/releases/latest"
        )
        try:
            async with session.get(
                latest_url, headers=headers, allow_redirects=True
            ) as resp:
                if resp.status != 200:
                    return None
                final_url = str(resp.url)
                if "/releases/tag/" not in final_url:
                    return None
                tag = unquote(
                    final_url.split("/releases/tag/", 1)[1].split("?", 1)[0].strip("/")
                )
                if not tag:
                    return None

            expanded_url = self._apply_proxy(
                f"https://github.com/{owner}/{repo}/releases/expanded_assets/{quote(tag, safe='')}"
            )
            assets: list[ReleaseAsset] = []
            async with session.get(expanded_url, headers=headers) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    seen = set()
                    for href in _EXPANDED_ASSET_HREF_RE.findall(html):
                        if href in seen or not href.casefold().startswith(
                            f"/{owner}/{repo}/releases/download/".casefold()
                        ):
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
                version=tag,
                tag=tag,
                source="release_web",
                assets=assets,
            )
        except _PACK_ERRORS as e:
            logger.debug(f"GitHub Web 查询 {owner}/{repo} 失败: {type(e).__name__}")
            return None

    async def _fetch_actions_artifacts(
        self, owner: str, repo: str
    ) -> PackReleaseInfo | None:
        """针对未发布 Release、仅通过 GitHub Actions 构建动态库的仓库（如 meme-generator-contrib-rs）。"""
        session = await self._get_session()
        default_branch = ""
        try:
            async with session.get(
                f"https://api.github.com/repos/{owner}/{repo}",
                headers=self._github_api_headers(),
                allow_redirects=False,
            ) as repo_resp:
                if repo_resp.status == 200:
                    repo_data = await repo_resp.json()
                    default_branch = str(repo_data.get("default_branch") or "")
        except _PACK_ERRORS:
            logger.debug("无法查询仓库默认分支")
        if not default_branch:
            return None

        assets: list[ReleaseAsset] = []
        version = f"branch:{default_branch}"
        try:
            async with session.get(
                f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts?per_page=30",
                headers=self._github_api_headers(),
                allow_redirects=False,
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    seen_names = set()
                    for art in data.get("artifacts") or []:
                        if art.get("expired"):
                            continue
                        run = art.get("workflow_run") or {}
                        if (
                            run.get("head_branch") != default_branch
                            or not run.get("repository_id")
                            or run.get("head_repository_id") != run["repository_id"]
                        ):
                            continue
                        name = str(art.get("name") or "")
                        if not str(art.get("id")).isdecimal():
                            continue
                        dl_url = f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts/{art['id']}/zip"
                        if not name or not dl_url or name in seen_names:
                            continue
                        seen_names.add(name)
                        run_sha = str(
                            (art.get("workflow_run") or {}).get("head_sha") or ""
                        )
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
        except _PACK_ERRORS as e:
            logger.debug(
                f"查询 {owner}/{repo} Actions artifacts 失败: {type(e).__name__}"
            )

        return PackReleaseInfo(
            version=version,
            tag="",
            source="actions" if assets else "source_only",
            assets=assets,
            default_branch=default_branch,
        )

    async def fetch_latest_info(self, owner: str, repo: str) -> PackReleaseInfo:
        """获取仓库最新版本与可用产物（优先 Release API → Web 降级 → Actions Artifacts）。"""
        if parse_github_repo(f"{owner}/{repo}") != (owner, repo):
            raise ValueError("无效仓库")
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
            version="branch:HEAD",
            tag="",
            source="source_only",
            assets=[],
        )

    # ------------------------------------------------------------------ 下载与落盘

    async def _download_bytes(self, url: str, *, use_api_auth: bool = False) -> bytes:
        """Only send credentials to the initial GitHub artifact API request."""
        if use_api_auth and not re.fullmatch(
            r"https://api\.github\.com/repos/[\w-]+/[\w.-]+/actions/artifacts/[0-9]+/zip",
            url,
        ):
            raise ValueError("非 GitHub Actions 地址，拒绝发送凭据")
        if not use_api_auth and not url.startswith(
            ("https://github.com/", "https://nightly.link/")
        ):
            raise ValueError("非 GitHub 下载地址")
        final_url = self._apply_proxy(url)
        session = await self._get_session()
        for step in range(6):
            parsed = urlparse(final_url)
            if (
                parsed.scheme != "https"
                or parsed.username is not None
                or not parsed.hostname
            ):
                raise ValueError("无效的 HTTPS 下载地址")
            if (
                step
                and parsed.hostname
                not in (
                    "github.com",
                    "nightly.link",
                    "codeload.github.com",
                    "api.github.com",
                    urlparse(self.github_proxy).hostname,
                )
                and not parsed.hostname.endswith(
                    (".githubusercontent.com", ".blob.core.windows.net")
                )
            ):
                raise ValueError("下载重定向目标不受信任")
            headers = (
                self._github_api_headers()
                if use_api_auth and step == 0
                else {"User-Agent": "Mozilla/5.0"}
            )
            async with session.get(
                final_url,
                headers=headers,
                allow_redirects=False,
                timeout=self._download_timeout,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    final_url = urljoin(final_url, resp.headers["Location"])
                    continue
                if resp.status != 200:
                    raise RuntimeError(f"下载失败 HTTP {resp.status}")
                if (resp.content_length or 0) > MAX_DOWNLOAD:
                    raise ValueError("下载文件过大")
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    if len(data) + len(chunk) > MAX_DOWNLOAD:
                        raise ValueError("下载文件过大")
                    data.extend(chunk)
                return bytes(data)
        raise RuntimeError("下载重定向过多")

    def _choose_library(self, asset: ReleaseAsset, data: bytes) -> tuple[str, bytes]:
        """多架构归档先按目录和二进制筛选；仍有多个匹配时不猜测。"""
        found = None
        for parts, payload in library_candidates(data, asset.name, self.host.lib_ext):
            platforms = _platforms(_tokenize_name("/".join(parts)))
            if platforms and self.host.os_name not in platforms:
                continue
            if not self._matches_host(parts[-1], payload):
                continue
            if found is not None:
                raise ValueError("压缩包内存在多个匹配的动态库")
            found = parts[-1], payload
        if found is None:
            raise ValueError("归档中没有匹配系统、架构和 rustc 的动态库")
        return found

    async def _download_library_asset(
        self, owner: str, repo: str, asset: ReleaseAsset
    ) -> tuple[str, bytes]:
        if asset.is_actions_artifact:
            if self.github_token:
                raw_bytes = await self._download_bytes(
                    asset.download_url, use_api_auth=True
                )
            else:
                # 无 Token 时尝试通过 nightly.link 拉取公开仓库的 Actions 构建产物
                artifact_id = asset.download_url.split("/")[-2]
                raw_bytes = await self._download_bytes(
                    f"https://nightly.link/{owner}/{repo}/actions/artifacts/{artifact_id}.zip"
                )
        else:
            raw_bytes = await self._download_bytes(
                asset.download_url, use_api_auth=False
            )

        if (
            asset.name.lower().endswith(self.host.lib_ext)
            and not asset.is_actions_artifact
        ):
            return asset.name, raw_bytes

        return await asyncio.to_thread(self._choose_library, asset, raw_bytes)

    def _publish(self, key, prev, record, payload):
        """Keep the installed filename stable across releases; undo publication on state failure."""
        state = self.load_state()
        if state.get(key, {}) != prev:
            raise ValueError("托管状态已改变，请重试")
        path = self._library_path(record["library_file"])
        self._check_owner(state, key, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_name(path.name + ".pending")
        backup = path.with_name(f".{uuid4().hex}.bak")
        applying = bool(prev.get("pending_sha256")) and pending.exists()
        if pending.exists() and not applying:
            raise ValueError("请先重启以完成已暂存更新")
        if path.exists():
            os.link(path, backup)
        try:
            try:
                atomic_write(path, payload)
            except PermissionError:
                if applying or not backup.exists():
                    raise
                atomic_write(pending, payload)
                record["pending_sha256"] = record.pop("sha256")
                record["sha256"] = prev.get("sha256", "")
            state[key] = record
            try:
                self.save_state(state)
            except Exception:
                if "pending_sha256" in record:
                    pending.unlink()
                elif backup.exists():
                    os.replace(backup, path)
                else:
                    path.unlink()
                raise
        finally:
            backup.unlink(missing_ok=True)
        if applying:
            pending.unlink(missing_ok=True)
        return "pending_sha256" in record

    async def _sync_resources(
        self, owner: str, repo: str, info: PackReleaseInfo
    ) -> int:
        res_asset = select_resource_asset(info.assets)
        candidate_urls: list[tuple[str, str]] = []
        if res_asset is not None and not res_asset.is_actions_artifact:
            candidate_urls.append((res_asset.name, res_asset.download_url))
        if info.tag:
            candidate_urls.append(
                (
                    f"{repo}-{info.tag}.zip",
                    f"https://github.com/{owner}/{repo}/archive/refs/tags/{quote(info.tag, safe='')}.zip",
                )
            )
        # 无标签或无法查询默认分支时由 GitHub 解析 HEAD，不猜测分支名。
        ref = (
            f"refs/heads/{quote(info.default_branch, safe='')}"
            if info.default_branch
            else "HEAD"
        )
        candidate_urls.append(
            (f"{repo}.zip", f"https://github.com/{owner}/{repo}/archive/{ref}.zip")
        )

        last_err: Exception | None = None
        for archive_name, url in candidate_urls:
            try:
                archive_bytes = await self._download_bytes(url)
                return await asyncio.to_thread(
                    _extract_resources_from_archive,
                    archive_bytes,
                    archive_name,
                    self.resources_dir,
                )
            except _PACK_ERRORS as e:
                last_err = e
                continue
        if last_err is not None:
            raise RuntimeError("下载或解压资源失败") from last_err
        return 0

    # ------------------------------------------------------------------ 公开操作接口

    async def _sync_one(self, owner, repo, force, check_updates):
        key = f"{owner}/{repo}".casefold()
        try:
            state = await asyncio.to_thread(self.load_state)
            prev = state.get(key, {})
            old = prev.get("library_file")
            current = self._library_path(old) if old else None
            installed = (
                current
                and current.is_file()
                and current.suffix.lower() == self.host.lib_ext
            )
            if current:
                await asyncio.to_thread(self._check_owner, state, key, current)
            if current and prev.get("pending_sha256"):
                pending = current.with_name(old + ".pending")
                if pending.exists():
                    return await self._apply_pending(key, state, current, pending)
            if not _SEMVER_RE.fullmatch(self.host_rustc or ""):
                return PackSyncResult(
                    key, "failed", message="无法确认本体 rustc 精确版本，已拒绝安装"
                )
            if installed and not force and not check_updates:
                return PackSyncResult(
                    key,
                    "up_to_date",
                    prev.get("version", ""),
                    old,
                    message="已安装，已跳过更新检测",
                )
            info = await self.fetch_latest_info(owner, repo)
            ranked = rank_library_assets(info.assets, self.host, self.host_rustc)
            error = f"未找到适配 {self.host.os_name}/{self.host.arch} 的动态库"
            for candidate in ranked:
                if (
                    installed
                    and not force
                    and not prev.get("resources_failed")
                    and prev.get("version") == info.version
                    and prev.get("asset_name") == candidate.name
                    and prev.get("asset_updated_at", "") == candidate.updated_at
                ):
                    return PackSyncResult(
                        key,
                        "up_to_date",
                        info.version,
                        old,
                        message=f"已是最新版本（{info.version}）",
                    )
                try:
                    name, payload = await self._download_library_asset(
                        owner, repo, candidate
                    )
                    saved = old if installed else name
                    digest = await self._verify(saved, payload)
                except TimeoutError:
                    error = "动态库下载或试加载超时，未替换现有库"
                    continue
                except _PACK_ERRORS as exc:
                    error = f"动态库下载、校验或试加载失败（{type(exc).__name__}）"
                    continue
                break
            else:
                # 没有本机产物的纯素材仓库仍允许同步；试加载失败的候选不得改动现用素材。
                count = (
                    await self._sync_resources(owner, repo, info)
                    if not ranked and not prev
                    else 0
                )
                return PackSyncResult(
                    key,
                    "partial" if count else "failed",
                    prev.get("version", ""),
                    old or "",
                    count,
                    error,
                )

            if old and old != saved and current.exists():
                raise ValueError("原动态库平台不符，请先确认托管目录")
            if not installed:
                await asyncio.to_thread(
                    self._check_owner, state, key, self._library_path(saved)
                )
            resources_failed = False
            try:
                count = await self._sync_resources(owner, repo, info)
            except _PACK_ERRORS:
                resources_failed, count = True, 0
            record = {
                "repo_url": f"https://github.com/{key}",
                "version": info.version,
                "source": info.source,
                "asset_name": candidate.name,
                "asset_updated_at": candidate.updated_at,
                "library_file": saved,
                "rustc_version": self.host_rustc,
                "resource_count": count,
                "resources_failed": resources_failed,
                "updated_at": datetime.now(UTC).isoformat(),
                "home": str(self.meme_home.resolve()),
                "sha256": digest,
            }
            pending = await asyncio.to_thread(self._publish, key, prev, record, payload)
            status = (
                "pending_restart" if pending else "updated" if prev else "installed"
            )
            msg = f"已同步 {info.version}（{saved}，{count} 个资源）"
            if pending:
                msg += "，重启后生效"
            if resources_failed:
                status, msg = "partial", msg + "，资源同步失败，下次检测将重试"
            return PackSyncResult(key, status, info.version, saved, count, msg)
        except _PACK_ERRORS as exc:
            logger.error(f"第三方表情库 {key} 同步失败: {type(exc).__name__}")
            return PackSyncResult(
                key,
                "failed",
                message=f"同步失败（{type(exc).__name__}），请检查托管目录、配置和仓库",
            )

    async def sync_repo(self, raw_repo: str) -> PackSyncResult:
        """手动添加或重装，不清理其他仓库。"""
        results = await self._sync([raw_repo], single=True, check_updates=True)
        return results[0]

    async def sync_all(
        self, repo_list: list[str], *, check_updates: bool = True
    ) -> list[PackSyncResult]:
        """同步完整列表；仅在确认配置有效后清理取消托管的仓库。"""
        return await self._sync(repo_list, single=False, check_updates=check_updates)

    async def _sync(self, repo_list, *, single, check_updates):
        async with self._sync_lock:
            self._verified.clear()
            repos = {}
            results = []
            if not isinstance(repo_list, list):
                results.append(
                    PackSyncResult(
                        "无效配置", "failed", message="仓库配置必须为列表，未清理现有库"
                    )
                )
                repo_list = []
            for raw in repo_list:
                try:
                    parts = parse_github_repo(raw)
                    repos.setdefault("/".join(parts).casefold(), parts)
                except ValueError as exc:
                    results.append(
                        PackSyncResult("无效仓库", "failed", message=str(exc))
                    )

            enabled = await asyncio.to_thread(_external_enabled, self.meme_home)
            if enabled is False and not repos:
                return results
            await self.get_host_rustc()
            if enabled is None:
                await self._guard_active()
                return [
                    PackSyncResult(
                        "配置", "failed", message="本体配置无法解析，未自动更改表情库"
                    )
                ]
            if not single and not results:
                try:
                    state = await asyncio.to_thread(self.load_state)
                    for key in state.keys() - repos.keys():
                        ok, msg = await asyncio.to_thread(self.remove_pack, key)
                        if not ok:
                            results.append(PackSyncResult(key, "failed", message=msg))
                except _PACK_ERRORS:
                    logger.warning("无法读取托管状态，已跳过清理", exc_info=True)
            for owner, repo in repos.values():
                results.append(await self._sync_one(owner, repo, single, check_updates))

            # 同步失败不等于本体不安全。只有即将被 Rust 扫描的文件未通过且无法隔离时阻止加载。
            to_enable = (
                {
                    r.library_file
                    for r in results
                    if r.library_file and r.status != "failed"
                }
                if self.managed_home and not enabled
                else set()
            )
            # 运行时单独添加不重复试加载其他已启用库；新文件在发布前已经验证。
            if (enabled and not single) or to_enable:
                isolated = await self._guard_active()
                to_enable.difference_update(isolated)
                for result in results:
                    if result.library_file in isolated:
                        result.status = "failed"
                        result.message = (
                            "已安装的动态库未通过检查，已隔离，请更新表情库"
                        )
            if to_enable:
                await asyncio.to_thread(ensure_config_toml, self.meme_home)
            return results

    def remove_pack(self, raw_repo: str) -> tuple[bool, str]:
        """Move files aside first so failed removals leave a retryable state."""
        moved = []
        try:
            key = "/".join(parse_github_repo(raw_repo)).casefold()
            state = self.load_state()
            if key not in state:
                return False, f"未找到已安装的第三方表情库: {key}"
            name = state[key].get("library_file")
            if name:
                path = self._library_path(name)
                self._check_owner(state, key, path)
                for item in (path, path.with_name(name + ".pending")):
                    if item.exists():
                        backup = item.with_name(f".{uuid4().hex}.removed")
                        os.replace(item, backup)
                        moved.append((item, backup))
            del state[key]
            self.save_state(state)
        except _PACK_ERRORS as exc:
            for item, backup in reversed(moved):
                os.replace(backup, item)
            return (
                False,
                f"移除失败（{type(exc).__name__}），请检查状态记录及文件是否被占用",
            )
        for _, backup in moved:
            try:
                backup.unlink()
            except OSError:
                logger.warning(f"请手动清理已停用的备份 {backup.name}")
        return True, f"已移除 {key}"
