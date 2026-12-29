import hashlib
import re


_REFERENCE_FIELDS = {
    "id",
    "name",
    "description",
    "evidence",
    "scene_numbers",
}
_APPROVAL_STATUSES = frozenset({"draft", "approved", "rejected"})
_MAX_VISUAL_BIBLE_CHARACTERS = 250_000


def _stable_id(kind, name):
    digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:16]
    return f"{kind}-{digest}"


def build_visual_bible(plan):
    locations = {}
    for scene in plan.scenes:
        name = scene.location.strip()
        if not name or name == "Not explicitly stated":
            continue
        key = name.casefold()
        location = locations.setdefault(
            key,
            {
                "id": _stable_id("location", name),
                "name": name,
                "description": "",
                "evidence": [],
                "scene_numbers": [],
                "approval_status": "draft",
            },
        )
        if name.casefold() in scene.original_story_excerpt.casefold():
            location["evidence"].append(scene.original_story_excerpt[:2000])
        location["scene_numbers"].append(scene.scene_number)

    return {
        "schema_version": 1,
        "locations": list(locations.values()),
        "objects": [],
        "style": None,
    }


def validate_visual_bible(value):
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "locations",
        "objects",
        "style",
    }:
        raise ValueError(
            "Visual bible must contain schema_version, locations, objects, and style."
        )
    if value["schema_version"] != 1:
        raise ValueError("Unsupported visual-bible schema version.")

    references = {}
    total_characters = 0
    for category in ("locations", "objects"):
        items = value[category]
        if not isinstance(items, list) or len(items) > 500:
            raise ValueError(f"{category} must be a list of at most 500 references.")
        normalized = []
        seen_ids = set()
        for item in items:
            if not isinstance(item, dict) or frozenset(item) not in {
                frozenset(_REFERENCE_FIELDS),
                frozenset(_REFERENCE_FIELDS | {"approval_status"}),
            }:
                raise ValueError(
                    f"Each {category[:-1]} reference must have id, name, "
                    "description, evidence, and scene_numbers."
                )
            ref_id = item["id"]
            name = item["name"]
            description = item["description"]
            evidence = item["evidence"]
            scene_numbers = item["scene_numbers"]
            approval_status = item.get("approval_status", "draft")
            prefix = "location" if category == "locations" else "object"
            if (
                not isinstance(ref_id, str)
                or not re.fullmatch(rf"{prefix}-[a-f0-9]{{16}}", ref_id)
                or ref_id in seen_ids
            ):
                raise ValueError(f"Each {category[:-1]} needs a unique stable id.")
            if not isinstance(name, str) or not name.strip() or len(name) > 160:
                raise ValueError(f"Each {category[:-1]} needs a name up to 160 chars.")
            if not isinstance(description, str) or len(description) > 2000:
                raise ValueError(
                    f"Each {category[:-1]} description must be at most 2000 chars."
                )
            if (
                not isinstance(evidence, list)
                or len(evidence) > 20
                or not all(isinstance(item, str) and len(item) <= 2000 for item in evidence)
            ):
                raise ValueError(
                    f"Each {category[:-1]} evidence must be a list of source excerpts."
                )
            if (
                not isinstance(scene_numbers, list)
                or not all(type(number) is int and number > 0 for number in scene_numbers)
                or len(scene_numbers) != len(set(scene_numbers))
            ):
                raise ValueError(
                    f"Each {category[:-1]} needs unique positive scene numbers."
                )
            if (
                not isinstance(approval_status, str)
                or approval_status not in _APPROVAL_STATUSES
            ):
                raise ValueError(
                    f"Each {category[:-1]} needs a valid approval status."
                )
            seen_ids.add(ref_id)
            total_characters += (
                len(name)
                + len(description)
                + sum(len(item) for item in evidence)
            )
            if total_characters > _MAX_VISUAL_BIBLE_CHARACTERS:
                raise ValueError("Visual-bible text exceeds the supported size.")
            normalized.append(
                {
                    "id": ref_id,
                    "name": name.strip(),
                    "description": description,
                    "evidence": evidence,
                    "scene_numbers": scene_numbers,
                    "approval_status": approval_status,
                }
            )
        references[category] = normalized

    style = value["style"]
    if style is not None:
        if (
            not isinstance(style, dict)
            or frozenset(style)
            not in {
                frozenset({"id", "name", "description", "evidence"}),
                frozenset(
                    {"id", "name", "description", "evidence", "approval_status"}
                ),
            }
            or not isinstance(style["id"], str)
            or not re.fullmatch(r"style-[a-f0-9]{16}", style["id"])
            or not isinstance(style["name"], str)
            or not style["name"].strip()
            or len(style["name"]) > 160
            or not isinstance(style["description"], str)
            or len(style["description"]) > 2000
            or not isinstance(style["evidence"], list)
            or len(style["evidence"]) > 20
            or not all(
                isinstance(item, str) and len(item) <= 2000
                for item in style["evidence"]
            )
            or not isinstance(style.get("approval_status", "draft"), str)
            or style.get("approval_status", "draft") not in _APPROVAL_STATUSES
        ):
            raise ValueError(
                "Style must be null or a valid id, name, description, and evidence object."
            )
        total_characters += (
            len(style["name"])
            + len(style["description"])
            + sum(len(item) for item in style["evidence"])
        )
        if total_characters > _MAX_VISUAL_BIBLE_CHARACTERS:
            raise ValueError("Visual-bible text exceeds the supported size.")
        style = {
            "id": style["id"],
            "name": style["name"].strip(),
            "description": style["description"],
            "evidence": style["evidence"],
            "approval_status": style.get("approval_status", "draft"),
        }

    return {
        "schema_version": 1,
        "locations": references["locations"],
        "objects": references["objects"],
        "style": style,
    }


