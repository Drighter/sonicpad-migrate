"""Core data models for sonicpad-migrate."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

MANIFEST_SCHEMA_VERSION = "1.0"

DEFAULT_RESTORE_DB_NAMESPACES = [
    "fluidd",
    "mainsail",
    "webcams",
    "timelapse",
    "announcements",
]


@dataclass
class FileChecksum:
    """SHA-256 checksum metadata for a single backed-up file."""

    path: str
    sha256: str
    size: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileChecksum":
        return cls(
            path=str(data["path"]),
            sha256=str(data["sha256"]),
            size=int(data["size"]),
        )


@dataclass
class PrinterInstance:
    """Metadata describing a single printer instance on the Sonic Pad."""

    id: str  # e.g. "printer1", "printer2"
    index: int  # 1-based slot index (1..4)
    name: str  # Human-friendly name
    source_config_dir: str  # e.g. "/mnt/UDISK/printer_config"
    moonraker_port: int = 7125
    config_files: list[str] = field(default_factory=list)
    has_printer_cfg: bool = False
    has_moonraker_conf: bool = False
    has_timelapse_cfg: bool = False
    has_adxl345: bool = False
    detected_serials: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PrinterInstance":
        return cls(
            id=str(data["id"]),
            index=int(data["index"]),
            name=str(data.get("name", data["id"])),
            source_config_dir=str(data.get("source_config_dir", "")),
            moonraker_port=int(data.get("moonraker_port", 7125)),
            config_files=list(data.get("config_files", [])),
            has_printer_cfg=bool(data.get("has_printer_cfg", False)),
            has_moonraker_conf=bool(data.get("has_moonraker_conf", False)),
            has_timelapse_cfg=bool(data.get("has_timelapse_cfg", False)),
            has_adxl345=bool(data.get("has_adxl345", False)),
            detected_serials=list(data.get("detected_serials", [])),
        )


@dataclass
class SourceHardwareInfo:
    """System and hardware inventory gathered from the stock Sonic Pad."""

    hostname: str = ""
    uname: str = ""
    firmware_release: str = ""
    timezone: str = ""
    serial_by_id: list[str] = field(default_factory=list)
    serial_by_path: list[str] = field(default_factory=list)
    tty_devices: list[str] = field(default_factory=list)
    video_devices: list[str] = field(default_factory=list)
    lsusb: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceHardwareInfo":
        return cls(
            hostname=str(data.get("hostname", "")),
            uname=str(data.get("uname", "")),
            firmware_release=str(data.get("firmware_release", "")),
            timezone=str(data.get("timezone", "")),
            serial_by_id=list(data.get("serial_by_id", [])),
            serial_by_path=list(data.get("serial_by_path", [])),
            tty_devices=list(data.get("tty_devices", [])),
            video_devices=list(data.get("video_devices", [])),
            lsusb=list(data.get("lsusb", [])),
        )


@dataclass
class BackupManifest:
    """Top-level manifest written into every backup bundle."""

    schema_version: str
    tool_version: str
    created_at: str
    source_host: str
    acquisition_mode: str  # "ssh+moonraker", "ssh", "moonraker", "local"
    include_gcodes: bool = False
    include_timelapses: bool = False
    include_wifi: bool = False
    printers: list[PrinterInstance] = field(default_factory=list)
    moonraker_db_namespaces: dict[str, list[str]] = field(default_factory=dict)
    hardware: SourceHardwareInfo = field(default_factory=SourceHardwareInfo)
    warnings: list[str] = field(default_factory=list)
    files: list[FileChecksum] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BackupManifest":
        return cls(
            schema_version=str(data.get("schema_version", MANIFEST_SCHEMA_VERSION)),
            tool_version=str(data.get("tool_version", "unknown")),
            created_at=str(data.get("created_at", "")),
            source_host=str(data.get("source_host", "")),
            acquisition_mode=str(data.get("acquisition_mode", "unknown")),
            include_gcodes=bool(data.get("include_gcodes", False)),
            include_timelapses=bool(data.get("include_timelapses", False)),
            include_wifi=bool(data.get("include_wifi", False)),
            printers=[PrinterInstance.from_dict(p) for p in data.get("printers", [])],
            moonraker_db_namespaces={
                str(k): list(v) for k, v in data.get("moonraker_db_namespaces", {}).items()
            },
            hardware=SourceHardwareInfo.from_dict(data.get("hardware", {})),
            warnings=list(data.get("warnings", [])),
            files=[FileChecksum.from_dict(f) for f in data.get("files", [])],
        )


@dataclass
class TransformChange:
    """A single recorded change or finding produced during config transformation."""

    file: str
    category: str
    severity: str  # "info", "warning", "action_required"
    message: str
    section: str = ""


@dataclass
class TransformOptions:
    """User-configurable options controlling Stock -> Debian config transformation."""

    debian_user: str = "sonic"
    frontend: str = "auto"  # "auto", "mainsail", "fluidd", "none"
    layout: str = "auto"  # "auto", "standard", "kiauh-multi"
    serial_map: dict[str, str] = field(default_factory=dict)
    replace_stock_macros: bool = False
    preserve_update_manager: bool = True
    include_gcodes: bool = False
    include_timelapses: bool = False
    include_wifi: bool = False
    restore_history: bool = False
    restore_db_namespaces: list[str] = field(
        default_factory=lambda: list(DEFAULT_RESTORE_DB_NAMESPACES)
    )
    existing_update_managers: dict[str, str] = field(default_factory=dict)
    has_moonraker_timelapse: bool | None = None
    has_frontend_cfg: bool | None = None


@dataclass
class StagedPrinter:
    """Mapping from a backed-up printer instance to its Debian target paths."""

    id: str
    index: int
    name: str
    moonraker_port: int
    debian_data_dir: str  # e.g. "/home/sonic/printer_data"
    staged_rel_dir: str  # relative path inside staging dir
    serial_assigned: str = ""
    needs_serial_mapping: bool = False
    has_adxl345: bool = False
    klipper_service: str = "klipper"
    moonraker_service: str = "moonraker"


@dataclass
class TransformResult:
    """Output summary of transforming a backup into Debian-ready staged artifacts."""

    output_dir: str
    frontend_selected: str
    layout_selected: str
    printers: list[StagedPrinter] = field(default_factory=list)
    changes: list[TransformChange] = field(default_factory=list)
    diffs: dict[str, str] = field(default_factory=dict)
    action_items: list[str] = field(default_factory=list)
    generated_files: list[str] = field(default_factory=list)


@dataclass
class DebianTargetProbe:
    """Live environment probe results from a target Debian Sonic Pad."""

    host: str
    user: str
    home_dir: str = "/home/sonic"
    existing_printer_dirs: list[str] = field(default_factory=list)
    detected_frontend: str = "mainsail"  # "mainsail", "fluidd", "none"
    existing_moonraker_update_managers: dict[str, str] = field(default_factory=dict)
    serial_by_id: list[str] = field(default_factory=list)
    serial_by_path: list[str] = field(default_factory=list)
    video_devices: list[str] = field(default_factory=list)
    has_spidev2: bool = False
    spidev2_owner: str = ""
    systemd_services: list[str] = field(default_factory=list)
    active_moonraker_ports: list[int] = field(default_factory=list)
    has_moonraker_timelapse: bool = False
    has_frontend_cfg: bool = False
