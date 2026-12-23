"""Unified diff and Markdown migration report generator."""

from __future__ import annotations

import difflib
from pathlib import Path

from .models import BackupManifest, TransformResult


def compute_unified_diff(
    original_text: str,
    transformed_text: str,
    *,
    from_label: str,
    to_label: str,
) -> str:
    """Return a standard unified diff string (empty string if identical)."""
    if original_text == transformed_text:
        return ""
    lines = list(
        difflib.unified_diff(
            original_text.splitlines(keepends=True),
            transformed_text.splitlines(keepends=True),
            fromfile=from_label,
            tofile=to_label,
        )
    )
    return "".join(lines)


def render_migration_report(
    manifest: BackupManifest,
    result: TransformResult,
) -> str:
    """Render a comprehensive Markdown report summarizing all migration changes."""
    lines: list[str] = [
        "# Sonic Pad -> Debian Migration Report",
        "",
        f"- **Source Host:** `{manifest.source_host}`",
        f"- **Backup Created:** `{manifest.created_at}`",
        f"- **Acquisition Mode:** `{manifest.acquisition_mode}`",
        f"- **Selected Frontend:** `{result.frontend_selected}`",
        f"- **Directory Layout:** `{result.layout_selected}`",
        f"- **Staged Output Directory:** `{result.output_dir}`",
        "",
    ]

    if result.action_items:
        lines.append("## Action Required Before Starting Prints")
        lines.append("")
        for item in result.action_items:
            lines.append(f"- [ ] {item}")
        lines.append("")

    lines.append("## Migrated Printer Instances")
    lines.append("")
    lines.append("| Printer | Name | Moonraker Port | Debian Data Dir | MCU Serial | ADXL345 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for p in result.printers:
        serial_display = (
            f"`{p.serial_assigned}`"
            if p.serial_assigned
            else "**NEEDS MAPPING**" if p.needs_serial_mapping else "(unchanged)"
        )
        adxl = "Yes (`spidev2.0`)" if p.has_adxl345 else "No"
        lines.append(
            f"| `{p.id}` | {p.name} | `{p.moonraker_port}` | `{p.debian_data_dir}` | {serial_display} | {adxl} |"
        )
    lines.append("")

    # Group changes by severity
    for severity, heading in (
        ("action_required", "## Action-Required Findings"),
        ("warning", "## Warnings & Review Items"),
        ("info", "## Automatic Transformations Applied"),
    ):
        matching = [c for c in result.changes if c.severity == severity]
        if not matching:
            continue
        lines.append(heading)
        lines.append("")
        for ch in matching:
            sec_str = f" `[{ch.section}]`" if ch.section else ""
            lines.append(f"- **`{ch.file}`**{sec_str} ({ch.category}): {ch.message}")
        lines.append("")

    if result.generated_files:
        lines.append("## Generated Auxiliary Debian Files")
        lines.append("")
        for rel in result.generated_files:
            lines.append(f"- `{rel}`")
        lines.append("")

    if result.diffs:
        lines.append("## Configuration Diffs")
        lines.append("")
        for rel, diff_text in sorted(result.diffs.items()):
            lines.append(f"### `{rel}`")
            lines.append("")
            lines.append("```diff")
            lines.append(diff_text.rstrip("\n"))
            lines.append("```")
            lines.append("")

    lines.extend(
        [
            "## Important Debian Safety Reminders",
            "",
            "- **Graceful Shutdown Required:** Unlike stock Tina Linux (read-only SquashFS), "
            "SonicPad-Debian uses a **read/write root filesystem**. Always shut down cleanly "
            "via KlipperScreen, Mainsail/Fluidd, or `sudo shutdown now` before flipping the power switch.",
            "- **Avoid KIAUH Core Reinstalls:** Keep core SonicPad-Debian OS packages managed via "
            "`apt` and repository instructions rather than overwriting system dependencies.",
            "- **Verify Homing & Endstops First:** After Klipper reaches `ready`, verify temperatures, "
            "endstops (`QUERY_ENDSTOPS`), and probe Z-offset before starting your first print.",
            "",
        ]
    )
    return "\n".join(lines)


def write_diffs_and_report(
    output_dir: Path,
    manifest: BackupManifest,
    result: TransformResult,
) -> Path:
    """Write individual ``.diff`` files and ``migration_report.md`` into ``output_dir``."""
    diffs_dir = output_dir / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    for rel, diff_text in result.diffs.items():
        safe_name = rel.replace("/", "__").replace("\\", "__") + ".diff"
        (diffs_dir / safe_name).write_text(diff_text, encoding="utf-8")

    report_md = render_migration_report(manifest, result)
    report_path = output_dir / "migration_report.md"
    report_path.write_text(report_md, encoding="utf-8")
    return report_path
