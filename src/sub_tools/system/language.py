import pycountry

_SCRIPT_NAMES = {
    "Hans": "Simplified",
    "Hant": "Traditional",
}


def _lookup_language(code: str):
    normalized = code.lower()
    if len(normalized) == 2:
        return pycountry.languages.get(alpha_2=normalized)
    if len(normalized) == 3:
        return pycountry.languages.get(alpha_3=normalized) or pycountry.languages.get(
            bibliographic=normalized
        )
    return None


def _lookup_script(code: str) -> str | None:
    normalized = code.title()
    if normalized in _SCRIPT_NAMES:
        return _SCRIPT_NAMES[normalized]
    script = pycountry.scripts.get(alpha_4=normalized)
    return script.name if script else None


def _lookup_region(code: str) -> str | None:
    country = pycountry.countries.get(alpha_2=code.upper())
    if not country:
        return None
    return getattr(country, "common_name", None) or country.name


def get_language_name(language_code: str) -> str:
    """
    Returns the full English name of a language from an ISO 639-1, ISO 639-3,
    or BCP-47 language tag. Unknown or empty codes are returned unchanged.
    """
    parts = [
        part for part in language_code.strip().replace("_", "-").split("-") if part
    ]
    if not parts:
        return language_code

    language = _lookup_language(parts[0])
    if not language:
        return language_code

    qualifiers: list[str] = []
    for subtag in parts[1:]:
        if len(subtag) == 1:
            break
        if len(subtag) == 4 and subtag.isalpha():
            script_name = _lookup_script(subtag)
            if script_name:
                qualifiers.append(script_name)
        elif len(subtag) == 2 and subtag.isalpha():
            region_name = _lookup_region(subtag)
            if region_name:
                qualifiers.append(region_name)
        elif len(subtag) == 3 and subtag.isdigit():
            qualifiers.append(subtag)

    if qualifiers:
        return f"{language.name} ({', '.join(qualifiers)})"
    return language.name
