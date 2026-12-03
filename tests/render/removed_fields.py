"""config/fields.yaml with the three variables removed on 3 December 2026 put
back, for the render tests written against them (see the header of
removed_fields_2026_12_03.yaml beside this file)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REMOVED = Path(__file__).with_name("removed_fields_2026_12_03.yaml")


def with_removed_fields(fields_yaml_path: Path) -> dict[str, Any]:
    """The real field schema plus the removed variables, as a YAML mapping."""
    data: dict[str, Any] = yaml.safe_load(fields_yaml_path.read_text())
    data["fields"] += yaml.safe_load(_REMOVED.read_text())["fields"]
    return data


def write_with_removed_fields(fields_yaml_path: Path, out_dir: Path) -> Path:
    path = out_dir / "fields_with_removed.yaml"
    path.write_text(yaml.dump(
        with_removed_fields(fields_yaml_path), allow_unicode=True, sort_keys=False,
    ))
    return path
