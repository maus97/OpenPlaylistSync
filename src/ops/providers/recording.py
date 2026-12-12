"""Shared eligibility checks, separate from ranking and deliberate human choices.

Unknown metadata is not a contradiction. These checks only exclude known
ratings and explicitly labelled recording variants from automatic selection.
They do not alter existing saved mappings or manually approved exceptions.
"""

import re
import unicodedata

from ops.providers.types import ProviderTrack

_MARKERS = {
    "acoustic": {"acoustic", "unplugged"},
    "live": {"live", "concert"},
    "remix": {"remix", "remixed"},
    "instrumental": {"instrumental"},
    "karaoke": {"karaoke"},
    "cover": {"cover", "tribute"},
    "speed": {"sped", "slowed", "nightcore"},
    "duet": {"duet"},
    "piano": {"piano"},
    "guitar": {"guitar"},
    "orchestral": {"orchestral", "orchestra"},
}
_QUALIFIERS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")


def _tokens(value: str) -> set[str]:
    value = unicodedata.normalize("NFKD", value).casefold()
    value = "".join(character for character in value if unicodedata.category(character) != "Mn")
    return set(re.findall(r"[^\W_]+", value, re.UNICODE))


def recording_variants(title: str) -> frozenset[str]:
    """Recognize edition labels without mistaking 'Long Live' for a live show."""

    qualifiers = " ".join(match.group(0) for match in _QUALIFIERS.finditer(title))
    suffix = re.search(r"\s[-–—]\s(.+)$", title)
    if suffix and re.match(
        r"(?:acoustic|unplugged|live|concert|remix|instrumental|karaoke|cover|"
        r"tribute|sped|slowed|nightcore|duet|piano|guitar|orchestral)\b",
        suffix.group(1),
        re.IGNORECASE,
    ):
        qualifiers += " " + suffix.group(1)
    trailing = re.search(
        r"\s+(acoustic|unplugged|remix|instrumental|karaoke|nightcore|"
        r"slowed(?:\s+down)?|sped\s+up|cover|tribute)(?:\s+version)?\s*$",
        title,
        re.IGNORECASE,
    )
    if trailing:
        qualifiers += " " + trailing.group(0)
    if re.search(r"\blive\s+(?:at|from|in)\b", title, re.IGNORECASE):
        qualifiers += " live"
    if re.search(r"\b(?:originally performed by|in the style of)\b", title, re.IGNORECASE):
        qualifiers += " cover"
    tokens = _tokens(qualifiers)
    if "live" in tokens and not re.search(
        r"\blive\b(?:\s*(?:[)\]]|$)|\s+(?:at|from|in|version|performance|session|recording|concert|\d{4})\b)",
        qualifiers,
        re.IGNORECASE,
    ):
        tokens.discard("live")
    return frozenset(label for label, markers in _MARKERS.items() if tokens & markers)


def automatic_rejection_reason(requested: ProviderTrack, candidate: ProviderTrack) -> str | None:
    """Return safe evidence when the candidate contradicts the requested recording."""

    if (
        requested.explicit is not None
        and candidate.explicit is not None
        and requested.explicit != candidate.explicit
    ):
        return "The explicit/clean rating differs from the source recording"
    requested_variants = recording_variants(requested.title)
    candidate_variants = recording_variants(candidate.title)
    # Cover performers frequently have no cover label in their catalogue title.
    # Duet/featured-credit absence is likewise incomplete metadata, not proof
    # that a recording is solo. Artist scoring still supplies identity evidence.
    missing = requested_variants - candidate_variants - {"cover", "duet"}
    unexpected = candidate_variants - requested_variants
    if "duet" in unexpected and len(requested.artists) > 1:
        unexpected -= {"duet"}
    if missing or unexpected:
        return "The labelled recording version differs from the source recording"
    # An explicit different featured performer is positive contradictory
    # evidence; an absent featured credit is merely incomplete provider data.
    features = re.findall(
        r"\((?:feat(?:uring)?|ft|with)\.?\s+([^)]*)\)", candidate.title, re.IGNORECASE
    )
    requested_people = _tokens(" ".join(requested.artists))
    requested_features = re.findall(
        r"\((?:feat(?:uring)?|ft|with)\.?\s+([^)]*)\)", requested.title, re.IGNORECASE
    )
    requested_people |= _tokens(" ".join(requested_features))
    if requested_people and features and (requested_features or len(requested.artists) > 1):
        for feature in features:
            feature_tokens = _tokens(feature) - {"and", "the"}
            if feature_tokens and not feature_tokens <= requested_people:
                return "The selected version credits a different featured performer"
    return None


def automatically_viable(requested: ProviderTrack, candidate: ProviderTrack) -> bool:
    return automatic_rejection_reason(requested, candidate) is None
