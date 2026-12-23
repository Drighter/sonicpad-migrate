"""Lossless Klipper & Moonraker configuration parser and editor.

Python's built-in ``configparser`` strips comments, chokes on Klipper's
``[include ...]`` headers and multiline ``gcode:`` blocks, and corrupts the
``#*# <---------------------- SAVE_CONFIG ---------------------->`` footer.

This module parses Klipper/Moonraker config files into an ordered list of
sections while preserving comments, whitespace, ordering, multiline values,
and the byte-exact ``SAVE_CONFIG`` calibration block.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SAVE_CONFIG_RE = re.compile(r"^#\*#\s*<-+\s*SAVE_CONFIG\s*-+>\s*$")
SECTION_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:[#;].*)?$")
OPTION_LINE_RE = re.compile(r"^([A-Za-z0-9_.\-]+)\s*([:=])\s*(.*)$")


@dataclass
class ConfigSection:
    """Represents one ``[section]`` block inside a Klipper/Moonraker config."""

    name: str
    lines: list[str] = field(default_factory=list)
    commented_out: bool = False

    @property
    def normalized_name(self) -> str:
        return " ".join(self.name.strip().lower().split())

    @property
    def is_include(self) -> bool:
        return self.normalized_name.startswith("include ")

    @property
    def include_target(self) -> str:
        if not self.is_include:
            return ""
        return self.name.strip()[len("include") :].strip()

    def _find_option_span(self, key: str) -> tuple[int, int, str, str] | None:
        """Return ``(start_idx, end_idx_exclusive, delimiter, value)`` for ``key``."""
        target = key.strip().lower()
        idx = 1  # skip header line at index 0
        while idx < len(self.lines):
            raw = self.lines[idx]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                idx += 1
                continue
            if raw[0].isspace():
                # Continuation line belonging to an earlier option
                idx += 1
                continue
            match = OPTION_LINE_RE.match(raw)
            if not match:
                idx += 1
                continue
            opt_key, delim, first_val = match.group(1), match.group(2), match.group(3)
            end = idx + 1
            cont_lines: list[str] = []
            while end < len(self.lines):
                nxt = self.lines[end]
                if not nxt.strip():
                    # Look ahead: blank line is only part of multiline value if followed
                    # by an indented continuation line.
                    look = end + 1
                    while look < len(self.lines) and not self.lines[look].strip():
                        look += 1
                    if look < len(self.lines) and self.lines[look][:1].isspace():
                        cont_lines.append("")
                        end += 1
                        continue
                    break
                if nxt[0].isspace():
                    cont_lines.append(nxt)
                    end += 1
                    continue
                break
            if opt_key.lower() == target:
                if cont_lines:
                    value = "\n".join([first_val] + cont_lines)
                else:
                    value = first_val.strip()
                return (idx, end, delim, value)
            idx = end
        return None

    def has_option(self, key: str) -> bool:
        return self._find_option_span(key) is not None

    def get_option(self, key: str, default: str | None = None) -> str | None:
        span = self._find_option_span(key)
        if span is None:
            return default
        return span[3]

    def get_option_raw_value(self, key: str) -> str | None:
        """Return option value with inline comments stripped for simple single-line keys."""
        val = self.get_option(key)
        if val is None:
            return None
        if "\n" in val:
            return val
        for comment_char in (" #", "\t#", " ;", "\t;"):
            pos = val.find(comment_char)
            if pos != -1:
                val = val[:pos]
        return val.strip()

    def list_options(self) -> list[tuple[str, str]]:
        """List all ``(key, value)`` pairs in this section in order."""
        results: list[tuple[str, str]] = []
        idx = 1
        while idx < len(self.lines):
            raw = self.lines[idx]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith(";") or raw[0].isspace():
                idx += 1
                continue
            match = OPTION_LINE_RE.match(raw)
            if not match:
                idx += 1
                continue
            opt_key, first_val = match.group(1), match.group(3)
            end = idx + 1
            cont: list[str] = []
            while end < len(self.lines):
                nxt = self.lines[end]
                if nxt and nxt[0].isspace():
                    cont.append(nxt)
                    end += 1
                else:
                    break
            val = "\n".join([first_val] + cont) if cont else first_val.strip()
            results.append((opt_key, val))
            idx = end
        return results

    def set_option(
        self,
        key: str,
        value: str,
        *,
        delimiter: str = ":",
        comment: str | None = None,
    ) -> None:
        """Update an existing option or append a new one to this section."""
        value_lines = value.splitlines() if "\n" in value else [value]
        if len(value_lines) == 1:
            formatted = [f"{key}{delimiter} {value_lines[0]}".rstrip()]
        else:
            formatted = [f"{key}{delimiter}"] + [
                line if (not line or line[0].isspace()) else f"    {line}"
                for line in value_lines
            ]
        if comment:
            formatted.insert(0, f"# [sonicpad-migrate] {comment}")

        span = self._find_option_span(key)
        if span is not None:
            start, end, existing_delim, _ = span
            if len(value_lines) == 1:
                formatted[-1] = f"{key}{existing_delim} {value_lines[0]}".rstrip()
            else:
                formatted[1 if comment else 0] = f"{key}{existing_delim}"
            self.lines[start:end] = formatted
            return

        # Insert before trailing blank lines so spacing between sections is preserved
        insert_at = len(self.lines)
        while insert_at > 1 and not self.lines[insert_at - 1].strip():
            insert_at -= 1
        self.lines[insert_at:insert_at] = formatted

    def comment_out_option(self, key: str, reason: str | None = None) -> bool:
        """Comment out an option and all its continuation lines in place."""
        span = self._find_option_span(key)
        if span is None:
            return False
        start, end, _, _ = span
        replacement: list[str] = []
        if reason:
            replacement.append(f"# [sonicpad-migrate] {reason}")
        for line in self.lines[start:end]:
            if line.strip().startswith("#"):
                replacement.append(line)
            else:
                replacement.append(f"# {line}" if line else "#")
        self.lines[start:end] = replacement
        return True

    def comment_out_section(self, reason: str | None = None) -> None:
        """Comment out the entire section (header and body) while keeping trailing blanks."""
        if self.commented_out:
            return
        trailing_blanks = 0
        while trailing_blanks < len(self.lines) and not self.lines[len(self.lines) - 1 - trailing_blanks].strip():
            trailing_blanks += 1
        cutoff = len(self.lines) - trailing_blanks
        new_lines: list[str] = []
        if reason:
            new_lines.append(f"# [sonicpad-migrate] {reason}")
        for line in self.lines[:cutoff]:
            if not line.strip():
                new_lines.append(line)
            elif line.lstrip().startswith("#"):
                new_lines.append(line)
            else:
                new_lines.append(f"# {line}")
        new_lines.extend(self.lines[cutoff:])
        self.lines = new_lines
        self.commented_out = True

    def render(self) -> str:
        return "\n".join(self.lines)


class KlipperConfigDocument:
    """Lossless representation of a Klipper or Moonraker configuration file."""

    def __init__(
        self,
        preamble_lines: list[str] | None = None,
        sections: list[ConfigSection] | None = None,
        save_config_block: str = "",
    ) -> None:
        self.preamble_lines: list[str] = list(preamble_lines or [])
        self.sections: list[ConfigSection] = list(sections or [])
        self.save_config_block: str = save_config_block

    @classmethod
    def parse(cls, text: str) -> "KlipperConfigDocument":
        """Parse raw config text while isolating any ``SAVE_CONFIG`` footer verbatim."""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        raw_lines = normalized.split("\n")

        # Separate SAVE_CONFIG footer verbatim so calibration data is never modified.
        save_idx: int | None = None
        for i, line in enumerate(raw_lines):
            if SAVE_CONFIG_RE.match(line):
                save_idx = i
                break

        if save_idx is not None:
            body_lines = raw_lines[:save_idx]
            save_config_block = "\n".join(raw_lines[save_idx:])
        else:
            body_lines = raw_lines
            save_config_block = ""

        # Trim one trailing empty element introduced by trailing newline in input
        if body_lines and body_lines[-1] == "" and save_idx is None:
            body_lines = body_lines[:-1]

        preamble: list[str] = []
        sections: list[ConfigSection] = []
        current: ConfigSection | None = None

        for line in body_lines:
            match = SECTION_HEADER_RE.match(line)
            if match:
                current = ConfigSection(name=match.group(1).strip(), lines=[line])
                sections.append(current)
            elif current is None:
                preamble.append(line)
            else:
                current.lines.append(line)

        return cls(
            preamble_lines=preamble,
            sections=sections,
            save_config_block=save_config_block,
        )

    def active_sections(self) -> list[ConfigSection]:
        return [s for s in self.sections if not s.commented_out]

    def find_sections(self, name: str) -> list[ConfigSection]:
        target = " ".join(name.strip().lower().split())
        return [s for s in self.active_sections() if s.normalized_name == target]

    def get_section(self, name: str) -> ConfigSection | None:
        matches = self.find_sections(name)
        return matches[0] if matches else None

    def has_section(self, name: str) -> bool:
        return self.get_section(name) is not None

    def get_includes(self) -> list[ConfigSection]:
        return [s for s in self.active_sections() if s.is_include]

    def has_include(self, target: str) -> bool:
        norm = target.strip().lower()
        return any(s.include_target.lower() == norm for s in self.get_includes())

    def add_include(
        self,
        target: str,
        *,
        comment: str | None = None,
        at_top: bool = True,
    ) -> ConfigSection:
        lines: list[str] = []
        if comment:
            lines.append(f"# [sonicpad-migrate] {comment}")
        lines.append(f"[include {target}]")
        lines.append("")
        section = ConfigSection(name=f"include {target}", lines=lines)
        if at_top:
            self.sections.insert(0, section)
        else:
            self.sections.append(section)
        return section

    def add_section(
        self,
        name: str,
        options: dict[str, str] | list[tuple[str, str]] | None = None,
        *,
        comment: str | None = None,
        at_top: bool = False,
    ) -> ConfigSection:
        lines: list[str] = []
        if comment:
            lines.append(f"# [sonicpad-migrate] {comment}")
        lines.append(f"[{name}]")
        items = options.items() if isinstance(options, dict) else (options or [])
        for key, value in items:
            if "\n" in value:
                lines.append(f"{key}:")
                for sub in value.splitlines():
                    lines.append(sub if (not sub or sub[0].isspace()) else f"    {sub}")
            else:
                lines.append(f"{key}: {value}".rstrip())
        lines.append("")
        section = ConfigSection(name=name, lines=lines)
        if at_top:
            self.sections.insert(0, section)
        else:
            self.sections.append(section)
        return section

    def append_raw_block(self, raw_block: str) -> None:
        """Append raw section text (e.g. preserved Debian update_manager blocks)."""
        parsed = KlipperConfigDocument.parse(raw_block)
        if parsed.preamble_lines and any(line.strip() for line in parsed.preamble_lines):
            if self.sections:
                self.sections[-1].lines.extend([""] + parsed.preamble_lines)
            else:
                self.preamble_lines.extend(parsed.preamble_lines)
        self.sections.extend(parsed.sections)

    def render(self) -> str:
        """Render the full document back to Klipper config text."""
        out_lines: list[str] = []
        if self.preamble_lines:
            out_lines.extend(self.preamble_lines)
        for sec in self.sections:
            out_lines.extend(sec.lines)

        body = "\n".join(out_lines)
        if self.save_config_block:
            if body and not body.endswith("\n"):
                body += "\n"
            # Preserve clean blank line before SAVE_CONFIG if not already present
            if body and not body.endswith("\n\n"):
                body += "\n"
            result = body + self.save_config_block
        else:
            result = body

        if result and not result.endswith("\n"):
            result += "\n"
        return result
