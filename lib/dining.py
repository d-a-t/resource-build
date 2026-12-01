"""Campus Dining integration with Tech Dining Nutrislice menu API and histamine risk analysis."""
from __future__ import annotations

import datetime
import functools
import gzip
import json
import re
import urllib.parse
import urllib.request
from typing import Any

from lib.content import get_all_food_items

# Reference items whose names are too abstract or ubiquitous in processed ingredient lists
# (e.g., "milk", "sugar", "cooked meat") to match directly as standalone dining triggers.
_SKIP_REFERENCE_ITEMS = {
    "general unverified dairy",
    "leftover cooked meat",
    "fresh fish (uncooked after purchase day)",
    "frozen leafy greens",
    "very ripe fruit",
    "dried fruit",
    "commercial canned or processed drinks",
    "milk (conventional cow milk)",
    "refined sugar",
    "water with fresh squeezed lemon or lime",
    "processed condiments",
    "sourdough and fermented / yeast-heavy breads",
    "alcohol (wine and beer)",
}

# Campus-dining-specific supplements that are not single-food entries in food_reference.yaml
_CAMPUS_AVOID_SUPPLEMENTS: list[tuple[str, str]] = [
    (r"\b(kimchi|relish|olives?|pickled)\b", "Vinegar / fermented food"),
    (r"\b(chocolate|cocoa|cacao|fudge)\b", "Chocolate / cacao"),
]

_CAMPUS_CAUTION_SUPPLEMENTS: list[tuple[str, str]] = [
    (
        r"\b(chicken|turkey|beef|pork|lamb|steak|meatballs?|patty|patties|burger(s)?|veal|roast\s*beef|rotisserie|poultry|meats?|fish|salmon|cod|tilapia|halibut|pollock|flounder|duck|brisket|gyro|ribs?|wings?|thighs?|drumsticks?|pork\s*belly|hamburger|carnitas)\b",
        "Meat / poultry / fish (Unknown freshness in campus dining - may accumulate histamine on steam tables)",
    ),
    (r"\b(bbq|barbecue)\b", "BBQ sauce / slow-cooked"),
    (r"\b(orange|grapefruit|tangerine|clementine|lemon|lime)\b", "Citrus (histamine liberator)"),
    (r"\b(papaya|kiwi)\b", "Histamine-liberating fruit"),
    (r"\b(mayonnaise|mayo|aioli)\b", "Egg white / mayonnaise"),
    (r"\b(peanut|walnut|cashew)\b", "Nuts / seeds"),
    (r"\b(beans?|lentils?|chickpeas?|garbanzo|hummus|edamame|tofu|soy\s*milk)\b", "Legumes / pulses / soy"),
    (r"\b(sour\s*cream|buttermilk|cheese\s*cultures?)\b", "Cultured dairy / cheese"),
    (r"\b(espresso|caffeine|matcha)\b", "Caffeinated beverage / tea"),
    (r"\b(cracked\s*wheat|bread|bun|roll|crust|bagel|tortilla|pita)\b", "Commercial yeast-baked bread / gluten"),
]


def _item_name_to_keywords(name: str) -> list[str]:
    """Derive safe regex keyword alternatives from a food_reference.yaml item name."""
    cleaned = re.sub(r"\([^)]*\)", "", name).strip().lower()
    parts = re.split(r"\s*(?:&|,|/|\band\b)\s*", cleaned)
    keywords: list[str] = []
    for part in parts:
        part = part.strip()
        if not part or len(part) < 3:
            continue
        escaped = re.escape(part).replace(r"\ ", r"\s+")
        if part.endswith("ies") and len(part) >= 5:
            stem = re.escape(part[:-3]).replace(r"\ ", r"\s+")
            escaped = f"{stem}(?:y|ies)"
        elif part.endswith("s") and not part.endswith(("ss", "us")) and len(part) >= 5:
            stem = re.escape(part[:-1]).replace(r"\ ", r"\s+")
            escaped = f"{stem}s?"
        elif len(part) >= 4 and not part.endswith(("s", "y")):
            escaped = f"{escaped}s?"
        keywords.append(escaped)
    return keywords


