"""Bundled skill registry.

Summaries are safe to show up front. The body is read only when the model
asks for a skill id. Ids map to fixed files inside this package. A body is
guidance, not a permission and not a script.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_SKILL_ID = re.compile(r"^[a-z0-9_-]{1,64}$")
_BODY_NAME = re.compile(r"^[a-z0-9_-]+\.md$")
_MAX_SUMMARY = 400
_MAX_BODY_BYTES = 8 * 1024
_REQUIRED_FIELDS = {"id", "version", "summary", "required_tools", "body_ref"}


class SkillError(Exception):
    def __init__(self, code: str = "invalid_skill") -> None:
        super().__init__(code)
        self.code = code
        self.safe_message = code


class SkillRegistry:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or Path(__file__).resolve().parent / "bundled_skills").resolve()
        if not self.root.is_dir() or self.root.is_symlink():
            raise SkillError("invalid_skill_registry")
        self._skills = self._load()

    def summaries(self) -> tuple[dict[str, Any], ...]:
        rows = []
        for skill in self._skills.values():
            rows.append(
                {
                    "id": skill["id"],
                    "version": skill["version"],
                    "summary": skill["summary"],
                    "required_tools": list(skill["required_tools"]),
                }
            )
        return tuple(rows)

    def load(self, skill_id: str) -> dict[str, Any]:
        if not isinstance(skill_id, str) or not _SKILL_ID.fullmatch(skill_id):
            raise SkillError("invalid_skill")
        skill = self._skills.get(skill_id)
        if skill is None:
            raise SkillError("invalid_skill")
        return {
            "id": skill["id"],
            "version": skill["version"],
            "summary": skill["summary"],
            "required_tools": list(skill["required_tools"]),
            "body": skill["body"],
        }

    def _load(self) -> dict[str, dict[str, Any]]:
        manifest_path = self.root / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise SkillError("invalid_skill_registry")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SkillError("invalid_skill_registry") from exc
        skills = manifest.get("skills") if isinstance(manifest, dict) else None
        if not isinstance(skills, list) or not skills:
            raise SkillError("invalid_skill_registry")
        loaded: dict[str, dict[str, Any]] = {}
        for entry in skills:
            if not isinstance(entry, dict) or set(entry) != _REQUIRED_FIELDS:
                raise SkillError("invalid_skill_registry")
            skill_id = entry["id"]
            version = entry["version"]
            summary = entry["summary"]
            body_ref = entry["body_ref"]
            required = entry["required_tools"]
            if not isinstance(skill_id, str) or not _SKILL_ID.fullmatch(skill_id):
                raise SkillError("invalid_skill_registry")
            if skill_id in loaded:
                raise SkillError("invalid_skill_registry")
            if not isinstance(version, str) or not version or len(version) > 32:
                raise SkillError("invalid_skill_registry")
            if not isinstance(summary, str) or not summary.strip() or len(summary) > _MAX_SUMMARY:
                raise SkillError("invalid_skill_registry")
            if not isinstance(required, list) or not required:
                raise SkillError("invalid_skill_registry")
            if not all(isinstance(item, str) and item for item in required):
                raise SkillError("invalid_skill_registry")
            body = self._read_body(body_ref)
            loaded[skill_id] = {
                "id": skill_id,
                "version": version,
                "summary": summary,
                "required_tools": tuple(required),
                "body": body,
            }
        return loaded

    def _read_body(self, body_ref: Any) -> str:
        if not isinstance(body_ref, str) or not _BODY_NAME.fullmatch(body_ref):
            raise SkillError("invalid_skill_registry")
        path = self.root / body_ref
        if path.is_symlink() or not path.is_file():
            raise SkillError("invalid_skill_registry")
        resolved = path.resolve()
        if resolved.parent != self.root:
            raise SkillError("invalid_skill_registry")
        raw = path.read_bytes()
        if len(raw) > _MAX_BODY_BYTES:
            raise SkillError("invalid_skill")
        try:
            text = raw.decode("utf-8")
        except UnicodeError as exc:
            raise SkillError("invalid_skill") from exc
        if not text.strip():
            raise SkillError("invalid_skill")
        return text
