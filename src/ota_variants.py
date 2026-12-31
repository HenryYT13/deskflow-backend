"""Hardware-aware ESP32 OTA variant selection and binary compatibility validator."""

from __future__ import annotations

import hashlib
import os
import re
import struct
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


ESP_IMAGE_HEADER_MAGIC = 0xE9
ESP_APP_DESC_MAGIC = 0xABCD5432
MIN_APP_BINARY_BYTES = 32_768  # 32 KiB floor for real ESP-IDF/Arduino app images

CHIP_ID_TO_MCU: Dict[int, str] = {
    0: "esp32",
    2: "esp32s2",
    5: "esp32c3",
    9: "esp32s3",
    12: "esp32c2",
    13: "esp32c6",
    16: "esp32h2",
}


class OtaCompatibilityError(ValueError):
    """Raised when a firmware binary or release asset is incompatible with the target station."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class FirmwareVariantSpec:
    variant: str
    target_mcu: str
    chip_id: int
    partition_layout: str
    max_slot_bytes: int
    requires_external_speaker: bool
    requires_airplay: bool
    description: str


FIRMWARE_VARIANTS: Dict[str, FirmwareVariantSpec] = {
    "esp32s3-speaker-airplay": FirmwareVariantSpec(
        variant="esp32s3-speaker-airplay",
        target_mcu="esp32s3",
        chip_id=9,
        partition_layout="custom_16mb",
        max_slot_bytes=0x640000,  # 6,553,600 bytes (app0 / app1)
        requires_external_speaker=True,
        requires_airplay=True,
        description="ESP32-S3 N16R8 (16MB Flash, 8MB OPI PSRAM) with MAX98357A speaker & AirPlay 1",
    ),
    "esp32s3-standard": FirmwareVariantSpec(
        variant="esp32s3-standard",
        target_mcu="esp32s3",
        chip_id=9,
        partition_layout="custom_16mb",
        max_slot_bytes=0x640000,
        requires_external_speaker=False,
        requires_airplay=False,
        description="ESP32-S3 N16R8 standard build (piezo buzzer fallback, AirPlay disabled)",
    ),
    "esp32-classic": FirmwareVariantSpec(
        variant="esp32-classic",
        target_mcu="esp32",
        chip_id=0,
        partition_layout="min_spiffs",
        max_slot_bytes=0x1E0000,  # 1,966,080 bytes (app0 / app1)
        requires_external_speaker=False,
        requires_airplay=False,
        description="ESP32-WROOM-32 Classic (4MB Flash, min_spiffs)",
    ),
}

VARIANT_ALIASES: Dict[str, str] = {
    "esp32s3-speaker-airplay": "esp32s3-speaker-airplay",
    "esp32-s3-speaker-airplay": "esp32s3-speaker-airplay",
    "s3-speaker-airplay": "esp32s3-speaker-airplay",
    "esp32s3-airplay": "esp32s3-speaker-airplay",
    "esp32s3-speaker": "esp32s3-speaker-airplay",
    "esp32s3-standard": "esp32s3-standard",
    "esp32-s3-standard": "esp32s3-standard",
    "s3-standard": "esp32s3-standard",
    "esp32-classic": "esp32-classic",
    "esp32classic": "esp32-classic",
    "classic": "esp32-classic",
    "khkt": "esp32-classic",
}


def normalize_variant(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower().replace("_", "-")
    return VARIANT_ALIASES.get(cleaned)


def infer_variant_from_filename(filename: Optional[str]) -> Optional[str]:
    if not filename:
        return None
    name = os.path.basename(str(filename)).lower()
    if "esp32s3" in name or "esp32-s3" in name or "deskflow_s3" in name:
        if "speaker" in name or "airplay" in name:
            return "esp32s3-speaker-airplay"
        if "standard" in name:
            return "esp32s3-standard"
        return None
    if "esp32-classic" in name or "esp32classic" in name or name == "khkt.ino.bin":
        return "esp32-classic"
    return None


def detect_station_variant(
    device_status: Optional[Dict[str, Any]] = None,
    device_settings: Optional[Dict[str, Any]] = None,
    requested_variant: Optional[str] = None,
    default_variant: Optional[str] = None,
) -> Tuple[FirmwareVariantSpec, str]:
    """Determines the target FirmwareVariantSpec and records the detection source."""
    ds = device_status or {}
    cfg = device_settings or {}

    # 1. Explicit caller request
    if requested_variant is not None and str(requested_variant).strip() != "":
        norm = normalize_variant(requested_variant)
        if not norm:
            raise OtaCompatibilityError(
                "invalid_firmware_variant",
                f"Unsupported firmware variant '{requested_variant}'. Allowed: {', '.join(FIRMWARE_VARIANTS.keys())}.",
                {"requested_variant": requested_variant, "allowed_variants": list(FIRMWARE_VARIANTS.keys())},
            )
        return FIRMWARE_VARIANTS[norm], "explicit_request"

    # 2. Live station MQTT telemetry (highest trust for connected hardware)
    reported_variant = normalize_variant(ds.get("fw_variant") or ds.get("firmware_variant"))
    if reported_variant:
        return FIRMWARE_VARIANTS[reported_variant], "station_telemetry_variant"

    raw_mcu = str(ds.get("mcu") or ds.get("target_mcu") or "").strip().lower().replace("-", "")
    chip_id_val = ds.get("chip_id")
    if chip_id_val is not None:
        try:
            cid = int(chip_id_val)
            raw_mcu = raw_mcu or CHIP_ID_TO_MCU.get(cid, "")
        except (TypeError, ValueError):
            pass

    if raw_mcu == "esp32s3":
        has_speaker = bool(ds.get("external_speaker")) or bool(ds.get("airplay"))
        if "external_speaker" not in ds and "airplay" not in ds:
            cfg_var = normalize_variant(cfg.get("ota_firmware_variant"))
            if cfg_var and FIRMWARE_VARIANTS[cfg_var].target_mcu == "esp32s3":
                return FIRMWARE_VARIANTS[cfg_var], "station_mcu_plus_configured_variant"
        return (
            FIRMWARE_VARIANTS["esp32s3-speaker-airplay" if has_speaker else "esp32s3-standard"],
            "station_telemetry_mcu",
        )
    if raw_mcu == "esp32":
        return FIRMWARE_VARIANTS["esp32-classic"], "station_telemetry_mcu"

    # 3. Persisted hardware profile in station_settings.json
    cfg_variant = normalize_variant(cfg.get("ota_firmware_variant"))
    if cfg_variant:
        return FIRMWARE_VARIANTS[cfg_variant], "configured_station_profile"

    cfg_mcu = str(cfg.get("ota_target_mcu") or "").strip().lower().replace("-", "")
    if cfg_mcu == "esp32s3":
        has_speaker = bool(cfg.get("ota_external_speaker", True)) or bool(cfg.get("ota_airplay", True))
        return (
            FIRMWARE_VARIANTS["esp32s3-speaker-airplay" if has_speaker else "esp32s3-standard"],
            "configured_station_mcu",
        )
    if cfg_mcu == "esp32":
        return FIRMWARE_VARIANTS["esp32-classic"], "configured_station_mcu"

    # 4. Environment / deployment default
    env_var = normalize_variant(default_variant or os.getenv("DESKFLOW_OTA_DEFAULT_VARIANT"))
    if env_var:
        return FIRMWARE_VARIANTS[env_var], "environment_default"

    raise OtaCompatibilityError(
        "unknown_target_hardware",
        "Unable to determine station MCU/variant. Set ota_firmware_variant or pass variant explicitly to avoid flashing an incompatible binary.",
        {"allowed_variants": list(FIRMWARE_VARIANTS.keys())},
    )


def select_release_asset(
    assets: List[Dict[str, Any]],
    spec: FirmwareVariantSpec,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Selects the exact matching application .bin asset (and SHA256SUMS.txt if present) for spec."""

    def _is_candidate_app_bin(asset: Dict[str, Any]) -> bool:
        name = str(asset.get("name") or "").lower()
        if not name.endswith(".bin"):
            return False
        if any(bad in name for bad in ("bootloader", "partitions", "merged", "boot_app0")):
            return False
        return True

    checksum_asset = next(
        (a for a in assets if str(a.get("name") or "").strip().upper() == "SHA256SUMS.TXT"),
        None,
    )

    candidates = [a for a in assets if _is_candidate_app_bin(a)]
    matched: Optional[Dict[str, Any]] = None

    for asset in candidates:
        name = str(asset.get("name") or "").lower()
        inferred = infer_variant_from_filename(name)
        if inferred == spec.variant:
            matched = asset
            break

    # Legacy compatibility ONLY for esp32-classic on older releases (pre-4.0.1)
    if matched is None and spec.variant == "esp32-classic":
        matched = next(
            (a for a in candidates if str(a.get("name") or "").lower() in ("khkt.ino.bin", "firmware_latest.bin")),
            None,
        )

    if matched is None:
        raise OtaCompatibilityError(
            "variant_asset_not_found",
            f"No compatible firmware .bin asset found in release for target variant '{spec.variant}' ({spec.target_mcu}).",
            {
                "requested_variant": spec.variant,
                "target_mcu": spec.target_mcu,
                "available_bins": [str(a.get("name") or "") for a in candidates],
            },
        )

    return matched, checksum_asset


