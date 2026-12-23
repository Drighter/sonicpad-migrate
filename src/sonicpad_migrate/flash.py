"""Semi-automated SonicPad-Debian flashing helper.

Automates everything safely possible around Allwinner R818 FEL flashing:
1. Fetches the latest SonicPad-Debian release (Bookworm or Bullseye) from GitHub,
   verifies SHA-256 checksums when provided, extracts the ``.img`` file, and
   validates the Allwinner ``IMAGEWTY`` firmware header.
2. Locates or downloads PhoenixSuit + Allwinner USB drivers (Windows).
3. Optionally sends ``reboot efex`` over SSH to enter FEL mode, or guides the
   hardware FEL pinhole button + bottom ``CAM`` USB-A-to-USB-A cable sequence.
4. Live-detects the Allwinner FEL USB device (``VID_1F3A&PID_EFE8``) and checks
   whether the Windows USB driver is installed or needs binding.
5. Launches PhoenixSuit with the verified ``.img`` path ready (copied to clipboard
   on Windows) and optionally waits for SonicPad-Debian to boot back onto the
   network so Phase 2 restoration can start automatically.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .transport import MoonrakerClient, SSHClient, SSHConfig, TransportError

ALLWINNER_FEL_VID = "1F3A"
ALLWINNER_FEL_PID = "EFE8"
ALLWINNER_IMAGE_MAGIC = b"IMAGEWTY"

RELEASE_CHANNELS: dict[str, dict[str, str]] = {
    "bookworm": {
        "repo": "Teichoui/SonicPad-Debian",
        "label": "Debian Bookworm (Teichoui/SonicPad-Debian — Recommended)",
    },
    "bullseye": {
        "repo": "Jpe230/SonicPad-Debian",
        "label": "Debian Bullseye (Jpe230/SonicPad-Debian — Original)",
    },
}

CREALITY_FIRMWARE_REPO = "CrealityOfficial/Creality_Sonic_Pad_Firmware"


class FlashError(RuntimeError):
    """Raised when image preparation, verification, or FEL helper fails."""


@dataclass
class ReleaseAsset:
    """Metadata for a single GitHub release asset."""

    name: str
    download_url: str
    size: int = 0


@dataclass
class ReleaseInfo:
    """Metadata describing a fetched GitHub release."""

    repo: str
    tag_name: str
    name: str
    html_url: str
    assets: list[ReleaseAsset] = field(default_factory=list)


@dataclass
class FELDeviceStatus:
    """Result of probing the host OS USB bus for an Allwinner FEL device."""

    state: str  # "not_found", "driver_missing", "ready", "unsupported_os"
    device_name: str = ""
    instance_id: str = ""
    driver_status: str = ""
    details: str = ""


@dataclass
class FlashOptions:
    """Options controlling the guided flash helper."""

    channel: str = "bookworm"  # "bookworm", "bullseye"
    repo_override: str | None = None
    local_image: Path | None = None
    work_dir: Path = field(default_factory=lambda: Path("sonicpad-flash"))
    phoenixsuit_dir: Path | None = None
    download_phoenixsuit: bool = True
    prepare_only: bool = False
    stock_host: str | None = None
    stock_user: str = "root"
    stock_port: int = 22
    stock_identity: str | None = None
    ssh_extra_options: list[str] = field(default_factory=list)
    wait_for_fel: bool = True
    fel_timeout_seconds: int = 180
    launch_tool: bool = True
    use_system_proxy: bool = True


@dataclass
class FlashPrepResult:
    """Artifacts prepared and verified prior to running PhoenixSuit."""

    image_path: Path
    image_size: int
    image_valid_header: bool
    release_tag: str = ""
    sha256_verified: bool = False
    phoenixsuit_exe: Path | None = None
    drivers_dir: Path | None = None
    fel_status: FELDeviceStatus | None = None


def _http_opener(use_system_proxy: bool = True) -> urllib.request.OpenerDirector:
    if use_system_proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _github_get_json(url: str, *, use_system_proxy: bool = True, timeout: float = 20.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "sonicpad-migrate/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    opener = _http_opener(use_system_proxy)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        finally:
            try:
                exc.close()
            except Exception:
                pass
        raise FlashError(f"GitHub API HTTP {exc.code} for {url}: {body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FlashError(f"Network request failed for {url}: {exc}") from exc


def fetch_latest_release(
    repo: str,
    *,
    use_system_proxy: bool = True,
) -> ReleaseInfo:
    """Query GitHub Releases API for the latest SonicPad-Debian release."""
    latest_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        data = _github_get_json(latest_url, use_system_proxy=use_system_proxy)
    except FlashError:
        # Fallback if all releases are marked pre-release
        list_data = _github_get_json(
            f"https://api.github.com/repos/{repo}/releases",
            use_system_proxy=use_system_proxy,
        )
        if not isinstance(list_data, list) or not list_data:
            raise FlashError(f"No releases found in GitHub repository '{repo}'.")
        data = list_data[0]

    assets = [
        ReleaseAsset(
            name=str(a.get("name", "")),
            download_url=str(a.get("browser_download_url", "")),
            size=int(a.get("size", 0) or 0),
        )
        for a in data.get("assets", [])
        if a.get("browser_download_url")
    ]
    return ReleaseInfo(
        repo=repo,
        tag_name=str(data.get("tag_name", "unknown")),
        name=str(data.get("name", data.get("tag_name", ""))),
        html_url=str(data.get("html_url", f"https://github.com/{repo}/releases")),
        assets=assets,
    )


def download_file_with_progress(
    url: str,
    dest_path: Path,
    *,
    expected_size: int = 0,
    use_system_proxy: bool = True,
    log: Callable[[str], None] = print,
) -> Path:
    """Stream-download a remote file with progress updates and atomic temp rename."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.is_file() and expected_size > 0 and dest_path.stat().st_size == expected_size:
        log(f"Using cached file: {dest_path.name} ({expected_size / (1024 * 1024):.1f} MB)")
        return dest_path

    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "sonicpad-migrate/1.0"})
    opener = _http_opener(use_system_proxy)

    try:
        with opener.open(req, timeout=60.0) as resp:
            total = int(resp.headers.get("Content-Length") or expected_size or 0)
            downloaded = 0
            last_report = 0.0
            with tmp_path.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_report >= 1.5 or (total and downloaded >= total):
                        mb = downloaded / (1024 * 1024)
                        if total > 0:
                            pct = min(100.0, (downloaded / total) * 100.0)
                            tot_mb = total / (1024 * 1024)
                            log(f"  Downloading {dest_path.name}: {mb:.1f} / {tot_mb:.1f} MB ({pct:.0f}%)")
                        else:
                            log(f"  Downloading {dest_path.name}: {mb:.1f} MB")
                        last_report = now
        tmp_path.replace(dest_path)
    except Exception as exc:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise FlashError(f"Failed downloading {url}: {exc}") from exc

    return dest_path


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256_text(text: str) -> dict[str, str]:
    """Parse ``<hex>  <filename>`` lines (or a bare 64-hex digest) into a mapping."""
    mapping: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})(?:\s+\*?(.+))?$", stripped)
        if m:
            digest = m.group(1).lower()
            fname = (m.group(2) or "*").strip()
            mapping[Path(fname).name if fname != "*" else "*"] = digest
    return mapping