@functools.lru_cache(maxsize=1)
def get_dining_patterns() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Build (avoid_patterns, caution_patterns) dynamically from data/food_reference.yaml."""
    avoid_patterns: list[tuple[str, str]] = []
    caution_patterns: list[tuple[str, str]] = []

    for item in get_all_food_items():
        status = item.get("status", "safer")
        if status not in ("avoid", "caution"):
            continue
        name = item.get("name", "").strip()
        if not name or name.lower() in _SKIP_REFERENCE_ITEMS:
            continue

        keywords = [str(k).strip() for k in item.get("dining_keywords", []) if str(k).strip()]
        if not keywords:
            keywords = _item_name_to_keywords(name)
        if not keywords:
            continue

        pattern = r"\b(" + "|".join(keywords) + r")\b"
        subgroup = item.get("subgroup", "Food Reference")
        label = f"{name} — {subgroup}"

        if status == "avoid":
            avoid_patterns.append((pattern, label))
        else:
            caution_patterns.append((pattern, label))

    avoid_patterns.extend(_CAMPUS_AVOID_SUPPLEMENTS)
    caution_patterns.extend(_CAMPUS_CAUTION_SUPPLEMENTS)
    return avoid_patterns, caution_patterns


AVOID_PATTERNS, CAUTION_PATTERNS = get_dining_patterns()

# Available campus dining hall endpoints
AVAILABLE_DINING_HALLS = {
    "brittain": {
        "slug": "brittain",
        "name": "Brittain Dining Hall",
        "url": "https://techdining.nutrislice.com/menu/brittain",
    },
    "north-ave-dining-hall": {
        "slug": "north-ave-dining-hall",
        "name": "North Ave Dining Hall",
        "url": "https://techdining.nutrislice.com/menu/north-ave-dining-hall",
    },
    "west-village": {
        "slug": "west-village",
        "name": "West Village Dining",
        "url": "https://techdining.nutrislice.com/menu/west-village",
    },
}


def parse_nutrislice_url(url_or_text: str, default_date: str | None = None, default_meal: str = "lunch") -> dict[str, str]:
    """Parse a Nutrislice URL to extract district, school, menu_type, and date.

    Supports:
        https://techdining.nutrislice.com/menu/brittain
        https://techdining.nutrislice.com/menu/north-ave-dining-hall
        https://techdining.nutrislice.com/menu/west-village
    """
    if default_date is None:
        default_date = datetime.date.today().strftime("%Y-%m-%d")  # Default
    
    clean_url = url_or_text.strip()
    clean_path = clean_url.split("?")[0].split("#")[0].rstrip("/")

    # Extract district (e.g. techdining from techdining.nutrislice.com)
    district_match = re.search(r"https?://([^.]+)\.(?:api\.)?nutrislice\.com", clean_url)
    district = district_match.group(1) if district_match else "techdining"

    school = "brittain"
    menu_type = default_meal
    date_str = default_date

    # Match /menu/<school>/<menu-type>/<YYYY-MM-DD>
    full_match = re.search(r"/menu/([^/?#]+)/([^/?#]+)/(\d{4}-\d{2}-\d{2})", clean_path)
    if full_match:
        school = full_match.group(1)
        menu_type = full_match.group(2)
        date_str = full_match.group(3)
    else:
        # Match /menu/<school>/<menu-type>
        partial_match = re.search(r"/menu/([^/?#]+)/([^/?#]+)", clean_path)
        if partial_match:
            school = partial_match.group(1)
            menu_type = partial_match.group(2)
        else:
            # Match base: /menu/<school>
            base_match = re.search(r"/menu/([^/?#]+)", clean_path)
            if base_match:
                school = base_match.group(1)

    # Normalize alias if needed
    if school in ("north-ave", "north-avenue", "north-ave-dining", "nah"):
        school = "north-ave-dining-hall"
    elif school in ("west", "wv"):
        school = "west-village"
    elif school in ("brit", "britt"):
        school = "brittain"

    return {
        "district": district,
        "school": school,
        "menu_type": menu_type,
        "date": date_str,
    }


def analyze_histamine_risk(name: str, ingredients: str = "", description: str = "") -> dict[str, Any]:
    """Evaluate a dish and its ingredients for histamine intolerance risk."""
    haystack = f"{name} {description} {ingredients}".lower()

    avoid_reasons = []
    for pat, label in AVOID_PATTERNS:
        for match in re.finditer(pat, haystack, re.IGNORECASE):
            # Avoid duplicate labels
            reason = f"{match.group(0).title()} ({label})"
            if reason not in avoid_reasons:
                avoid_reasons.append(reason)

    if avoid_reasons:
        return {
            "level": "avoid",
            "badge": "🔴 AVOID",
            "score": 3,
            "reasons": avoid_reasons,
        }

    caution_reasons = []
    for pat, label in CAUTION_PATTERNS:
        for match in re.finditer(pat, haystack, re.IGNORECASE):
            reason = f"{match.group(0).title()} ({label})"
            if reason not in caution_reasons:
                caution_reasons.append(reason)

    if caution_reasons:
        return {
            "level": "caution",
            "badge": "🟡 CAUTION",
            "score": 2,
            "reasons": caution_reasons,
        }

    return {
        "level": "safer",
        "badge": "🟢 SAFER",
        "score": 1,
        "reasons": ["Fresh, simple preparation without common high-histamine triggers detected."],
    }


def fetch_nutrislice_menu(
    school: str = "brittain",
    menu_type: str = "lunch",
    date_str: str | None = None,
    district: str = "techdining",
    timeout_sec: int = 10,
) -> tuple[list[dict], str | None]:
    """Fetch and parse daily menu items from Nutrislice API.

    Returns (dishes, error_message).
    """
    if date_str is None:
        date_str = datetime.date.today().strftime("%Y-%m-%d")

    parts = date_str.split("-")
    if len(parts) != 3:
        return [], f"Invalid date format '{date_str}', expected YYYY-MM-DD"
    year, month, day = parts

    api_url = (
        f"https://{district}.api.nutrislice.com/menu/api/weeks/school/"
        f"{school}/menu-type/{menu_type}/{year}/{month}/{day}/?format=json"
    )

    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return [], f"Error connecting to Nutrislice ({exc})"

    days = payload.get("days", [])
    target_day = None
    for d in days:
        if d.get("date") == date_str:
            target_day = d
            break

    if not target_day:
        return [], f"No menu data found for date {date_str} at {school} ({menu_type})."

    menu_items = target_day.get("menu_items", [])
    current_station = "General"
    dishes = []

    for it in menu_items:
        if it.get("is_section_title"):
            title_text = it.get("text") or (it.get("food") or {}).get("name")
            if title_text:
                current_station = title_text.strip()
            continue

        food = it.get("food")
        if not food:
            continue

        dish_name = food.get("name") or it.get("text")
        if not dish_name:
            continue

        ingredients = food.get("ingredients") or ""
        description = food.get("description") or ""
        calories = (food.get("rounded_nutrition_info") or {}).get("calories")

        icons_raw = food.get("icons") or []
        icons = [i if isinstance(i, str) else i.get("name", "") for i in icons_raw if i]

        risk_eval = analyze_histamine_risk(dish_name, ingredients, description)

        dishes.append(
            {
                "name": dish_name,
                "station": current_station,
                "ingredients": ingredients.strip(),
                "description": description.strip(),
                "calories": calories,
                "icons": icons,
                "risk": risk_eval["level"],
                "badge": risk_eval["badge"],
                "reasons": risk_eval["reasons"],
            }
        )

    return dishes, None
