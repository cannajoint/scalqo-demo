"""Flag non-Tunisian (Moroccan, Egyptian) and stiff MSA words in Darija text.

Reads the "Avoid" table from .claude/skills/tunisian-darija/glossary.md, so adding a row
there extends the check. Exits 1 if anything is flagged. A line containing
"check_darija: ignore" (e.g. a prompt's own "never use" list) is skipped.

Usage: python tools/check_darija.py <file> [<file> ...]
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GLOSSARY = ROOT / ".claude" / "skills" / "tunisian-darija" / "glossary.md"
IGNORE = "check_darija: ignore"


def load_avoid():
    text = GLOSSARY.read_text(encoding="utf-8").split("## Avoid", 1)[-1]
    rows = re.findall(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", text, re.M)
    return {w.lower(): (origin, fix) for w, origin, fix in rows
            if w.lower() not in ("avoid",) and not set(w) <= set("-: ")}


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    avoid = load_avoid()
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, avoid)) + r")\b", re.I)
    hits = 0
    for path in sys.argv[1:]:
        for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
            if IGNORE in line:
                continue
            for m in pattern.finditer(line):
                origin, fix = avoid[m.group(1).lower()]
                print(f"{path}:{n}: '{m.group(1)}' ({origin}) -> use '{fix}'")
                hits += 1
    print(f"{hits} issue(s) found" if hits else "OK - no non-Tunisian words found")
    sys.exit(1 if hits else 0)


if __name__ == "__main__":
    main()
