"""Split a plain-text resume into its header and sections."""

_NAMES: dict[str, set[str]] = {
    "SUMMARY": {"summary", "professional summary", "profile", "about me"},
    "TECHNICAL SKILLS": {"technical skills", "skills", "core skills", "key skills", "tech stack"},
    "EXPERIENCE": {"experience", "work experience", "professional experience", "employment history", "work history"},
    "PROJECTS": {"projects", "personal projects", "key projects", "selected projects"},
    "EDUCATION": {"education", "academic background"},
}


def canonical(heading: str) -> str | None:
    """Standard name for a section heading ("Skills" -> "TECHNICAL SKILLS"), or None if it isn't standard."""
    key = heading.strip().rstrip(":").lower()
    return next((name for name, variants in _NAMES.items() if key in variants), None)


def split_sections(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Return (header lines, [(heading, lines)]).

    The header runs to the first standard heading. After that, a short line in capitals
    also starts a section, so sections the person added are found too.
    """
    header: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for raw in text.strip().splitlines():
        line = raw.strip()
        own_heading = (
            bool(sections) and 3 < len(line) <= 50 and line == line.upper()
            and line[0].isalpha() and not any(c in line for c in ",:|@.") and not any(c.isdigit() for c in line)
        )
        if canonical(line) or own_heading:
            sections.append((line.rstrip(":"), []))
        elif sections:
            sections[-1][1].append(line)
        elif line:
            header.append(line)
    return header, sections
