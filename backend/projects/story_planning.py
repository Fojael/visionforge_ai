from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import math
import re
from typing import Protocol


_SENTENCE_END = re.compile(r"[.!?]+(?:[\"”’')\]]*)?(?=\s|$)")
_STORY_BEAT_END = re.compile(r"[,;:—–]+(?:[\"”’')\]]*)?(?=\s|$)")
_WORD = re.compile(r"\S+")
_DIALOGUE = re.compile(
    r"\"[^\"\r\n]*\"|“[^”\r\n]*”|‘[^’\r\n]*’|(?<!\w)'[^'\r\n]+'(?!\w)"
)
_SPEECH_VERB = (
    "asked|asks|answered|answers|called|calls|cried|cries|exclaimed|"
    "murmured|murmurs|replied|replies|said|says|shouted|shouts|"
    "whispered|whispers|wondered"
)
_NAME = re.compile(
    r"\b[A-Z][a-z]+(?:['’-][A-Z]?[a-z]+)*(?:\s+[A-Z][a-z]+(?:['’-][A-Z]?[a-z]+)*)*\b"
)
_NAME_STOPWORDS = {
    "a",
    "after",
    "an",
    "and",
    "as",
    "at",
    "before",
    "dawn",
    "day",
    "days",
    "dusk",
    "evening",
    "but",
    "by",
    "finally",
    "he",
    "here",
    "i",
    "in",
    "it",
    "meanwhile",
    "later",
    "morning",
    "night",
    "no",
    "once",
    "next",
    "she",
    "sunrise",
    "sunset",
    "suddenly",
    "that",
    "the",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "to",
    "we",
    "when",
    "where",
    "while",
    "yes",
    "you",
}
_PRONOUN = re.compile(r"\b(?:he|him|his|she|her|hers|they|them|their)\b", re.I)
_TRANSITION = re.compile(
    r"^\s*(?:meanwhile|later|afterward|afterwards|elsewhere|back at\b|"
    r"the next (?:day|morning|evening)|years? later|hours? later)\b",
    re.I,
)
_TIME_CUE = re.compile(
    r"\b(?:at\s+)?(?P<time>dawn|sunrise|morning|noon|midday|afternoon|"
    r"sunset|dusk|evening|night|midnight|the next day|the following day|"
    r"the next morning|years later|hours later)\b",
    re.I,
)
_LOCATION_NAME = re.compile(
    r"\b(?:in|at|near|to|from|into|onto|across|through|beside|outside|inside)\s+"
    r"(?:the\s+)?(?P<place>[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})\b"
)
_ALIAS_VERB = r"(?:also\s+known\s+as|also\s+called|nicknamed|called)"
_RELATIONSHIP_WORDS = (
    "brother|sister|sibling|mother|father|parent|daughter|son|child|"
    "wife|husband|partner|friend|companion|teacher|student|captain|"
    "commander|colleague"
)
_DESCRIPTION_STOP = re.compile(
    r"\b(?:and|but|who|which|when|while|as|because|so)\b", re.I
)
_TIME_ONLY_TERMS = {
    "afternoon",
    "dawn",
    "day",
    "dusk",
    "evening",
    "midday",
    "midnight",
    "morning",
    "night",
    "noon",
    "sunrise",
    "sunset",
}
_LOCATION_TERMS = (
    "apartment",
    "beach",
    "bridge",
    "cave",
    "castle",
    "city",
    "desert",
    "forest",
    "garden",
    "house",
    "island",
    "library",
    "mountain",
    "office",
    "palace",
    "park",
    "path",
    "river",
    "room",
    "school",
    "ship",
    "station",
    "street",
    "town",
    "village",
    "woods",
)
_ATMOSPHERE_CUES = (
    "ancient",
    "bright",
    "bustling",
    "cold",
    "dark",
    "dusty",
    "eerie",
    "foggy",
    "joyful",
    "lonely",
    "misty",
    "moonlit",
    "peaceful",
    "rainy",
    "quiet",
    "stormy",
    "sunlit",
    "tense",
    "warm",
)


class StoryPlanningInputError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class LocalPlannerUnavailable(Exception):
    """Raised when an injected local planner is not available."""


class ScenePlanningBackendError(RuntimeError):
    """Raised when an available local planner fails or returns invalid data."""


@dataclass(frozen=True)
class StoryPlanningRequest:
    """Normalized text input; file importers can provide extracted text unchanged."""

    story_text: str
    scene_count: int | None = None
    target_duration_seconds: float | None = None


