"""Shared recognition of a dating bot's text-only profile header."""


TEXT_PROFILE_MATCHER = r"""value => {
    const text = String(value || '').normalize('NFKC').trim();
    return /^[^\s,\n][^,\n]{0,79},\s*(?:[1-9]\d?|1[0-4]\d|150)(?=\s*(?:,|[-–—]|\n|$))/u.test(text);
}"""