def parse_sha256sums(text: str) -> Dict[str, str]:
    """Parses GNU sha256sum / shasum output into {basename_lower: sha256_lower}."""
    mapping: Dict[str, str] = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", s)
        if not m:
            continue
        digest = m.group(1).lower()
        fname = os.path.basename(m.group(2).strip()).lower()
        if fname:
            mapping[fname] = digest
    return mapping


def inspect_esp_firmware_binary(binary_data: bytes) -> Dict[str, Any]:
    """Parses the ESP-IDF / Arduino-ESP32 image header and esp_app_desc_t block."""
    if not binary_data or len(binary_data) < MIN_APP_BINARY_BYTES:
        raise OtaCompatibilityError(
            "invalid_firmware_binary",
            f"Firmware image is too small ({len(binary_data) if binary_data else 0} bytes; minimum {MIN_APP_BINARY_BYTES}).",
            {"size_bytes": len(binary_data) if binary_data else 0},
        )

    magic = binary_data[0]
    if magic != ESP_IMAGE_HEADER_MAGIC:
        raise OtaCompatibilityError(
            "invalid_esp_image_header",
            f"Invalid ESP image magic byte 0x{magic:02X} (expected 0xE9).",
            {"magic": f"0x{magic:02x}"},
        )

    chip_id = struct.unpack_from("<H", binary_data, 12)[0]
    mcu = CHIP_ID_TO_MCU.get(chip_id, f"unknown_chip_{chip_id}")

    desc_magic = struct.unpack_from("<I", binary_data, 32)[0]
    if desc_magic != ESP_APP_DESC_MAGIC:
        raise OtaCompatibilityError(
            "invalid_esp_app_desc",
            f"Missing esp_app_desc_t magic 0xABCD5432 (got 0x{desc_magic:08X}); refusing bootloader/partition/corrupt image.",
            {"desc_magic": f"0x{desc_magic:08x}", "chip_id": chip_id, "mcu": mcu},
        )

    app_version = binary_data[48:80].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    project_name = binary_data[80:112].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    idf_ver = binary_data[144:176].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    sha256_hex = hashlib.sha256(binary_data).hexdigest()

    return {
        "chip_id": chip_id,
        "mcu": mcu,
        "size_bytes": len(binary_data),
        "sha256": sha256_hex,
        "app_version": app_version,
        "project_name": project_name,
        "idf_ver": idf_ver,
    }