def compose_scene_image_prompt(
    base_prompt,
    *,
    scene_prompt,
    scene_number,
    character_references,
    visual_bible,
    scene_description="",
    source_context="",
    project_settings=None,
    scene_settings=None,
    atmosphere_cues=(),
):
    """Append only explicitly approved, scene-relevant visual references."""
    validated_bible = validate_visual_bible(visual_bible)
    project_settings = project_settings or {}
    scene_settings = scene_settings or {}
    sections = []
    seen_sections = set()

    def add_section(title, text):
        text = text.strip()
        if text and text.casefold() not in seen_sections:
            seen_sections.add(text.casefold())
            sections.append(f"{title}: {text}")

    add_section("Prompt", base_prompt)
    add_section("Scene description", scene_description)
    add_section("Source excerpt", source_context)
    add_section("Scene direction", scene_prompt)

    characters = []
    for link in character_references:
        character = getattr(link, "character", link)
        if (
            getattr(character, "approval_status", None) != "approved"
            or getattr(link, "presence_status", "confirmed") == "uncertain"
        ):
            continue
        name = getattr(character, "name", "").strip()
        description = getattr(character, "description", "").strip()
        if name:
            character_id = getattr(character, "character_id", "")
            identity = f"{character_id} ({name})" if character_id else name
            evidence = getattr(character, "description_evidence", ())
            evidence_label = (
                "source-backed profile" if evidence else "approved visual profile"
            )
            profile = f"{identity}: {description}" if description else identity
            characters.append(f"{profile} [{evidence_label}]")
    if characters:
        add_section("Approved character references", "; ".join(characters))

    visual_references = []
    for category in ("locations", "objects"):
        for reference in validated_bible[category]:
            if (
                reference["approval_status"] != "approved"
                or scene_number not in reference["scene_numbers"]
            ):
                continue
            description = reference["description"].strip()
            visual_references.append(
                f"{reference['name']}: {description}"
                if description
                else reference["name"]
            )
    if visual_references:
        add_section("Approved scene references", "; ".join(visual_references))

    style = validated_bible["style"]
    if style is not None and style["approval_status"] == "approved":
        style_text = style["name"]
        if style["description"].strip():
            style_text += f": {style['description'].strip()}"
        add_section("Approved visual style", style_text)

    project_style = project_settings.get("visual_style", "")
    add_section("Project visual style", project_style)
    for field, title in (
        ("camera_framing", "Camera framing"),
        ("camera_angle", "Camera angle"),
        ("composition", "Composition"),
        ("lighting", "Lighting"),
        ("visual_style", "Scene visual style"),
    ):
        add_section(title, scene_settings.get(field, ""))
    add_section("Source atmosphere", ", ".join(atmosphere_cues))

    return "\n\n".join(sections)