@dataclass(frozen=True)
class CharacterRelationship:
    character_id: str
    relationship: str
    evidence: str

    def to_dict(self):
        return {
            "character_id": self.character_id,
            "relationship": self.relationship,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class CharacterReference:
    name: str
    source_evidence: tuple[str, ...]
    character_id: str = ""
    aliases: tuple[str, ...] = ()
    descriptions: tuple[str, ...] = ()
    relationships: tuple[CharacterRelationship, ...] = ()

    def to_dict(self):
        return {
            "character_id": self.character_id,
            "name": self.name,
            "aliases": list(self.aliases),
            "descriptions": list(self.descriptions),
            "relationships": [
                relationship.to_dict() for relationship in self.relationships
            ],
            "source_evidence": list(self.source_evidence),
        }


@dataclass(frozen=True)
class DialogueAttribution:
    dialogue: str
    speaker_character_id: str | None
    speaker_name: str | None
    attribution: str
    candidate_character_ids: tuple[str, ...] = ()

    def to_dict(self):
        return {
            "dialogue": self.dialogue,
            "speaker_character_id": self.speaker_character_id,
            "speaker_name": self.speaker_name,
            "attribution": self.attribution,
            "candidate_character_ids": list(self.candidate_character_ids),
        }


@dataclass(frozen=True)
class PlannedScene:
    scene_number: int
    title: str
    original_story_excerpt: str
    scene_description: str
    characters_present: tuple[str, ...]
    location: str
    visual_setting_and_atmosphere: str
    suggested_narration: str
    dialogue: tuple[str, ...]
    image_generation_prompt: str
    planned_duration_seconds: Decimal
    character_ids: tuple[str, ...] = ()
    continuity_character_ids: tuple[str, ...] = ()
    dialogue_attributions: tuple[DialogueAttribution, ...] = ()
    transition_from_previous: str = "start"
    time_context: str = "Not explicitly stated"
    location_source: str = "unknown"
    atmosphere_cues: tuple[str, ...] = ()
    character_attribution_uncertain: bool = False

    def to_dict(self):
        return {
            "scene_number": self.scene_number,
            "title": self.title,
            "original_story_excerpt": self.original_story_excerpt,
            "scene_description": self.scene_description,
            "characters_present": list(self.characters_present),
            "character_ids": list(self.character_ids),
            "continuity_character_ids": list(self.continuity_character_ids),
            "character_attribution_uncertain": self.character_attribution_uncertain,
            "location": self.location,
            "location_source": self.location_source,
            "time_context": self.time_context,
            "transition_from_previous": self.transition_from_previous,
            "atmosphere_cues": list(self.atmosphere_cues),
            "visual_setting_and_atmosphere": self.visual_setting_and_atmosphere,
            "suggested_narration": self.suggested_narration,
            "dialogue": list(self.dialogue),
            "dialogue_attributions": [
                attribution.to_dict()
                for attribution in self.dialogue_attributions
            ],
            "image_generation_prompt": self.image_generation_prompt,
            "planned_duration_seconds": float(self.planned_duration_seconds),
        }


@dataclass(frozen=True)
class StoryPlan:
    story_text: str
    scene_count: int
    target_duration_seconds: Decimal
    planning_method: str
    character_references: tuple[CharacterReference, ...]
    scenes: tuple[PlannedScene, ...]
    fallback_reason: str | None = None

    def to_dict(self):
        return {
            "schema_version": 1,
            "scene_count": self.scene_count,
            "target_duration_seconds": float(self.target_duration_seconds),
            "planning_method": self.planning_method,
            "fallback_reason": self.fallback_reason,
            "character_references": [
                character.to_dict() for character in self.character_references
            ],
            "scenes": [scene.to_dict() for scene in self.scenes],
        }


class LocalScenePlanner(Protocol):
    def is_available(self) -> bool: ...

    def plan_story(self, request: StoryPlanningRequest) -> StoryPlan: ...


def plan_story_to_scenes(
    story_text: str,
    *,
    scene_count: int | None = None,
    target_duration_seconds: int | float | Decimal | None = None,
    local_planner: LocalScenePlanner | None = None,
) -> StoryPlan:
    request = _validate_request(
        story_text,
        scene_count=scene_count,
        target_duration_seconds=target_duration_seconds,
    )
    if local_planner is not None:
        try:
            available = local_planner.is_available()
        except LocalPlannerUnavailable:
            available = False
        except Exception as exc:
            raise ScenePlanningBackendError(
                "The local scene planner availability check failed."
            ) from exc

        if available is True:
            try:
                plan = local_planner.plan_story(request)
            except LocalPlannerUnavailable:
                return _plan_deterministically(
                    request,
                    fallback_reason="local_planner_unavailable",
                )
            except Exception as exc:
                raise ScenePlanningBackendError(
                    "The local scene planner failed."
                ) from exc
            try:
                _validate_local_plan(plan, request)
            except ScenePlanningBackendError:
                return _plan_deterministically(
                    request,
                    fallback_reason="invalid_local_output",
                )
            return plan

    if local_planner is not None:
        return _plan_deterministically(
            request,
            fallback_reason="local_planner_unavailable",
        )
    return _plan_deterministically(request)


def _validate_request(
    story_text: str,
    *,
    scene_count: int | None,
    target_duration_seconds: int | float | Decimal | None,
) -> StoryPlanningRequest:
    if not isinstance(story_text, str) or not story_text.strip():
        raise StoryPlanningInputError("story_text", "Story text must not be empty.")
    if scene_count is not None and (
        type(scene_count) is not int or scene_count < 1
    ):
        raise StoryPlanningInputError(
            "scene_count",
            "Scene count must be a positive integer.",
        )
    if target_duration_seconds is not None:
        if (
            isinstance(target_duration_seconds, bool)
            or not isinstance(target_duration_seconds, (int, float, Decimal))
        ):
            raise StoryPlanningInputError(
                "target_duration_seconds",
                "Target duration must be a positive finite number of seconds.",
            )
        try:
            target_duration_seconds = float(target_duration_seconds)
        except (OverflowError, TypeError, ValueError) as exc:
            raise StoryPlanningInputError(
                "target_duration_seconds",
                "Target duration must be a positive finite number of seconds.",
            ) from exc
        if not math.isfinite(target_duration_seconds) or target_duration_seconds <= 0:
            raise StoryPlanningInputError(
                "target_duration_seconds",
                "Target duration must be a positive finite number of seconds.",
            )

    word_count = len(_WORD.findall(story_text))
    if scene_count is not None and scene_count > word_count:
        raise StoryPlanningInputError(
            "scene_count",
            "Scene count cannot exceed the number of words in the story.",
        )
    return StoryPlanningRequest(
        story_text=story_text,
        scene_count=scene_count,
        target_duration_seconds=target_duration_seconds,
    )


def _sentence_spans(story_text):
    spans = []
    dialogue_spans = [
        (match.start(), match.end())
        for match in _DIALOGUE.finditer(story_text)
    ]
    start = 0
    dialogue_index = 0
    for match in _SENTENCE_END.finditer(story_text):
        while (
            dialogue_index < len(dialogue_spans)
            and dialogue_spans[dialogue_index][1] <= match.start()
        ):
            dialogue_index += 1
        if (
            dialogue_index < len(dialogue_spans)
            and dialogue_spans[dialogue_index][0] <= match.start()
            < dialogue_spans[dialogue_index][1]
        ):
            continue
        end = match.end()
        if story_text[start:end].strip():
            spans.append((start, end))
        start = end
    if story_text[start:].strip():
        spans.append((start, len(story_text)))
    if not spans:
        spans.append((0, len(story_text)))
    else:
        spans[-1] = (spans[-1][0], len(story_text))
    return spans


def _natural_scene_spans(story_text):
    sentence_spans = _sentence_spans(story_text)
    if len(sentence_spans) < 2:
        return sentence_spans

    scene_starts = [sentence_spans[0][0]]
    first_excerpt = story_text[sentence_spans[0][0]:sentence_spans[0][1]]
    previous_location = _location_from_excerpt(first_excerpt)
    previous_time = _time_from_excerpt(first_excerpt)
    previous_end = sentence_spans[0][1]

    for start, end in sentence_spans[1:]:
        excerpt = story_text[start:end]
        location = _location_from_excerpt(excerpt)
        time_context = _time_from_excerpt(excerpt)
        first_content = start + len(excerpt) - len(excerpt.lstrip())
        paragraph_break = re.search(
            r"(?:\r?\n)[ \t]*(?:\r?\n)+",
            story_text[previous_end:first_content],
        )
        location_changed = (
            location is not None
            and previous_location is not None
            and location.casefold() != previous_location.casefold()
        )
        time_changed = (
            time_context is not None
            and previous_time is not None
            and time_context.casefold() != previous_time.casefold()
        )
        if paragraph_break or _TRANSITION.match(excerpt) or location_changed or time_changed:
            scene_starts.append(start)
        if location is not None:
            previous_location = location
        if time_context is not None:
            previous_time = time_context
        previous_end = end

    return [
        (start, scene_starts[index + 1] if index + 1 < len(scene_starts) else len(story_text))
        for index, start in enumerate(scene_starts)
    ]


def _story_beat_spans(story_text):
    boundaries = sorted(
        [match.end() for match in _SENTENCE_END.finditer(story_text)]
        + [match.end() for match in _STORY_BEAT_END.finditer(story_text)]
    )
    spans = []
    start = 0
    for end in boundaries:
        if story_text[start:end].strip():
            spans.append((start, end))
        start = end
    if story_text[start:].strip():
        spans.append((start, len(story_text)))
    if not spans:
        spans.append((0, len(story_text)))
    else:
        spans[-1] = (spans[-1][0], len(story_text))
    return spans


def _paragraph_spans(story_text):
    separators = list(re.finditer(r"(?:\r?\n)[ \t]*(?:\r?\n)+", story_text))
    spans = []
    start = 0
    for separator in separators:
        spans.append((start, separator.end()))
        start = separator.end()
    spans.append((start, len(story_text)))

    nonempty = [index for index, (left, right) in enumerate(spans) if story_text[left:right].strip()]
    if not nonempty:
        return [(0, len(story_text))]
    first, last = nonempty[0], nonempty[-1]
    spans[first] = (0, spans[first][1])
    spans[last] = (spans[last][0], len(story_text))
    return [span for index, span in enumerate(spans) if first <= index <= last]


def _group_spans(story_text, spans, count):
    if count > len(spans):
        raise StoryPlanningInputError(
            "scene_count",
            "The requested scene count cannot be represented by this story.",
        )

    weights = [
        max(1, len(_WORD.findall(story_text[start:end])))
        for start, end in spans
    ]
    remaining_weight = sum(weights)
    span_index = 0
    groups = []
    for group_index in range(count):
        groups_left = count - group_index
        last_start = len(spans) - (groups_left - 1)
        if groups_left == 1:
            end_index = len(spans)
        else:
            target_weight = remaining_weight / groups_left
            end_index = span_index
            group_weight = 0
            while end_index < last_start:
                group_weight += weights[end_index]
                end_index += 1
                if group_weight >= target_weight:
                    break
            end_index = max(end_index, span_index + 1)

        groups.append((spans[span_index][0], spans[end_index - 1][1]))
        remaining_weight -= sum(weights[span_index:end_index])
        span_index = end_index
    return groups


def _select_scene_spans(request):
    sentence_spans = _sentence_spans(request.story_text)
    if request.scene_count is None:
        natural_spans = _natural_scene_spans(request.story_text)
        return len(natural_spans), natural_spans

    count = request.scene_count
    if count <= len(sentence_spans):
        return count, _group_spans(request.story_text, sentence_spans, count)
    beat_spans = _story_beat_spans(request.story_text)
    if count > len(beat_spans):
        beat_spans = _paragraph_spans(request.story_text)
    if count > len(beat_spans):
        raise StoryPlanningInputError(
            "scene_count",
            "The requested scene count exceeds the story's coherent sentence and clause boundaries.",
        )
    return count, _group_spans(request.story_text, beat_spans, count)


def _stable_character_id(name):
    normalized_name = " ".join(name.casefold().split())
    digest = hashlib.sha256(normalized_name.encode("utf-8")).hexdigest()[:16]
    return f"character-{digest}"


def _location_from_excerpt(excerpt):
    terms = "|".join(sorted(_LOCATION_TERMS, key=len, reverse=True))
    pattern = re.compile(
        rf"\b(?:in|at|near|inside|outside|on|under|beside|within|entered|crossed)\s+"
        rf"(?P<location>(?:(?:the|a|an)\s+)?(?:[\w'-]+\s+){{0,3}}(?:{terms}))\b",
        re.I,
    )
    match = pattern.search(excerpt)
    if match is not None:
        return re.sub(r"\s+", " ", match.group("location")).strip()

    named_location = _LOCATION_NAME.search(excerpt)
    if named_location is None:
        return None
    location = named_location.group("place").strip()
    if location.casefold() in _TIME_ONLY_TERMS:
        return None
    return location


def _time_from_excerpt(excerpt):
    match = _TIME_CUE.search(excerpt)
    return re.sub(r"\s+", " ", match.group(0)).strip() if match else None


def _atmosphere_from_excerpt(excerpt):
    lower_excerpt = excerpt.casefold()
    return tuple(
        cue
        for cue in _ATMOSPHERE_CUES
        if re.search(rf"\b{re.escape(cue)}\b", lower_excerpt)
    )


def _setting_and_atmosphere(
    location,
    location_source,
    time_context,
    atmosphere_cues,
    atmosphere_carried,
):
    if location is None:
        location_text = "No explicit location is identified."
    else:
        origin = "carried forward" if location_source == "carried_forward" else "explicit"
        location_text = f"Location ({origin}): {location}."

    time_text = (
        f"Time context: {time_context}."
        if time_context != "Not explicitly stated"
        else "Time context is not explicit."
    )
    if atmosphere_cues:
        cue_label = "Carried-forward" if atmosphere_carried else "Explicit"
        atmosphere_text = f"{cue_label} atmosphere cues: {', '.join(atmosphere_cues)}."
    else:
        atmosphere_text = "Atmosphere is not explicit; avoid adding unsupported details."
    return f"{location_text} {time_text} {atmosphere_text}"


def _extract_character_references(story_text, sentence_spans):
    profiles = {}
    for start, end in sentence_spans:
        sentence = story_text[start:end]
        prose_sentence = _DIALOGUE.sub(
            lambda match: " " * len(match.group(0)),
            sentence,
        )
        location_spans = [
            (match.start("place"), match.end("place"))
            for match in _LOCATION_NAME.finditer(sentence)
        ]
        for match in _NAME.finditer(prose_sentence):
            name = match.group(0).strip()
            name = re.sub(r"['’]s$", "", name, flags=re.I)
            name_key = name.casefold()
            if (
                name.split()[0].casefold() in _NAME_STOPWORDS
                or name.split()[-1].casefold() in _LOCATION_TERMS
                or name_key in _LOCATION_TERMS
                or name_key in _ATMOSPHERE_CUES
                or name_key in _TIME_ONLY_TERMS
                or any(
                    left < match.end() and match.start() < right
                    for left, right in location_spans
                )
            ):
                continue
            profile = profiles.setdefault(
                name_key,
                {"name": name, "sentences": []},
            )
            if sentence.strip() not in profile["sentences"]:
                profile["sentences"].append(sentence.strip())

    alias_pairs = []
    for profile in profiles.values():
        alias_pattern = re.compile(
            rf"\b{re.escape(profile['name'])}\b\s*,?\s*{_ALIAS_VERB}\s+"
            rf"[\"“‘]?(?P<alias>[A-Z][a-z]+(?:['’-][A-Z]?[a-z]+)*)"
            rf"[\"”’]?",
            re.I,
        )
        for match in alias_pattern.finditer(story_text):
            alias_pairs.append((profile["name"], match.group("alias")))

    alias_keys = {
        alias.casefold()
        for _canonical, alias in alias_pairs
    }
    canonical_profiles = {
        key: profile
        for key, profile in profiles.items()
        if key not in alias_keys
    }
    aliases_by_key = {key: [] for key in canonical_profiles}
    alias_owners = {}
    for canonical, alias in alias_pairs:
        canonical_key = canonical.casefold()
        if canonical_key not in canonical_profiles:
            continue
        aliases_by_key[canonical_key].append(alias)
        alias_owners.setdefault(alias.casefold(), set()).add(canonical_key)
    alias_owners = {
        alias: next(iter(owners))
        for alias, owners in alias_owners.items()
        if len(owners) == 1 and alias not in canonical_profiles
    }

    name_owners = {key: key for key in canonical_profiles}
    name_owners.update(alias_owners)
    character_ids = {
        key: _stable_character_id(profile["name"])
        for key, profile in canonical_profiles.items()
    }

    references = []
    person_expression = "|".join(
        re.escape(name)
        for name in sorted(name_owners, key=len, reverse=True)
    )
    for key, profile in canonical_profiles.items():
        evidence = list(profile["sentences"])
        descriptions = _extract_descriptions(story_text, profile["name"])
        relationships = []
        relationship_pattern = re.compile(
            rf"\b{re.escape(profile['name'])}\b(?:'s|’s)\s+"
            rf"(?P<relationship>(?:older|younger|twin)\s+)?"
            rf"(?P<kind>{_RELATIONSHIP_WORDS})\s+"
            rf"(?P<related>[A-Z][a-z]+(?:['’-][A-Z]?[a-z]+)*)",
            re.I,
        )
        for match in relationship_pattern.finditer(story_text):
            related_key = name_owners.get(match.group("related").casefold())
            if related_key is None or related_key == key:
                continue
            kind = " ".join(
                part
                for part in (
                    match.group("relationship"),
                    match.group("kind"),
                )
                if part
            ).casefold()
            relationships.append(
                CharacterRelationship(
                    character_id=character_ids[related_key],
                    relationship=kind,
                    evidence=match.group(0),
                )
            )
        reverse_relationship_pattern = re.compile(
            rf"(?P<related>{person_expression})\s+(?:is|was)\s+"
            rf"{re.escape(profile['name'])}(?:'s|’s)\s+"
            rf"(?P<kind>{_RELATIONSHIP_WORDS})\b",
            re.I,
        )
        for match in reverse_relationship_pattern.finditer(story_text):
            related_key = name_owners.get(match.group("related").casefold())
            if related_key is None or related_key == key:
                continue
            relationships.append(
                CharacterRelationship(
                    character_id=character_ids[related_key],
                    relationship=match.group("kind").casefold(),
                    evidence=match.group(0),
                )
            )
        relationships = list(
            {
                (item.character_id, item.relationship, item.evidence): item
                for item in relationships
            }.values()
        )

        references.append(
            CharacterReference(
                name=profile["name"],
                source_evidence=tuple(evidence),
                character_id=character_ids[key],
                aliases=tuple(dict.fromkeys(aliases_by_key[key])),
                descriptions=descriptions,
                relationships=tuple(relationships),
            )
        )
    return tuple(references)


def _extract_descriptions(story_text, name):
    name_pattern = re.escape(name)
    patterns = (
        re.compile(
            rf"\b{name_pattern}\b,\s+(?P<description>(?:an?\s+)?[^,.;!?]{{2,80}})",
            re.I,
        ),
        re.compile(
            rf"\b{name_pattern}\b"
            rf"(?:\s*,?\s*{_ALIAS_VERB}\s+[^,.;!?]+)?\s*,?\s+"
            rf"(?:is|was|became)\s+"
            rf"(?P<description>(?:an?\s+)?[^,.;!?]{{2,80}})",
            re.I,
        ),
    )
    descriptions = []
    for pattern in patterns:
        for match in pattern.finditer(story_text):
            description = match.group("description").strip()
            if re.match(_ALIAS_VERB, description, re.I):
                continue
            stop = _DESCRIPTION_STOP.search(description)
            if stop:
                description = description[:stop.start()].rstrip()
            if description and description.casefold() not in {
                "there",
                "here",
                "then",
                "ready",
            }:
                descriptions.append(description)
    return tuple(dict.fromkeys(descriptions))


def _character_ids_in_excerpt(excerpt, character_references):
    mentions = []
    for character in character_references:
        for variant in (character.name, *character.aliases):
            pattern = re.compile(
                rf"(?<!\w){re.escape(variant)}(?!\w)",
                re.I,
            )
            match = pattern.search(excerpt)
            if match:
                mentions.append((match.start(), character))
    result = []
    for _position, character in sorted(mentions, key=lambda mention: mention[0]):
        if character.character_id not in {
            existing.character_id for existing in result
        }:
            result.append(character)
    return tuple(result)


def _dialogue_attributions(excerpt, character_references, uncertain_candidates):
    variants = []
    character_by_name = {}
    for character in character_references:
        for variant in (character.name, *character.aliases):
            variants.append(variant)
            character_by_name[variant.casefold()] = character
    variants.sort(key=len, reverse=True)
    if variants:
        speaker_expression = "(?:" + "|".join(re.escape(name) for name in variants) + ")"
        named_before = re.compile(
            rf"(?P<speaker>{speaker_expression})\s+"
            rf"(?:{_SPEECH_VERB})\b[^,;.!?]*[,;:—-]?\s*$",
            re.I,
        )
        named_after = re.compile(
            rf"^\s*[,—-]?\s*(?P<speaker>{speaker_expression})\s+"
            rf"(?:{_SPEECH_VERB})\b",
            re.I,
        )
        verb_before_name = re.compile(
            rf"^\s*(?:{_SPEECH_VERB})\s+(?P<speaker>{speaker_expression})\b",
            re.I,
        )
    else:
        named_before = named_after = verb_before_name = None

    matches = list(_DIALOGUE.finditer(excerpt))
    attributions = []
    previous_end = 0
    for index, match in enumerate(matches):
        following_end = matches[index + 1].start() if index + 1 < len(matches) else len(excerpt)
        preceding = excerpt[previous_end:match.start()]
        following = excerpt[match.end():following_end]
        named_match = (
            named_before.search(preceding) if named_before is not None else None
        )
        if named_match is None and named_after is not None:
            named_match = named_after.search(following)
        if named_match is None and verb_before_name is not None:
            named_match = verb_before_name.search(following)

        if named_match is not None:
            speaker_name = named_match.group("speaker")
            character = character_by_name.get(speaker_name.casefold())
            if character is not None:
                attributions.append(
                    DialogueAttribution(
                        dialogue=match.group(0),
                        speaker_character_id=character.character_id,
                        speaker_name=character.name,
                        attribution="explicit",
                    )
                )
                previous_end = match.end()
                continue

        context = f"{preceding[-100:]} {following[:100]}"
        has_speech_marker = re.search(
            rf"\b(?:{_SPEECH_VERB})\b",
            context,
            re.I,
        )
        has_unresolved_subject = re.search(
            rf"\b(?:I|he|him|his|she|her|hers|they|them|their|you)\s+"
            rf"(?:{_SPEECH_VERB})\b",
            context,
            re.I,
        )
        attributions.append(
            DialogueAttribution(
                dialogue=match.group(0),
                speaker_character_id=None,
                speaker_name=None,
                attribution=(
                    "uncertain"
                    if has_speech_marker or has_unresolved_subject
                    else "unattributed"
                ),
                candidate_character_ids=(
                    uncertain_candidates
                    if has_speech_marker or has_unresolved_subject
                    else ()
                ),
            )
        )
        previous_end = match.end()
    return tuple(attributions)


def _scene_transition(excerpt, previous_location, current_location, previous_time, current_time, scene_number):
    if scene_number == 1:
        return "start"
    location_changed = (
        previous_location is not None
        and current_location is not None
        and previous_location.casefold() != current_location.casefold()
    )
    time_changed = (
        previous_time is not None
        and current_time is not None
        and previous_time.casefold() != current_time.casefold()
    )
    if location_changed and time_changed:
        return "time_and_location_shift"
    if location_changed:
        return "location_shift"
    if time_changed:
        return "time_shift"
    if _TRANSITION.match(excerpt):
        return "narrative_transition"
    return "continuation"


def _scene_complexity_weight(excerpt, character_count, dialogue_count):
    words = len(_WORD.findall(excerpt))
    actions = len(
        re.findall(
            r"\b(?:arrived|climbed|crossed|entered|escaped|fought|found|"
            r"left|opened|ran|reached|returned|said|searched|spoke|"
            r"traveled|turned|walked|whispered)\b",
            excerpt,
            re.I,
        )
    )
    explicit_details = len(_atmosphere_from_excerpt(excerpt))
    return max(1, words + actions * 2 + dialogue_count * 4 + character_count * 2 + explicit_details)


def _title_from_excerpt(excerpt, scene_number):
    words = _WORD.findall(excerpt.strip())
    if not words:
        return f"Scene {scene_number}"
    title = " ".join(words[:7]).strip(" \t\r\n\"'“”‘’.,!?;:")
    if len(words) > 7:
        title = f"{title}..."
    return title or f"Scene {scene_number}"


def _plan_deterministically(request, *, fallback_reason=None):
    count, group_ranges = _select_scene_spans(request)
    sentence_spans = _sentence_spans(request.story_text)
    characters = _extract_character_references(request.story_text, sentence_spans)
    total_words = max(1, len(_WORD.findall(request.story_text)))
    if request.target_duration_seconds is None:
        total_duration = Decimal(str(max(total_words / 2.5, 1.0)))
    else:
        total_duration = Decimal(str(request.target_duration_seconds))

    scene_values = []
    previous_character_ids = ()
    previous_location = None
    previous_time = None
    previous_atmosphere = ()
    previous_location_context = None
    previous_time_context = "Not explicitly stated"

    duration_assigned = Decimal("0")
    for index, (start, end) in enumerate(group_ranges):
        excerpt = request.story_text[start:end]
        normalized_excerpt = excerpt.strip()
        explicit_characters = _character_ids_in_excerpt(normalized_excerpt, characters)
        explicit_character_ids = tuple(
            character.character_id for character in explicit_characters
        )
        continuity_character_ids = tuple(
            character_id
            for character_id in previous_character_ids
            if character_id not in explicit_character_ids
        )
        prose_excerpt = _DIALOGUE.sub(" ", normalized_excerpt)
        has_unresolved_pronoun = (
            not explicit_characters and bool(_PRONOUN.search(prose_excerpt))
        )
        uncertain_candidates = (
            previous_character_ids if has_unresolved_pronoun else ()
        )

        speaker_candidates = tuple(
            dict.fromkeys((*previous_character_ids, *explicit_character_ids))
        )
        dialogue_attributions = _dialogue_attributions(
            normalized_excerpt,
            characters,
            speaker_candidates,
        )
        dialogue = tuple(item.dialogue for item in dialogue_attributions)
        uncertain_dialogue_candidates = tuple(
            dict.fromkeys(
                candidate
                for item in dialogue_attributions
                if item.attribution == "uncertain"
                for candidate in item.candidate_character_ids
            )
        )
        attribution_uncertain = (
            has_unresolved_pronoun
            or any(item.attribution == "uncertain" for item in dialogue_attributions)
        )
        narration = _DIALOGUE.sub("", normalized_excerpt)
        narration = re.sub(r"\s+", " ", narration).strip()
        description = narration or normalized_excerpt
        explicit_location = _location_from_excerpt(normalized_excerpt)
        explicit_time = _time_from_excerpt(normalized_excerpt)
        explicit_atmosphere = _atmosphere_from_excerpt(normalized_excerpt)
        scene_number = index + 1
        transition = _scene_transition(
            normalized_excerpt,
            previous_location,
            explicit_location,
            previous_time,
            explicit_time,
            scene_number,
        )
        transition_resets_context = bool(
            re.match(r"^\s*(?:elsewhere|meanwhile|back at)\b", normalized_excerpt, re.I)
        )
        location = explicit_location
        location_source = "explicit" if explicit_location else "unknown"
        if location is None and previous_location_context and not transition_resets_context:
            location = previous_location_context
            location_source = "carried_forward"

        time_context = explicit_time or "Not explicitly stated"
        if (
            explicit_time is None
            and previous_time_context != "Not explicitly stated"
            and not _TRANSITION.match(normalized_excerpt)
            and not transition_resets_context
        ):
            time_context = previous_time_context

        atmosphere_carried = False
        atmosphere_cues = explicit_atmosphere
        if (
            not atmosphere_cues
            and previous_atmosphere
            and transition == "continuation"
        ):
            atmosphere_cues = previous_atmosphere
            atmosphere_carried = True
        setting = _setting_and_atmosphere(
            location,
            location_source,
            time_context,
            atmosphere_cues,
            atmosphere_carried,
        )

        if explicit_location is not None:
            previous_location_context = explicit_location
        elif transition_resets_context:
            previous_location_context = None
        if explicit_time is not None:
            previous_time_context = explicit_time
        elif _TRANSITION.match(normalized_excerpt):
            previous_time_context = "Not explicitly stated"
        if explicit_atmosphere:
            previous_atmosphere = explicit_atmosphere
        elif transition != "continuation":
            previous_atmosphere = ()

        scene_number = index + 1
        character_names = tuple(character.name for character in explicit_characters)
        character_details = "; ".join(
            f"{character.name}"
            f"{' (' + ', '.join(character.descriptions) + ')' if character.descriptions else ''}"
            f"{'; also known as ' + ', '.join(character.aliases) if character.aliases else ''}"
            for character in explicit_characters
        )
        uncertain_note = ""
        prompt_candidates = tuple(
            dict.fromkeys((*uncertain_candidates, *uncertain_dialogue_candidates))
        )
        if prompt_candidates:
            candidate_names = [
                character.name
                for character in characters
                if character.character_id in prompt_candidates
            ]
            uncertain_note = (
                " Pronouns are unresolved; possible continuity candidates are "
                f"{', '.join(candidate_names)}. Do not assume they are present."
            )
        prompt = (
            "Create a faithful illustration of this story moment; do not add "
            "events, characters, or visual details unsupported by the source. "
            f"Story excerpt: {normalized_excerpt} "
            f"Explicitly identified characters: {character_details or 'none'}. "
            f"Transition: {transition}. {setting}{uncertain_note}"
        )

        scene_values.append(
            {
                "scene_number": scene_number,
                "title": _title_from_excerpt(normalized_excerpt, scene_number),
                "original_story_excerpt": excerpt,
                "scene_description": description,
                "characters_present": character_names,
                "character_ids": explicit_character_ids,
                "continuity_character_ids": continuity_character_ids,
                "character_attribution_uncertain": attribution_uncertain,
                "location": location or "Not explicitly stated",
                "location_source": location_source,
                "time_context": time_context,
                "transition_from_previous": transition,
                "atmosphere_cues": atmosphere_cues,
                "visual_setting_and_atmosphere": setting,
                "suggested_narration": narration,
                "dialogue": dialogue,
                "dialogue_attributions": dialogue_attributions,
                "image_generation_prompt": prompt,
                "_complexity_weight": _scene_complexity_weight(
                    normalized_excerpt,
                    len(explicit_characters),
                    len(dialogue),
                ),
            }
        )
        if explicit_character_ids:
            previous_character_ids = explicit_character_ids
        previous_location = explicit_location or previous_location
        previous_time = explicit_time or previous_time

    total_complexity = sum(scene["_complexity_weight"] for scene in scene_values)
    scenes = []
    for index, values in enumerate(scene_values):
        complexity_weight = values.pop("_complexity_weight")
        if index == len(scene_values) - 1:
            duration = total_duration - duration_assigned
        else:
            duration = (
                total_duration
                * Decimal(complexity_weight)
                / Decimal(total_complexity)
            )
            duration_assigned += duration
        scenes.append(
            PlannedScene(
                **values,
                planned_duration_seconds=duration,
            )
        )

    return StoryPlan(
        story_text=request.story_text,
        scene_count=count,
        target_duration_seconds=total_duration,
        planning_method="deterministic",
        character_references=characters,
        scenes=tuple(scenes),
        fallback_reason=fallback_reason,
    )


def _validate_local_plan(plan, request):
    if not isinstance(plan, StoryPlan):
        raise ScenePlanningBackendError(
            "The local scene planner returned an unsupported result."
        )
    if (
        not isinstance(plan.story_text, str)
        or not isinstance(plan.scenes, tuple)
        or not isinstance(plan.character_references, tuple)
        or (
            plan.fallback_reason is not None
            and not isinstance(plan.fallback_reason, str)
        )
        or any(
            not isinstance(character, CharacterReference)
            or not isinstance(character.character_id, str)
            or not isinstance(character.name, str)
            or not isinstance(character.source_evidence, tuple)
            or not all(isinstance(item, str) for item in character.source_evidence)
            or not isinstance(character.aliases, tuple)
            or not all(isinstance(item, str) for item in character.aliases)
            or not isinstance(character.descriptions, tuple)
            or not all(isinstance(item, str) for item in character.descriptions)
            or not isinstance(character.relationships, tuple)
            or any(
                not isinstance(relationship, CharacterRelationship)
                for relationship in character.relationships
            )
            for character in plan.character_references
        )
        or any(not isinstance(scene, PlannedScene) for scene in plan.scenes)
    ):
        raise ScenePlanningBackendError(
            "The local scene planner returned an unsupported scene schema."
        )
    if (
        type(plan.scene_count) is not int
        or not isinstance(plan.planning_method, str)
        or not plan.planning_method.strip()
        or any(
            type(scene.scene_number) is not int
            or not isinstance(scene.title, str)
            or not scene.title.strip()
            or not isinstance(scene.original_story_excerpt, str)
            or not isinstance(scene.scene_description, str)
            or not scene.scene_description.strip()
            or not isinstance(scene.location, str)
            or not isinstance(scene.visual_setting_and_atmosphere, str)
            or not isinstance(scene.suggested_narration, str)
            or not isinstance(scene.image_generation_prompt, str)
            or not scene.image_generation_prompt.strip()
            or not isinstance(scene.characters_present, tuple)
            or not all(
                isinstance(character, str)
                for character in scene.characters_present
            )
            or not isinstance(scene.dialogue, tuple)
            or not all(isinstance(line, str) for line in scene.dialogue)
            or not isinstance(scene.character_ids, tuple)
            or not all(isinstance(item, str) for item in scene.character_ids)
            or not isinstance(scene.continuity_character_ids, tuple)
            or not all(
                isinstance(item, str)
                for item in scene.continuity_character_ids
            )
            or not isinstance(scene.dialogue_attributions, tuple)
            or any(
                not isinstance(item, DialogueAttribution)
                or not isinstance(item.dialogue, str)
                or item.attribution not in {"explicit", "uncertain", "unattributed"}
                or (
                    item.speaker_character_id is not None
                    and not isinstance(item.speaker_character_id, str)
                )
                or (
                    item.speaker_name is not None
                    and not isinstance(item.speaker_name, str)
                )
                or not isinstance(item.candidate_character_ids, tuple)
                or not all(
                    isinstance(candidate, str)
                    for candidate in item.candidate_character_ids
                )
                for item in scene.dialogue_attributions
            )
            or not isinstance(scene.transition_from_previous, str)
            or scene.transition_from_previous
            not in {
                "start",
                "continuation",
                "narrative_transition",
                "time_shift",
                "location_shift",
                "time_and_location_shift",
            }
            or not isinstance(scene.time_context, str)
            or not isinstance(scene.location_source, str)
            or scene.location_source not in {"explicit", "carried_forward", "unknown"}
            or not isinstance(scene.atmosphere_cues, tuple)
            or not all(isinstance(item, str) for item in scene.atmosphere_cues)
            or type(scene.character_attribution_uncertain) is not bool
            for scene in plan.scenes
        )
    ):
        raise ScenePlanningBackendError(
            "The local scene planner returned invalid scene fields."
        )
    try:
        scene_durations = [
            Decimal(str(scene.planned_duration_seconds))
            for scene in plan.scenes
        ]
        total_duration = Decimal(str(plan.target_duration_seconds))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ScenePlanningBackendError(
            "The local scene planner returned invalid duration values."
        ) from exc

    if (
        not total_duration.is_finite()
        or total_duration <= 0
        or any(
            not duration.is_finite() or duration <= 0
            for duration in scene_durations
        )
    ):
        raise ScenePlanningBackendError(
            "The local scene planner returned invalid duration values."
        )
    characters_by_id = {
        character.character_id: character
        for character in plan.character_references
    }
    if (
        len(characters_by_id) != len(plan.character_references)
        or any(
            not character.name.strip()
            or character.character_id != _stable_character_id(character.name)
            or any(not item.strip() for item in character.aliases)
            or any(not item.strip() for item in character.descriptions)
            or any(
                not isinstance(relationship.relationship, str)
                or not relationship.relationship.strip()
                or not isinstance(relationship.evidence, str)
                or relationship.character_id not in characters_by_id
                for relationship in character.relationships
            )
            for character in plan.character_references
        )
    ):
        raise ScenePlanningBackendError(
            "The local scene planner returned an invalid character registry."
        )
    character_names = {
        character.character_id: character.name
        for character in plan.character_references
    }
    if any(
        any(character_id not in characters_by_id for character_id in scene.character_ids)
        or len(set(scene.character_ids)) != len(scene.character_ids)
        or tuple(character_names[item] for item in scene.character_ids)
        != scene.characters_present
        or any(
            character_id not in characters_by_id
            for character_id in scene.continuity_character_ids
        )
        or tuple(item.dialogue for item in scene.dialogue_attributions)
        != scene.dialogue
        or any(
            item.speaker_character_id not in characters_by_id
            or item.attribution != "explicit"
            for item in scene.dialogue_attributions
            if item.speaker_character_id is not None
        )
        or any(
            candidate not in characters_by_id
            for item in scene.dialogue_attributions
            for candidate in item.candidate_character_ids
        )
        or any(
            relationship.character_id not in characters_by_id
            for character in plan.character_references
            for relationship in character.relationships
        )
        for scene in plan.scenes
    ):
        raise ScenePlanningBackendError(
            "The local scene planner returned inconsistent character references."
        )
    duration_tolerance = max(
        Decimal("0.000001"),
        abs(total_duration) * Decimal("0.000001"),
    )
    try:
        excerpts = [scene.original_story_excerpt for scene in plan.scenes]
        complete_source = "".join(excerpts)
    except TypeError as exc:
        raise ScenePlanningBackendError(
            "The local scene planner returned invalid story excerpts."
        ) from exc

    if (
        plan.story_text != request.story_text
        or complete_source != request.story_text
        or [scene.scene_number for scene in plan.scenes]
        != list(range(1, len(plan.scenes) + 1))
        or plan.scene_count != len(plan.scenes)
        or (
            request.scene_count is not None
            and len(plan.scenes) != request.scene_count
        )
        or abs(sum(scene_durations, Decimal("0")) - total_duration)
        > duration_tolerance
        or (
            request.target_duration_seconds is not None
            and abs(
                total_duration - Decimal(str(request.target_duration_seconds))
            )
            > duration_tolerance
        )
    ):
        raise ScenePlanningBackendError(
            "The local scene planner returned incomplete, inconsistent, or reordered scene data."
        )