def validate_firmware_for_variant(
    binary_data: bytes,
    spec: FirmwareVariantSpec,
    filename: str = "",
    expected_sha256: Optional[str] = None,
    station_ota_slot_bytes: Optional[int] = None,
) -> Dict[str, Any]:
    """Strictly verifies chip_id, variant filename coherence, partition slot size, and SHA-256."""
    info = inspect_esp_firmware_binary(binary_data)

    if info["chip_id"] != spec.chip_id:
        raise OtaCompatibilityError(
            "chip_id_mismatch",
            f"Incompatible firmware binary: image targets {info['mcu']} (chip_id={info['chip_id']}), "
            f"but station requires {spec.target_mcu} (chip_id={spec.chip_id}, variant={spec.variant}).",
            {
                "binary_chip_id": info["chip_id"],
                "binary_mcu": info["mcu"],
                "expected_chip_id": spec.chip_id,
                "expected_mcu": spec.target_mcu,
                "expected_variant": spec.variant,
                "filename": filename,
            },
        )

    inferred_from_name = infer_variant_from_filename(filename)
    if inferred_from_name is not None and inferred_from_name != spec.variant:
        raise OtaCompatibilityError(
            "variant_filename_mismatch",
            f"Firmware filename '{filename}' identifies variant '{inferred_from_name}', "
            f"which does not match target station variant '{spec.variant}'.",
            {
                "filename": filename,
                "filename_variant": inferred_from_name,
                "expected_variant": spec.variant,
            },
        )

    effective_slot_limit = spec.max_slot_bytes
    if station_ota_slot_bytes is not None:
        try:
            s_limit = int(station_ota_slot_bytes)
            if s_limit > 0:
                effective_slot_limit = min(effective_slot_limit, s_limit)
        except (TypeError, ValueError):
            pass

    if info["size_bytes"] > effective_slot_limit:
        raise OtaCompatibilityError(
            "partition_overflow",
            f"Firmware image ({info['size_bytes']} bytes) exceeds target OTA partition slot limit "
            f"({effective_slot_limit} bytes for {spec.partition_layout}).",
            {
                "size_bytes": info["size_bytes"],
                "max_slot_bytes": effective_slot_limit,
                "partition_layout": spec.partition_layout,
            },
        )

    sha256_verified = False
    if expected_sha256:
        clean_expected = expected_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", clean_expected):
            raise OtaCompatibilityError(
                "invalid_expected_sha256",
                "Expected SHA-256 digest must be 64 lowercase hexadecimal characters.",
            )
        if info["sha256"] != clean_expected:
            raise OtaCompatibilityError(
                "sha256_mismatch",
                f"SHA-256 verification failed for '{filename}': expected {clean_expected}, got {info['sha256']}.",
                {
                    "expected_sha256": clean_expected,
                    "actual_sha256": info["sha256"],
                    "filename": filename,
                },
            )
        sha256_verified = True

    return {
        **info,
        "target_mcu": spec.target_mcu,
        "firmware_variant": spec.variant,
        "partition_layout": spec.partition_layout,
        "max_slot_bytes": effective_slot_limit,
        "sha256_verified": sha256_verified,
    }
