"""Batch conversion of saved EXB files through the official CAXA CRX saveAs API."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Literal

from . import drawing_set, exb_workflow as exb, native

# These are the versions exposed by the CAXA 2027 CRX CRxDbExbVersion enum.
SUPPORTED_EXB_VERSIONS = ("2011", "2013", "2015", "2018", "2022", "2024")


def _selection(root: Path, recursive: bool, files: list[str] | None) -> dict[str, Path]:
    available = {p.relative_to(root).as_posix(): p for p in drawing_set._inventory(root, recursive)}
    if files is None:
        return dict(sorted(available.items()))
    selected: dict[str, Path] = {}
    for raw in files:
        name = str(raw).replace("\\", "/")
        if name not in available or name in selected:
            raise ValueError(f"Select each exact relative EXB path once: {raw!r}")
        selected[name] = available[name]
    if not selected:
        raise ValueError("Select at least one EXB file.")
    return dict(sorted(selected.items()))


def _folders(folder_path: str, output_folder: str) -> tuple[Path, Path]:
    root = Path(folder_path).expanduser()
    output = Path(output_folder).expanduser()
    if not root.is_absolute() or not output.is_absolute():
        raise ValueError("Use absolute input and output folders.")
    root = root.resolve(strict=True)
    if not root.is_dir() or root == root.parent or not output.parent.is_dir():
        raise ValueError("Use an existing input folder and an output folder with an existing parent.")
    output = output.parent.resolve(strict=True) / output.name
    if output == root or output.is_relative_to(root):
        raise ValueError("Use a new output folder outside the input tree.")
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Choose a new output folder: {output}")
    return root, output


def _read_unchanged(path: Path, revision: str) -> bytes:
    if path.resolve(strict=True) != path:
        raise ValueError(f"Redirected source: {path.name}")
    data = exb._read_bytes(path)
    if exb._revision(data) != revision:
        raise ValueError(f"Source changed: {path.name}. Preview again.")
    return data


def _fingerprint(plan: dict[str, Any]) -> str:
    return exb._revision(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def caxa_batch_convert_exb_version(
    folder_path: str,
    output_folder: str,
    target_version: str,
    files: list[str] | None = None,
    recursive: bool = False,
    source: Literal["auto", "native_file"] = "auto",
    preview_id: str | None = None,
) -> dict[str, Any]:
    """Preview or publish a batch EXB version conversion through official CAXA CRX.

    The first call scans the saved input set and returns ``preview_id``. Repeat the
    exact request with that id to convert into a new output folder. Originals are
    never overwritten. Conversion is performed by CAXA 2027's official
    ``CRxDbDatabase::saveAs(..., CRxDbExbVersion)`` and each output is reopened by
    CRX before publication. The supported target versions are 2011, 2013, 2015,
    2018, 2022 and 2024. ``outcome_unknown`` is never retried automatically.
    """
    target_version = str(target_version).strip()
    if target_version not in SUPPORTED_EXB_VERSIONS:
        raise ValueError(
            f"Unsupported target_version {target_version!r}; official CAXA 2027 CRX supports "
            + ", ".join(SUPPORTED_EXB_VERSIONS) + "."
        )
    if source not in ("auto", "native_file"):
        raise ValueError("EXB version conversion requires source='native_file' or source='auto'.")
    root, output = _folders(folder_path, output_folder)
    selected = _selection(root, recursive, files)
    if not selected:
        raise ValueError("No EXB files found in the selected input scope.")
    rows: list[dict[str, Any]] = []
    for relative, path in selected.items():
        row: dict[str, Any] = {
            "file": relative,
            "output_file": relative,
            "target_version": target_version,
            "state": "ready",
            "issues": [],
        }
        try:
            data = exb._read_bytes(path)
            row.update(source_revision=exb._revision(data), source_size=len(data))
        except (OSError, ValueError) as exc:
            row["state"] = "blocked"
            row["issues"].append(str(exc)[:400])
        rows.append(row)
    plan: dict[str, Any] = {
        "folder_path": str(root),
        "output_folder": str(output),
        "recursive": recursive,
        "source": "native_file",
        "target_version": target_version,
        "file_count": len(rows),
        "drawings": rows,
        "scan_complete": True,
        "published": False,
        "input_scope": "saved_file_only_not_unsaved_edits",
        "conversion_api": "CRxDbDatabase.saveAs(CRxDbExbVersion)",
    }
    blocked = sum(row["state"] == "blocked" for row in rows)
    if blocked:
        return {**plan, "state": "batch_blocked", "blocked_count": blocked}
    key = _fingerprint(plan)
    if preview_id is None:
        for row in rows:
            _read_unchanged(selected[row["file"]], row["source_revision"])
        return {**plan, "state": "preview", "preview_id": key}
    if preview_id != key:
        raise ValueError("Drawing set, output folder or target version changed. Preview again. No output published.")

    stage = Path(tempfile.mkdtemp(prefix=".caxa-version-convert-", dir=output.parent))
    failure: dict[str, Any] | None = None
    try:
        for row in rows:
            row["state"] = "converting"
            source_path = selected[row["file"]]
            try:
                data = _read_unchanged(source_path, row["source_revision"])
                receipt, converted = native.convert_exb_version(data, target_version)
                row["request_id"] = receipt.get("request_id")
                row["crx_state"] = receipt.get("state")
                if receipt.get("state") == "outcome_unknown":
                    row["state"] = "outcome_unknown"
                    row["next_action"] = "query_original_receipt_only"
                    failure = {"file": row["file"], "state": "outcome_unknown", "reason": receipt.get("reason")}
                    break
                if receipt.get("state") != "sheet_read" or converted is None:
                    row["state"] = "failed"
                    row["issues"].append(receipt.get("reason", "crx_conversion_failed"))
                    failure = {"file": row["file"], "state": "failed", "reason": receipt.get("reason", "crx_conversion_failed")}
                    break
                if receipt.get("conversion_target") not in (None, target_version):
                    raise ValueError("CRX conversion target receipt mismatch.")
                if receipt.get("conversion_api") not in (None, "CRxDbDatabase.saveAs(CRxDbExbVersion)"):
                    raise ValueError("CRX conversion API receipt mismatch.")
                relative = Path(row["output_file"])
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("xb") as stream:
                    stream.write(converted)
                if destination.stat().st_nlink != 1 or destination.read_bytes() != converted:
                    raise ValueError("Converted EXB readback changed before publication.")
                row.update(
                    state="converted_and_reopened",
                    output_revision=exb._revision(converted),
                    output_size=len(converted),
                    reopened_by_crx=True,
                    verified=True,
                )
            except (OSError, ValueError) as exc:
                row["state"] = "failed" if row["state"] != "outcome_unknown" else row["state"]
                row["issues"].append(str(exc)[:400])
                failure = {"file": row["file"], "state": row["state"], "reason": str(exc)[:400]}
                break
        if failure is not None:
            return {**plan, "state": "batch_failed", "failed_file": failure["file"], "failure": failure, "drawings": rows}
        if output.exists() or output.is_symlink():
            raise FileExistsError(f"Output folder appeared during conversion: {output}")
        stage.rename(output)
        return {
            **plan,
            "state": "batch_verified",
            "published": True,
            "drawings": rows,
            "converted_count": len(rows),
            "verification_scope": "official_crx_saveAs_target_version_and_reopen_per_file; source_bytes_unchanged",
        }
    finally:
        if stage.exists():
            try:
                if stage.resolve(strict=True).parent != output.parent.resolve(strict=True):
                    raise OSError("Redirected conversion staging directory")
                shutil.rmtree(stage)
            except OSError:
                # Do not touch user paths; report cleanup only through the returned receipt when possible.
                pass