def validate_allwinner_image(img_path: Path, *, min_size_bytes: int = 1024 * 1024) -> tuple[bool, str]:
    """Validate that an ``.img`` file exists, is non-trivial, and starts with ``IMAGEWTY``."""
    if not img_path.is_file():
        return False, f"Image file not found: {img_path}"
    size = img_path.stat().st_size
    with img_path.open("rb") as fh:
        magic = fh.read(len(ALLWINNER_IMAGE_MAGIC))
    if magic != ALLWINNER_IMAGE_MAGIC:
        return (
            False,
            f"Unexpected image header {magic!r} (expected {ALLWINNER_IMAGE_MAGIC!r} Allwinner PhoenixSuit image).",
        )
    if size < min_size_bytes:
        return False, f"Image size ({size} bytes) is unexpectedly small and may be truncated."
    return True, f"Valid Allwinner IMAGEWTY firmware image ({size / (1024 * 1024):.1f} MB)."


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[Path]:
    """Safely extract a standard ZIP archive into ``dest_dir`` and return extracted files."""
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    extracted_paths: list[Path] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            target = (dest_resolved / info.filename).resolve()
            if not str(target).startswith(str(dest_resolved)):
                raise FlashError(f"Refusing unsafe zip member path: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
                extracted_paths.append(target)
    return extracted_paths


def _extract_archive_to_img(archive_path: Path, extract_dir: Path, *, is_multipart: bool = False) -> Path:
    """Extract a unified or multi-part archive and return the resulting ``.img`` path."""
    extract_dir.mkdir(parents=True, exist_ok=True)
    if is_multipart:
        seven_zip = (
            shutil.which("7z")
            or shutil.which("7za")
            or (r"C:\Program Files\7-Zip\7z.exe" if Path(r"C:\Program Files\7-Zip\7z.exe").is_file() else None)
        )
        if not seven_zip:
            raise FlashError(
                f"Multi-part archive '{archive_path.name}' requires 7-Zip (`7z`). "
                "Install 7-Zip, extract it manually, and pass --image <path-to-.img> "
                "(or use the default `--channel bookworm` release which ships a single unified .zip)."
            )
        proc = subprocess.run(
            [seven_zip, "x", "-y", f"-o{extract_dir}", str(archive_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0:
            raise FlashError(
                f"7-Zip extraction failed for {archive_path.name}: "
                f"{proc.stderr.decode('utf-8', errors='replace').strip()}"
            )
    else:
        _safe_extract_zip(archive_path, extract_dir)

    imgs = sorted(extract_dir.rglob("*.img"), key=lambda p: p.stat().st_size, reverse=True)
    if not imgs:
        raise FlashError(f"No .img file found after extracting {archive_path.name} into {extract_dir}.")
    return imgs[0]


def prepare_debian_image(
    options: FlashOptions,
    *,
    log: Callable[[str], None] = print,
) -> tuple[Path, str, bool]:
    """Ensure a verified SonicPad-Debian ``.img`` is ready locally.

    Returns ``(image_path, release_tag, sha256_verified)``.
    """
    work_dir = options.work_dir.resolve()
    downloads_dir = work_dir / "downloads"
    extracted_dir = work_dir / "image"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    # 1. Local image or local zip supplied by user
    if options.local_image is not None:
        local = options.local_image.resolve()
        if not local.is_file():
            raise FlashError(f"Specified --image does not exist: {local}")
        if local.suffix.lower() == ".zip":
            log(f"Extracting local archive {local.name}...")
            img = _extract_archive_to_img(local, extracted_dir)
            return img, "local", False
        return local, "local", False

    # 2. Fetch from GitHub Releases
    repo = options.repo_override or RELEASE_CHANNELS.get(options.channel, RELEASE_CHANNELS["bookworm"])["repo"]
    log(f"Fetching latest release metadata from github.com/{repo}...")
    rel = fetch_latest_release(repo, use_system_proxy=options.use_system_proxy)
    log(f"Found release: {rel.tag_name} ({rel.html_url})")

    img_assets = [a for a in rel.assets if a.name.lower().endswith(".img")]
    zip_assets = [a for a in rel.assets if a.name.lower().endswith(".zip")]
    split_parts = [a for a in rel.assets if re.search(r"\.z\d+$", a.name.lower())]
    sha_assets = [a for a in rel.assets if "sha256" in a.name.lower()]

    if not img_assets and not zip_assets:
        raise FlashError(
            f"Release {rel.tag_name} in '{repo}' has no .img or .zip assets. "
            f"Visit {rel.html_url} to download manually and pass --image <file>."
        )

    # Download optional SHA-256 file first
    expected_hashes: dict[str, str] = {}
    if sha_assets:
        sha_path = download_file_with_progress(
            sha_assets[0].download_url,
            downloads_dir / sha_assets[0].name,
            expected_size=sha_assets[0].size,
            use_system_proxy=options.use_system_proxy,
            log=log,
        )
        expected_hashes = parse_sha256_text(sha_path.read_text(encoding="utf-8", errors="replace"))

    sha_verified = False

    if img_assets:
        asset = img_assets[0]
        target = download_file_with_progress(
            asset.download_url,
            downloads_dir / asset.name,
            expected_size=asset.size,
            use_system_proxy=options.use_system_proxy,
            log=log,
        )
        exp = expected_hashes.get(asset.name) or expected_hashes.get("*")
        if exp:
            log("Verifying SHA-256 checksum...")
            actual = _sha256_file(target)
            if actual != exp:
                raise FlashError(f"SHA-256 mismatch for {asset.name}: expected {exp}, got {actual}")
            sha_verified = True
        return target, rel.tag_name, sha_verified

    # Download primary zip (and any .z01/.z02 multi-part segments)
    primary_zip = sorted(zip_assets, key=lambda a: a.size, reverse=True)[0]
    zip_path = download_file_with_progress(
        primary_zip.download_url,
        downloads_dir / primary_zip.name,
        expected_size=primary_zip.size,
        use_system_proxy=options.use_system_proxy,
        log=log,
    )
    for part in sorted(split_parts, key=lambda a: a.name):
        download_file_with_progress(
            part.download_url,
            downloads_dir / part.name,
            expected_size=part.size,
            use_system_proxy=options.use_system_proxy,
            log=log,
        )

    exp = expected_hashes.get(primary_zip.name) or expected_hashes.get("*")
    if exp:
        log("Verifying SHA-256 checksum...")
        actual = _sha256_file(zip_path)
        if actual != exp:
            raise FlashError(f"SHA-256 mismatch for {primary_zip.name}: expected {exp}, got {actual}")
        sha_verified = True
        log("SHA-256 checksum verified.")

    # Reuse already-extracted .img if present and valid
    existing_imgs = sorted(extracted_dir.rglob("*.img"), key=lambda p: p.stat().st_size, reverse=True) if extracted_dir.is_dir() else []
    if existing_imgs:
        ok, _ = validate_allwinner_image(existing_imgs[0])
        if ok:
            log(f"Using previously extracted image: {existing_imgs[0]}")
            return existing_imgs[0], rel.tag_name, sha_verified

    log(f"Extracting {zip_path.name}...")
    img_path = _extract_archive_to_img(zip_path, extracted_dir, is_multipart=bool(split_parts))
    return img_path, rel.tag_name, sha_verified


def _find_phoenixsuit_in_dir(search_dir: Path) -> tuple[Path | None, Path | None]:
    if not search_dir.is_dir():
        return None, None
    exes = sorted(search_dir.rglob("PhoenixSuit.exe"))
    if not exes:
        return None, None
    exe = exes[0]
    drivers_dir: Path | None = None
    for cand in (
        exe.parent / "Drivers" / "AW_Driver",
        exe.parent / "Drivers",
        exe.parent.parent / "Drivers" / "AW_Driver",
        exe.parent.parent / "Drivers",
        search_dir / "Drivers" / "AW_Driver",
        search_dir / "Drivers",
    ):
        if cand.is_dir():
            drivers_dir = cand
            break
    if drivers_dir is None:
        infs = list(exe.parent.rglob("*.inf"))
        if infs:
            drivers_dir = infs[0].parent
    return exe, drivers_dir


def prepare_phoenixsuit(
    options: FlashOptions,
    *,
    log: Callable[[str], None] = print,
) -> tuple[Path | None, Path | None]:
    """Locate or download PhoenixSuit and its Allwinner USB drivers on Windows."""
    if options.phoenixsuit_dir:
        exe, drv = _find_phoenixsuit_in_dir(options.phoenixsuit_dir.resolve())
        if exe:
            return exe, drv
        raise FlashError(f"PhoenixSuit.exe not found inside {options.phoenixsuit_dir}")

    # Check work_dir, current directory PhoenixSuit* folders, and common Windows install locations
    ps_dir = options.work_dir.resolve() / "phoenixsuit"
    candidates = [
        ps_dir,
        *sorted(Path.cwd().glob("PhoenixSuit*")),
        Path.home() / "Downloads" / "PhoenixSuit",
        Path(r"C:\PhoenixSuit"),
    ]
    for cand in candidates:
        exe, drv = _find_phoenixsuit_in_dir(cand)
        if exe:
            log(f"Found PhoenixSuit at: {exe}")
            return exe, drv

    if platform.system() != "Windows" or not options.download_phoenixsuit:
        return None, None

    log(f"Searching github.com/{CREALITY_FIRMWARE_REPO} for PhoenixSuit...")
    try:
        download_url: str | None = None
        asset_name = "PhoenixSuit.zip"
        asset_size = 0

        # Check repo root & recursive tree for PhoenixSuit zip
        contents = _github_get_json(
            f"https://api.github.com/repos/{CREALITY_FIRMWARE_REPO}/contents",
            use_system_proxy=options.use_system_proxy,
        )
        if isinstance(contents, list):
            for item in contents:
                name = str(item.get("name", ""))
                if "phoenixsuit" in name.lower() and name.lower().endswith(".zip") and item.get("download_url"):
                    download_url = str(item["download_url"])
                    asset_name = name
                    asset_size = int(item.get("size", 0) or 0)
                    break

        if not download_url:
            # Search nested subdirectories via GitHub recursive tree API
            for branch in ("main", "master"):
                try:
                    tree_data = _github_get_json(
                        f"https://api.github.com/repos/{CREALITY_FIRMWARE_REPO}/git/trees/{branch}?recursive=1",
                        use_system_proxy=options.use_system_proxy,
                    )
                except FlashError:
                    continue
                for entry in tree_data.get("tree", []):
                    epath = str(entry.get("path", ""))
                    if "phoenixsuit" in epath.lower() and epath.lower().endswith(".zip"):
                        encoded_path = "/".join(urllib.parse.quote(seg, safe="") for seg in epath.split("/"))
                        download_url = f"https://raw.githubusercontent.com/{CREALITY_FIRMWARE_REPO}/{branch}/{encoded_path}"
                        asset_name = Path(epath).name
                        asset_size = int(entry.get("size", 0) or 0)
                        break
                if download_url:
                    break

        if not download_url:
            rel = fetch_latest_release(CREALITY_FIRMWARE_REPO, use_system_proxy=options.use_system_proxy)
            for asset in rel.assets:
                if "phoenixsuit" in asset.name.lower() and asset.name.lower().endswith(".zip"):
                    download_url = asset.download_url
                    asset_name = asset.name
                    asset_size = asset.size
                    break

        if not download_url:
            log(
                f"Note: Could not locate a direct PhoenixSuit zip in {CREALITY_FIRMWARE_REPO}. "
                "Download PhoenixSuit manually and pass --phoenixsuit-dir <folder>."
            )
            return None, None

        zip_dest = options.work_dir.resolve() / "downloads" / asset_name
        download_file_with_progress(
            download_url,
            zip_dest,
            expected_size=asset_size,
            use_system_proxy=options.use_system_proxy,
            log=log,
        )
        log(f"Extracting {asset_name}...")
        _safe_extract_zip(zip_dest, ps_dir)
        exe, drv = _find_phoenixsuit_in_dir(ps_dir)
        if exe:
            log(f"PhoenixSuit ready: {exe}")
        return exe, drv
    except FlashError as exc:
        log(
            f"Warning: Automatic PhoenixSuit download skipped ({exc}). "
            "You can download PhoenixSuit manually from CrealityOfficial/Creality_Sonic_Pad_Firmware "
            "and pass --phoenixsuit-dir <folder>."
        )
        return None, None


def parse_windows_pnp_fel_json(raw_json: str) -> FELDeviceStatus:
    """Parse PowerShell ``Get-CimInstance Win32_PnPEntity`` JSON output for Allwinner FEL."""
    text = raw_json.strip()
    if not text:
        return FELDeviceStatus(state="not_found", details="No Allwinner FEL USB device detected.")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return FELDeviceStatus(state="not_found", details="Could not parse PnP output.")

    entries = [parsed] if isinstance(parsed, dict) else list(parsed)
    for item in entries:
        if not isinstance(item, dict):
            continue
        dev_id = str(item.get("PNPDeviceID") or item.get("InstanceId") or "")
        if f"VID_{ALLWINNER_FEL_VID}" not in dev_id.upper():
            continue
        name = str(item.get("Name") or item.get("FriendlyName") or "Allwinner USB Device")
        err_code = int(item.get("ConfigManagerErrorCode") or 0)
        status = str(item.get("Status") or "")
        is_exact_fel = f"PID_{ALLWINNER_FEL_PID}" in dev_id.upper()
        if err_code != 0 or status.lower() == "error" or "unknown" in name.lower():
            return FELDeviceStatus(
                state="driver_missing",
                device_name=name,
                instance_id=dev_id,
                driver_status=f"{status} (code {err_code})",
                details=(
                    "Sonic Pad detected in FEL mode, but Windows Allwinner USB driver is missing/unbound."
                ),
            )
        return FELDeviceStatus(
            state="ready",
            device_name=name,
            instance_id=dev_id,
            driver_status=status or "OK",
            details=(
                "Sonic Pad detected in Allwinner FEL mode and ready for PhoenixSuit."
                if is_exact_fel
                else "Allwinner USB device detected and ready."
            ),
        )
    return FELDeviceStatus(state="not_found", details="No Allwinner FEL USB device detected.")


def detect_fel_usb_device() -> FELDeviceStatus:
    """Detect whether an Allwinner FEL device (``1f3a:efe8``) is connected over USB."""
    sys_name = platform.system()
    if sys_name == "Windows":
        ps_cmd = (
            "Get-CimInstance Win32_PnPEntity | "
            f"Where-Object {{ $_.PNPDeviceID -like '*VID_{ALLWINNER_FEL_VID}*' }} | "
            "Select-Object Name, PNPDeviceID, Status, ConfigManagerErrorCode | "
            "ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
            return parse_windows_pnp_fel_json(proc.stdout.decode("utf-8", errors="replace"))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return FELDeviceStatus(state="not_found", details=f"USB probe error: {exc}")

    if sys_name == "Linux":
        usb_root = Path("/sys/bus/usb/devices")
        if usb_root.is_dir():
            for dev in usb_root.iterdir():
                vid_f = dev / "idVendor"
                pid_f = dev / "idProduct"
                if vid_f.is_file() and pid_f.is_file():
                    vid = vid_f.read_text(encoding="utf-8", errors="replace").strip().upper()
                    pid = pid_f.read_text(encoding="utf-8", errors="replace").strip().upper()
                    if vid == ALLWINNER_FEL_VID and pid == ALLWINNER_FEL_PID:
                        return FELDeviceStatus(
                            state="ready",
                            device_name="Allwinner FEL (sunxi)",
                            instance_id=f"{vid}:{pid} ({dev.name})",
                            driver_status="OK",
                            details="Sonic Pad detected in Allwinner FEL mode on Linux USB bus.",
                        )
        return FELDeviceStatus(state="not_found", details="No Allwinner FEL USB device detected.")

    return FELDeviceStatus(
        state="unsupported_os",
        details=f"Automatic USB FEL polling is not implemented on {sys_name}; verify connection manually.",
    )


def trigger_software_fel_mode(
    host: str,
    *,
    user: str = "root",
    port: int = 22,
    identity_file: str | None = None,
    extra_options: list[str] | None = None,
    ssh_client: SSHClient | None = None,
    log: Callable[[str], None] = print,
) -> bool:
    """Attempt to reboot a running stock Sonic Pad straight into FEL mode via ``reboot efex``."""
    client = ssh_client or SSHClient(
        SSHConfig(
            host=host,
            user=user,
            port=port,
            identity_file=identity_file,
            extra_options=list(extra_options or []),
        )
    )
    log(f"Attempting software FEL reboot (`reboot efex`) on {user}@{host}...")
    try:
        # Run asynchronously in background so SSH exits cleanly even if reboot cuts the socket
        res = client.run_command(
            "(reboot efex >/dev/null 2>&1 || /sbin/reboot efex >/dev/null 2>&1) & sleep 1",
            timeout=15,
            check=False,
        )
        return res.returncode in (0, 255)
    except TransportError as exc:
        log(f"Software FEL trigger failed ({exc}); use the hardware FEL pinhole button instead.")
        return False


def wait_for_fel_device(
    *,
    timeout_seconds: int = 180,
    poll_interval: float = 2.0,
    drivers_dir: Path | None = None,
    detector: Callable[[], FELDeviceStatus] = detect_fel_usb_device,
    log: Callable[[str], None] = print,
) -> FELDeviceStatus:
    """Poll until the Sonic Pad appears in USB FEL mode (or timeout expires)."""
    deadline = time.monotonic() + max(timeout_seconds, 1)
    reported_missing_driver = False
    while True:
        status = detector()
        if status.state in ("ready", "unsupported_os"):
            return status
        if status.state == "driver_missing" and not reported_missing_driver:
            log(
                f"Detected FEL device ({status.device_name}, {status.driver_status}), "
                "waiting for Windows Allwinner USB driver..."
            )
            if drivers_dir:
                log(
                    "  -> Option 1 (Admin PowerShell): "
                    f'pnputil /add-driver "{drivers_dir}\\usbdrv.inf" /install'
                )
                log(
                    "  -> Option 2 (Device Manager): Other Devices -> right-click the device -> "
                    f"Update Driver -> Browse to: {drivers_dir}"
                )
            else:
                log(
                    "  -> Open Device Manager -> Other Devices -> right-click the device -> "
                    "Update Driver -> Browse to the PhoenixSuit 'Drivers\\AW_Driver' folder."
                )
            reported_missing_driver = True
        if time.monotonic() >= deadline:
            return status
        time.sleep(poll_interval)


def _copy_to_clipboard(text: str) -> bool:
    """Best-effort copy of the image path to the OS clipboard for easy pasting into PhoenixSuit."""
    if platform.system() == "Windows":
        try:
            subprocess.run(["clip"], input=text.encode("utf-8"), check=True, timeout=5)
            return True
        except Exception:
            return False
    return False


def launch_phoenixsuit(exe_path: Path, *, log: Callable[[str], None] = print) -> bool:
    """Launch ``PhoenixSuit.exe`` detached so the user can perform the eMMC write."""
    if not exe_path.is_file():
        return False
    try:
        subprocess.Popen([str(exe_path)], cwd=str(exe_path.parent))
        log(f"Launched {exe_path.name}.")
        return True
    except OSError as exc:
        log(f"Could not launch {exe_path}: {exc}")
        return False


def wait_for_debian_online(
    host: str,
    *,
    ssh_port: int = 22,
    moonraker_port: int = 7125,
    timeout_seconds: int = 180,
    poll_interval: float = 3.0,
    log: Callable[[str], None] = print,
) -> bool:
    """Wait for a freshly flashed SonicPad-Debian host to answer on SSH or Moonraker."""
    log(f"Waiting for SonicPad-Debian at {host} (SSH:{ssh_port} / Moonraker:{moonraker_port})...")
    deadline = time.monotonic() + max(timeout_seconds, 1)
    while True:
        # Check TCP SSH port
        try:
            with socket.create_connection((host, ssh_port), timeout=2.0):
                log(f"SonicPad-Debian SSH is online at {host}:{ssh_port}!")
                return True
        except OSError:
            pass

        # Check Moonraker HTTP
        if MoonrakerClient(host, moonraker_port, timeout=2.0).is_reachable():
            log(f"SonicPad-Debian Moonraker is online at {host}:{moonraker_port}!")
            return True

        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def run_guided_flash(
    options: FlashOptions,
    *,
    input_fn: Callable[[str], str] = input,
    log: Callable[[str], None] = print,
) -> FlashPrepResult:
    """Run the full guided SonicPad-Debian preparation, FEL detection, and PhoenixSuit launch."""
    img_path, release_tag, sha_verified = prepare_debian_image(options, log=log)
    valid_hdr, hdr_msg = validate_allwinner_image(img_path)
    if not valid_hdr:
        raise FlashError(hdr_msg)
    log(f"Image verified: {hdr_msg}")

    ps_exe, drivers_dir = prepare_phoenixsuit(options, log=log)
    result = FlashPrepResult(
        image_path=img_path,
        image_size=img_path.stat().st_size,
        image_valid_header=valid_hdr,
        release_tag=release_tag,
        sha256_verified=sha_verified,
        phoenixsuit_exe=ps_exe,
        drivers_dir=drivers_dir,
    )

    if options.prepare_only:
        return result

    copied = _copy_to_clipboard(str(img_path))
    log("\n=== Ready to Flash SonicPad-Debian ===")
    log(f"  Image file   : {img_path}" + ("  (copied to clipboard)" if copied else ""))
    if ps_exe:
        log(f"  PhoenixSuit  : {ps_exe}")
    if drivers_dir:
        log(f"  USB Drivers  : {drivers_dir}")

    if options.launch_tool and ps_exe:
        launch_phoenixsuit(ps_exe, log=log)
        log("In PhoenixSuit -> Firmware -> Image, paste/select the .img path above.")

    # Optional software FEL reboot if stock IP was provided
    if options.stock_host:
        ans = input_fn(
            f"\nPlug the USB-A-to-USB-A cable into the bottom 'CAM' port now.\n"
            f"Attempt automatic software FEL reboot (`reboot efex`) on {options.stock_host}? [y/N]: "
        ).strip().lower()
        if ans == "y":
            trigger_software_fel_mode(
                options.stock_host,
                user=options.stock_user,
                port=options.stock_port,
                identity_file=options.stock_identity,
                extra_options=options.ssh_extra_options,
                log=log,
            )

    log("\nHardware FEL mode instructions (if not already in FEL mode):")
    log("  1. Power OFF the Sonic Pad.")
    log("  2. Connect a USB-A Male to USB-A Male cable from your PC to the bottom 'CAM' USB port.")
    log("  3. Hold the recessed FEL pinhole button with a paperclip and power ON the Sonic Pad.")
    log("     (The screen stays black while the side LED lights up.)")

    if options.wait_for_fel:
        log(f"\nWaiting for Allwinner FEL USB device (VID_{ALLWINNER_FEL_VID}&PID_{ALLWINNER_FEL_PID})...")
        fel = wait_for_fel_device(
            timeout_seconds=options.fel_timeout_seconds,
            drivers_dir=drivers_dir,
            log=log,
        )
        result.fel_status = fel
        if fel.state == "ready":
            log(f"SUCCESS: {fel.details} ({fel.device_name})")
            log("PhoenixSuit should now prompt to upgrade/burn the firmware. Choose Mandatory/Clean Format.")
        elif fel.state == "driver_missing":
            log(f"\n[!] {fel.details}")
            if drivers_dir:
                log(
                    "    Open Device Manager -> Other Devices -> Unknown Device -> Update Driver -> "
                    f"Browse to: {drivers_dir}"
                )
        elif fel.state == "not_found":
            log(
                "\nTimed out waiting for FEL USB device. Double-check the USB-A cable is in the "
                "bottom 'CAM' port and retry the FEL pinhole button sequence."
            )

    return result
