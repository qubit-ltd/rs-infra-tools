"""Synchronize the project's rustup channel with the shared build default."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
import re
import sys

DEFAULTS = ".infra/tools/defaults.toml"
TOOLCHAIN = "rust-toolchain.toml"
LEGACY_TOOLCHAIN = "rust-toolchain"
WHEEL = "tomlkit-0.13.3-py3-none-any.whl"


def parse_toml(data: bytes, target: str, vendor: Path):
    wheel = str(vendor / WHEEL)
    if wheel not in sys.path:
        sys.path.insert(0, wheel)
    import tomlkit
    from tomlkit.exceptions import TOMLKitError

    try:
        return tomlkit.parse(data.decode("utf-8"))
    except (UnicodeError, TOMLKitError) as error:
        raise ValueError(f"cannot parse {target}: {error}") from error


def toolchain_update(
    defaults: bytes, read: Callable[[str], bytes | None], vendor: Path,
) -> tuple[str, bytes | None]:
    channel = parse_toml(defaults, DEFAULTS, vendor).get("build_toolchain")
    if not isinstance(channel, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", channel):
        raise ValueError(f"{DEFAULTS}: invalid build_toolchain")

    data = read(TOOLCHAIN)
    legacy = read(LEGACY_TOOLCHAIN)
    if data is not None and legacy is not None:
        raise ValueError(f"keep only one of {TOOLCHAIN} and {LEGACY_TOOLCHAIN}")
    target = TOOLCHAIN
    if legacy is not None:
        target, data = LEGACY_TOOLCHAIN, legacy
        match = re.fullmatch(rb"(\s*)([A-Za-z0-9._-]+)(\s*)", legacy)
        if match:
            expected = channel.encode("ascii")
            if match[2] == expected:
                return target, None
            return target, match[1] + expected + match[3]
    if data is None:
        return target, f'[toolchain]\nchannel = "{channel}"\n'.encode("utf-8")

    doc = parse_toml(data, target, vendor)
    if "toolchain" not in doc:
        doc["toolchain"] = {}
    toolchain = doc["toolchain"]
    if not isinstance(toolchain, Mapping):
        raise ValueError(f"{target}: expected a toolchain table")
    if "path" in toolchain:
        raise ValueError(f"{target}: remove toolchain.path to use the shared build channel")
    if toolchain.get("channel") == channel:
        return target, None
    toolchain["channel"] = channel
    return target, doc.as_string().encode("utf-8")
