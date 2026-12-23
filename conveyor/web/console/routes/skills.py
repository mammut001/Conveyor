"""Skills library routes for the Web Console."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any


def _get_skill_export(handler: Any, parts: list[str]) -> None:
    settings = handler._skills_settings()
    if settings is None:
        return
    slug = parts[2]
    from personal_tools import skills
    item = skills.get_skill(settings, slug)
    if item is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": f"skill '{slug}' not found"})
        return
    exported = skills.export_markdown(item).encode("utf-8")
    handler._headers(HTTPStatus.OK, "text/markdown; charset=utf-8", len(exported))
    handler.wfile.write(exported)


def _get_skill(handler: Any, parts: list[str]) -> None:
    settings = handler._skills_settings()
    if settings is None:
        return
    slug = parts[2]
    from personal_tools import skills
    item = skills.get_skill(settings, slug)
    if item is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": f"skill '{slug}' not found"})
        return
    handler._json(HTTPStatus.OK, item)


def _get_skills(handler: Any) -> None:
    settings = handler._skills_settings()
    if settings is None:
        return
    from personal_tools import skills
    items = skills.list_skills(settings, include_disabled=True)
    handler._json(HTTPStatus.OK, {"items": items, "count": len(items)})


def _post_skill(handler: Any, body: dict[str, Any]) -> None:
    settings = handler._skills_settings()
    if settings is None:
        return
    from personal_tools import skills
    try:
        if "markdown" in body:
            md_text = body.get("markdown")
            if not isinstance(md_text, str):
                handler._json(HTTPStatus.BAD_REQUEST, {"error": "markdown must be a string"})
                return
            parsed_fields = skills.parse_markdown(md_text)
            item = skills.create_skill(settings, **parsed_fields)
        else:
            name = body.get("name")
            description = body.get("description")
            skill_body = body.get("body")
            if not isinstance(name, str) or not isinstance(description, str) or not isinstance(skill_body, str):
                handler._json(HTTPStatus.BAD_REQUEST, {"error": "name, description, and body are required strings"})
                return
            slug = body.get("slug") or ""
            triggers = body.get("triggers") or ""
            enabled = body.get("enabled", True)
            if not isinstance(slug, str) or not isinstance(triggers, str) or not isinstance(enabled, bool):
                handler._json(HTTPStatus.BAD_REQUEST, {"error": "slug and triggers must be strings, enabled must be true or false"})
                return
            item = skills.create_skill(
                settings,
                name=name,
                description=description,
                body=skill_body,
                slug=slug,
                triggers=triggers,
                enabled=enabled,
            )
        handler._json(HTTPStatus.CREATED, item)
    except skills.SkillConflictError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": str(exc)})
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
    return


def _put_skill(handler: Any, parts: list[str], body: dict[str, Any]) -> None:
    settings = handler._skills_settings()
    if settings is None:
        return
    slug = parts[2]
    from personal_tools import skills
    allowed = {"name", "description", "triggers", "body", "enabled"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown or immutable fields: {', '.join(unknown)}"})
        return
    for key in ("name", "description", "triggers", "body"):
        if key in body and not isinstance(body[key], str):
            handler._json(HTTPStatus.BAD_REQUEST, {"error": f"{key} must be a string"})
            return
    if "enabled" in body and not isinstance(body["enabled"], bool):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "enabled must be true or false"})
        return
    try:
        updated = skills.update_skill(settings, slug, **body)
        handler._json(HTTPStatus.OK, updated)
    except skills.SkillNotFoundError as exc:
        handler._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
    return


def _delete_skill(handler: Any, parts: list[str]) -> None:
    settings = handler._skills_settings()
    if settings is None:
        return
    slug = parts[2]
    from personal_tools import skills
    try:
        skills.delete_skill(settings, slug)
        handler._json(HTTPStatus.OK, {"ok": True, "slug": slug})
    except skills.SkillNotFoundError:
        handler._json(HTTPStatus.NOT_FOUND, {"error": f"skill '{slug}' not found"})
    return


def handle_get(handler: Any, path: str, parts: list[str]) -> bool:
    if len(parts) == 4 and parts[:2] == ["api", "skills"] and parts[3] == "export":
        _get_skill_export(handler, parts)
        return True
    if len(parts) == 3 and parts[:2] == ["api", "skills"]:
        _get_skill(handler, parts)
        return True
    if path == "/api/skills":
        _get_skills(handler)
        return True
    return False


def handle_post(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> bool:
    if path == "/api/skills":
        _post_skill(handler, body)
        return True
    return False


def handle_put(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> bool:
    if len(parts) == 3 and parts[:2] == ["api", "skills"]:
        _put_skill(handler, parts, body)
        return True
    return False


def handle_delete(handler: Any, path: str, parts: list[str]) -> bool:
    if len(parts) == 3 and parts[:2] == ["api", "skills"]:
        _delete_skill(handler, parts)
        return True
    return False
